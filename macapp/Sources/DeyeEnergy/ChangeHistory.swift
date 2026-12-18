import SwiftUI

/// One entry of live.json "changes" (newest first): a settings change the bot made, with undo by id.
struct ChangeEntry: Identifiable, Equatable, Sendable {
    var id: String
    var at: Date
    var what: String
    var source: String
    var text: String
    var revertable: Bool

    init?(_ any: Any?) {
        guard let d = any as? [String: Any] else { return nil }
        guard let id = (d["id"] as? String) ?? num(d["id"]).map({ String(Int64($0)) }), !id.isEmpty, id.count <= 64,
              let t = num(d["at"]) else { return nil }
        self.id = id
        at = Date(timeIntervalSince1970: t)
        what = (d["what"] as? String) ?? ""
        source = (d["source"] as? String) ?? ""
        var s = String(((d["text"] as? String) ?? what).prefix(400))
        // the bot starts the text with "13.12 07:40 · ": the row shows its own time
        if let r = s.range(of: #"^\d{2}\.\d{2} \d{2}:\d{2} · "#, options: .regularExpression) { s.removeSubrange(r) }
        reverted = s.hasSuffix(" (повернуто)") || s.hasSuffix(" (reverted)")
        if reverted, let i = s.range(of: " (", options: .backwards) { s = String(s[..<i.lowerBound]) }
        // the bot writes booleans as Python's True / False
        s = s.replacingOccurrences(of: #"\bTrue\b"#, with: "увімк.", options: .regularExpression)
             .replacingOccurrences(of: #"\bFalse\b"#, with: "вимк.", options: .regularExpression)
        text = s
        revertable = (d["revertable"] as? Bool) ?? false
    }

    static func list(_ any: Any?) -> [ChangeEntry] {
        ((any as? [Any]) ?? []).prefix(100).compactMap(ChangeEntry.init)
    }

    var reverted = false

    /// Source chip: who made the change.
    var sourceChip: (text: String, symbol: String, tint: Color) {
        switch source.lowercased() {
        case "widget", "mac", "menubar": return ("віджет", "menubar.rectangle", Palette.blue)
        case "miniapp", "mini_app", "mini-app", "webapp", "web": return ("Mini App", "iphone", Color.dyn(0xaf52de, 0xbf5af2))
        case "auto", "watchdog": return ("авто", "gearshape.2", Palette.orange)
        case "request", "owner", "manual", "user": return ("ви", "person.fill", Palette.blue)
        case "revert": return ("скасування", "arrow.uturn.backward", .gray)
        case "hub": return ("Nest Hub", "homepod.and.homepodmini", Palette.teal)
        case "telegram": return ("Telegram", "paperplane.fill", Palette.blue)
        case "readback": return ("перевірка", "checkmark.arrow.trianglehead.counterclockwise", .gray)
        case "review": return ("огляд бота", "moon.stars", Palette.battery)
        default: return ("бот", "paperplane", Palette.battery)
        }
    }
}

/// «Історія змін»: the last changes with a source chip and «Скасувати» on the revertable ones.
struct ChangeHistorySection: View {
    @EnvironmentObject var store: Store
    @State private var showAll = false

    var body: some View {
        let all = store.live.changes
        let shown = showAll ? all : Array(all.prefix(10))
        VStack(alignment: .leading, spacing: Space.s) {
            HStack(spacing: 8) {
                IconTile(symbol: "clock.arrow.circlepath", tint: .gray)
                Text("Історія змін").font(.subheadline.weight(.semibold))
                Spacer()
                if store.requestPending(Req.revert) {
                    ProgressView().controlSize(.small)
                    Text(store.requestLate(Req.revert) ? "Запит ще не дійшов до бота…" : "Бот повертає…")
                        .font(.caption).foregroundStyle(store.requestLate(Req.revert) ? Palette.orange : .secondary)
                }
            }
            VStack(spacing: 0) {
                if all.isEmpty {
                    Text("Змін ще не було").font(.callout).foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity).padding(.vertical, Space.l)
                } else {
                    ForEach(Array(shown.enumerated()), id: \.element.id) { i, e in
                        if i > 0 { Divider().padding(.leading, Space.m) }
                        ChangeRow(entry: e)
                    }
                    if all.count > 10 {
                        Divider()
                        Button(showAll ? "Згорнути" : "Показати всі (\(all.count))") {
                            withAnimation(.easeInOut(duration: 0.2)) { showAll.toggle() }
                        }
                        .buttonStyle(.plain).font(.callout).foregroundStyle(Palette.blue)
                        .frame(maxWidth: .infinity).padding(.vertical, Space.s)
                    }
                }
            }
            .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(Palette.card))
            .clipShape(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous))
        }
    }
}

private struct ChangeRow: View {
    @EnvironmentObject var store: Store
    let entry: ChangeEntry

    var body: some View {
        let chip = entry.sourceChip
        HStack(alignment: .top, spacing: Space.s) {
            Text(Fmt.clock(entry.at, tz: store.tz, now: store.now))
                .font(.caption.weight(.semibold)).monospacedDigit().foregroundStyle(.secondary)
                .frame(width: 70, alignment: .leading)
            VStack(alignment: .leading, spacing: 4) {
                Text(entry.text).font(.callout)
                    .foregroundStyle(entry.reverted ? .secondary : .primary)
                    .fixedSize(horizontal: false, vertical: true)
                HStack(spacing: 4) {
                    Label(chip.text, systemImage: chip.symbol)
                        .font(.caption2.weight(.medium)).foregroundStyle(chip.tint)
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(Capsule().fill(chip.tint.opacity(0.12)))
                    if entry.reverted {
                        Label("повернуто", systemImage: "arrow.uturn.backward")
                            .font(.caption2.weight(.medium)).foregroundStyle(.secondary)
                    }
                }
            }
            Spacer(minLength: 4)
            if entry.revertable {
                Button { store.revertChange(entry) } label: {
                    Label("Скасувати", systemImage: "arrow.uturn.backward")
                }
                    .controlSize(.small).fixedSize()
                    .disabled(store.requestPending(Req.revert) || store.busy != nil)
                    .help("Повернути попередні значення")
            }
        }
        .padding(.horizontal, Space.m).padding(.vertical, Space.s)
        .accessibilityElement(children: .combine)
        .contentShape(Rectangle())
        .copyable("\(Fmt.clock(entry.at, tz: store.tz, now: store.now)) · \(entry.text)")
    }
}

extension Store {
    /// «Скасувати»: confirm exactly what changes back, then settings_revert.request {"change": id}.
    func revertChange(_ e: ChangeEntry) {
        guard busy == nil, e.revertable, !requestPending(Req.revert) else { return }
        // "Макс. струм: 60 → 70; …" → "Макс. струм: 70 → 60"
        let back = e.text.components(separatedBy: "; ").map { part -> String in
                guard let colon = part.range(of: ": "), let arrow = part.range(of: " → ", range: colon.upperBound..<part.endIndex)
                else { return part }
                let name = part[..<colon.lowerBound], old = part[colon.upperBound..<arrow.lowerBound], new = part[arrow.upperBound...]
                return "• \(name): \(new) → \(old)"
            }
        let inverter = e.text.range(of: #"(струм|А\b|ліміт|кВт|інвертор|AUTO|автомат|режим)"#,
                                    options: [.regularExpression, .caseInsensitive]) != nil
        let msg = "Зміна від \(Fmt.clock(e.at, tz: tz, now: now)) (\(e.sourceChip.text)). Бот поверне попередні значення:\n\n"
            + back.joined(separator: "\n")
            + (inverter ? "\n\nЦе може змінити налаштування справжнього інвертора." : "")
            + "\n\nБот зробить це протягом хвилини і напише в Telegram."
        guard Dialogs.confirm(title: "Скасувати цю зміну?", message: msg, ok: "Повернути") else { return }
        if sendRequest(Req.revert, json: ["change": e.id, "requested_at": Date().timeIntervalSince1970]) {
            syncRequests()
            show("Запит надіслано: бот поверне попередні значення", ok: true)
        }
    }
}

/// The bot stopped steering and writes nothing: say why, calmly.
struct PausedLine: View {
    @EnvironmentObject var store: Store
    let manualMode: Bool   // charge.mode == "test": a pause, the owner's own settings apply

    var body: some View {
        let last = store.live.changes.first { $0.what == "manual" || $0.what == "pause" }
        let (title, detail): (String, String?) = {
            guard manualMode else { return ("Автоматичне керування на паузі", nil) }
            if last?.what == "manual" {
                return ("Ви змінили струм вручну — бот на паузі, нічого не записує",
                        "Працюють ваші налаштування інвертора. Увімкнути керування знову: режим «Реальний».")
            }
            return ("Бот на паузі — нічого не записує",
                    "Працюють ваші налаштування інвертора. Увімкнути керування знову: режим «Реальний».")
        }()
        HStack(alignment: .top, spacing: Space.s) {
            Image(systemName: last?.what == "manual" && manualMode ? "hand.raised.fill" : "pause.circle.fill")
                .foregroundStyle(Palette.orange)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.callout.weight(.medium)).fixedSize(horizontal: false, vertical: true)
                if let detail { Text(detail).font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true) }
                if let pz = store.live.ext.pause {
                    Text(pz.text).font(.caption).fixedSize(horizontal: false, vertical: true)    // since when and why
                } else if let e = last, manualMode {
                    Text("з \(Fmt.clock(e.at, tz: store.tz, now: store.now))").font(.caption2).foregroundStyle(.tertiary).monospacedDigit()
                }
                Button { store.resumeAuto() } label: {
                    Label("Відновити авто-зарядку", systemImage: "play.fill")
                }
                .buttonStyle(TintedButtonStyle(color: Palette.blue))
                .disabled(store.busy != nil || store.requestPending(Req.settings))
                .help("Бот почне з 5 А і підніматиме по +5 А після стабільної паузи")
            }
            Spacer(minLength: 0)
        }
        .padding(Space.s)
        .background(RoundedRectangle(cornerRadius: Radius.inner - 4, style: .continuous).fill(Palette.orange.opacity(0.1)))
        .accessibilityElement(children: .combine)
    }
}

extension Store {
    /// «Пауза»: the bot stops steering and writes nothing (light confirm).
    func pauseControl() {
        guard busy == nil, !requestPending(Req.pause) else { return }
        guard Dialogs.confirm(title: "Поставити бота на паузу?",
                              message: "Бот перестане керувати зарядкою. На інвертор нічого не записується: лишаються поточні налаштування.",
                              ok: "Пауза") else { return }
        if sendRequest(Req.pause) {
            syncRequests()
            show("Запит надіслано: бот стане на паузу протягом хвилини", ok: true)
        }
    }
}
