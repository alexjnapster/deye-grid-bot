import SwiftUI

/// Weekly grid-limit tuning: {"kind":"settings","id","created_at","changes":{KEY: value},
/// "items":[{"key","old","value","why"}],"why","bands":null}. At most a couple of items.
struct SettingsSuggestion: Equatable, Sendable {
    struct Item: Equatable, Sendable, Identifiable {
        var key: String
        var old: Double?
        var value: Double
        var why: String?
        var id: String { key }
    }
    var id: String?
    var createdAt: Date?
    var why: String?
    var items: [Item]

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], (d["kind"] as? String) == "settings" else { return nil }
        let changes = d["changes"] as? [String: Any] ?? [:]
        var list: [Item] = ((d["items"] as? [Any]) ?? []).compactMap { x in
            guard let i = x as? [String: Any], let k = i["key"] as? String, k.count <= 64,
                  let v = num(i["value"]) ?? num(changes[k]) else { return nil }
            return Item(key: k, old: num(i["old"]), value: v, why: (i["why"] as? String).flatMap { $0.isEmpty ? nil : String($0.prefix(300)) })
        }
        for (k, v) in changes where !list.contains(where: { $0.key == k }) {   // a change without an item row
            if let n = num(v) { list.append(Item(key: k, old: nil, value: n, why: nil)) }
        }
        guard !list.isEmpty else { return nil }
        items = Array(list.prefix(6))
        id = (d["id"] as? String).flatMap { $0.isEmpty || $0.count > 64 ? nil : $0 }
        createdAt = num(d["created_at"]).map { Date(timeIntervalSince1970: $0) }
        why = (d["why"] as? String).flatMap { $0.isEmpty ? nil : String($0.prefix(800)) }
    }

    var changes: [String: Any] { Dictionary(uniqueKeysWithValues: items.map { ($0.key, $0.value as Any) }) }
}

/// Number text in the setting's own precision: 190 → "190", 5.5 → "5.5".
private func fmtNum(_ v: Double, step: Double?) -> String {
    let st = step ?? 1
    if st >= 1, v.rounded() == v { return "\(Int(v))" }
    let digits = st < 0.1 ? 2 : 1
    return String(format: "%.\(digits)f", v)
}

struct SettingsSuggestionCard: View {
    @EnvironmentObject var store: Store
    let s: SettingsSuggestion
    @State private var editing = ProcessInfo.processInfo.environment["DEYE_SNAPSHOT_EDITBANDS"] == "1"   // renders only
    @State private var values: [String: Double] = [:]

    var body: some View {
        VStack(alignment: .leading, spacing: Space.m) {
            HStack {
                SectionTitle(text: "Пропозиція: ліміт мережі", symbol: "wand.and.stars")
                Spacer()
                if let at = s.createdAt {
                    Text(Fmt.clock(at, tz: store.tz, now: store.now)).font(.caption2).foregroundStyle(.tertiary).monospacedDigit()
                }
            }
            if let why = s.why { Text(why).font(.callout).fixedSize(horizontal: false, vertical: true) }
            VStack(spacing: Space.xs) {
                ForEach(s.items) { i in row(i) }
            }
            .padding(Space.s)
            .background(RoundedRectangle(cornerRadius: Radius.chip, style: .continuous).fill(Palette.card2))
            ForEach(problems, id: \.self) { p in
                Label(p, systemImage: "exclamationmark.triangle.fill").font(.caption).foregroundStyle(Palette.red)
            }
            if store.settingsPending || store.bandsDismissed {
                HStack(spacing: Space.s) {
                    ProgressView().controlSize(.small)
                    let name = store.bandsDismissed ? Req.dismiss : Req.settings
                    Text(store.requestLate(name) ? "Запит ще не дійшов до бота…"
                         : store.bandsDismissed ? "Бот ховає пропозицію…" : "Бот застосовує…")
                        .font(.callout).foregroundStyle(store.requestLate(name) ? Palette.orange : .secondary)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            } else if editing {
                HStack(spacing: Space.s) {
                    Button("Скасувати") { editing = false }.buttonStyle(TintedButtonStyle(color: .gray))
                    Button { if applyEdited() { editing = false } } label: { Text("Застосувати…").fontWeight(.semibold) }
                        .buttonStyle(TintedButtonStyle(color: Palette.green))
                        .disabled(!problems.isEmpty || store.busy != nil)
                }
                .lineLimit(1).minimumScaleFactor(0.85)
            } else {
                HStack(spacing: Space.s) {
                    Button("Відхилити") { store.dismissSuggestedBands() }.buttonStyle(TintedButtonStyle(color: .gray))
                    Button("Змінити…") {
                        values = Dictionary(uniqueKeysWithValues: s.items.map { ($0.key, $0.value) })
                        editing = true
                    }
                    .buttonStyle(TintedButtonStyle(color: Palette.blue))
                    Button { applySuggested() } label: { Text("Застосувати…").fontWeight(.semibold) }
                        .buttonStyle(TintedButtonStyle(color: Palette.green))
                }
                .lineLimit(1).minimumScaleFactor(0.85)
                .disabled(store.busy != nil)
            }
        }
        .card()
        .animation(.easeInOut(duration: 0.2), value: editing)
        .onAppear { if editing && values.isEmpty { values = Dictionary(uniqueKeysWithValues: s.items.map { ($0.key, $0.value) }) } }
    }

    // MARK: rows

    func meta(_ key: String) -> SettingItem? { store.botSettings?.item(key) }
    func title(_ key: String) -> String { meta(key)?.title ?? key }
    func unit(_ key: String) -> String { meta(key)?.unit.map { " \($0)" } ?? "" }

    /// The range a value may take: the setting's min/max, and never above the owner's cap for the two capped keys.
    func range(_ i: SettingsSuggestion.Item) -> ClosedRange<Double> {
        let m = meta(i.key)
        let lo = m?.min ?? 0
        var hi = m?.max ?? max(i.value, i.old ?? 0) * 2
        if ["CHARGE_MAX_AMPS", "GRID_LIMIT_KW"].contains(i.key), case .number(let cap)? = m?.value {
            hi = min(hi, max(cap, i.value))   // the owner's current value is the cap (the bot's own suggestion already fits)
        }
        return lo...max(lo, hi)
    }

    @ViewBuilder
    func row(_ i: SettingsSuggestion.Item) -> some View {
        let st = meta(i.key)?.step
        VStack(alignment: .leading, spacing: 3) {
            HStack(alignment: .firstTextBaseline) {
                Text(title(i.key)).font(.callout).fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: Space.s)
                if let o = i.old {
                    Text(fmtNum(o, step: st) + unit(i.key)).strikethrough().foregroundStyle(.tertiary)
                    Image(systemName: "arrow.right").font(.caption2).foregroundStyle(.tertiary)
                }
                if editing {
                    let r = range(i)
                    let v = values[i.key] ?? i.value
                    Stepper(value: Binding(get: { values[i.key] ?? i.value },
                                           set: { values[i.key] = (($0 * 1e6).rounded() / 1e6) }),
                            in: r, step: st ?? 1) {
                        Text(fmtNum(v, step: st) + unit(i.key)).fontWeight(.semibold).monospacedDigit()
                            .foregroundStyle(r.contains(v) ? Palette.blue : Palette.red)
                    }
                    .fixedSize()
                } else {
                    Text(fmtNum(i.value, step: st) + unit(i.key)).fontWeight(.semibold).foregroundStyle(Palette.battery)
                }
            }
            .monospacedDigit()
            if let w = i.why { Text(w).font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true) }
            if editing {
                let r = range(i)
                Text("від \(fmtNum(r.lowerBound, step: st)) до \(fmtNum(r.upperBound, step: st))\(unit(i.key))")
                    .font(.caption2).foregroundStyle(.tertiary).monospacedDigit()
            }
        }
        .padding(.horizontal, Space.xs).padding(.vertical, 4)
        .background(RoundedRectangle(cornerRadius: 6, style: .continuous).fill(Palette.battery.opacity(editing ? 0 : 0.08)))
        .accessibilityElement(children: .combine)
    }

    var problems: [String] {
        guard editing else { return [] }
        return s.items.compactMap { i in
            let v = values[i.key] ?? i.value, r = range(i), st = meta(i.key)?.step
            return r.contains(v) ? nil : "\(title(i.key)): \(fmtNum(r.lowerBound, step: st))–\(fmtNum(r.upperBound, step: st))\(unit(i.key))"
        }
    }

    // MARK: actions

    func lines(_ vals: [String: Double]) -> String {
        s.items.map { i in
            let st = meta(i.key)?.step
            return "• \(title(i.key)): " + (i.old.map { fmtNum($0, step: st) + unit(i.key) + " → " } ?? "")
                + fmtNum(vals[i.key] ?? i.value, step: st) + unit(i.key)
        }.joined(separator: "\n")
    }

    func applySuggested() {
        guard store.busy == nil, !store.settingsPending else { return }
        let msg = lines(Dictionary(uniqueKeysWithValues: s.items.map { ($0.key, $0.value) }))
            + "\n\nБот спершу збереже поточні налаштування інвертора, потім змінить їх і напише в Telegram."
        guard Dialogs.confirm(title: "Застосувати пропозицію?", message: msg, ok: "Застосувати") else { return }
        var body: [String: Any] = ["changes": s.changes, "requested_at": Date().timeIntervalSince1970]
        if let id = s.id { body["id"] = id }   // the suggestion's own id: the bot knows it is this suggestion
        if store.sendRequest(Req.settings, json: body) {
            store.syncRequests()
            store.show("Запит надіслано: бот застосує протягом хвилини", ok: true)
        }
    }

    func applyEdited() -> Bool {
        guard store.busy == nil, !store.settingsPending, problems.isEmpty else { return false }
        let msg = lines(values) + "\n\nБот спершу збереже поточні налаштування інвертора, потім змінить їх і напише в Telegram."
        guard Dialogs.confirm(title: "Застосувати змінені значення?", message: msg, ok: "Застосувати") else { return false }
        let changes = Dictionary(uniqueKeysWithValues: s.items.map { ($0.key, (values[$0.key] ?? $0.value) as Any) })
        // a NEW id: these are the owner's values, not the suggestion as sent
        guard store.sendRequest(Req.settings, json: ["id": UUID().uuidString.lowercased(), "changes": changes,
                                                     "requested_at": Date().timeIntervalSince1970]) else { return false }
        store.dismissAfterSettings = true
        store.syncRequests()
        store.show("Запит надіслано: бот застосує ваші значення протягом хвилини", ok: true)
        return true
    }
}
