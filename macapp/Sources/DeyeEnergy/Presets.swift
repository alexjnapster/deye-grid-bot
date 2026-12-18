import SwiftUI

// 🎛 Quick charging presets in the widget (2026-12-18), the same ones as Telegram (charge_presets.py). The widget only
// ASKS with preset.request; the bot applies it through Charge now / its step rule (+5 A after a stable hold, never
// peak shaving). live.json "presets" and "night" feed the "How is it charging" line and the F56 note.

/// live.json "presets": {cap: {label, unit, value, ends, left_s}|null, target: {soc}|null, pins, recent, low_soc_hold}.
struct PresetsState: Equatable, Sendable {
    var capLabel: String?
    var capText: String?
    var capEnds: Date?
    var capAmps: Int?           // the cap in amps; nil for a kW cap
    var capManual = false       // cap.manual: the widget's amps preset (MaxAPresets.swift)
    var capKind: String?        // cap.kind, e.g. "fixed_a" (Вручну), optional
    var amps: AmpsCap?          // "amps": {choices, max, manual, ends}; missing on older bots
    var targetSoc: Double?
    var lowSocHold = false

    init?(_ any: Any?) {
        guard let d = any as? [String: Any] else { return nil }
        if let c = d["cap"] as? [String: Any] {
            capLabel = c["label"] as? String
            let v = num(c["value"]) ?? 0
            capText = (c["unit"] as? String) == "kw" ? String(format: "%g кВт", v) : "\(Int(v)) А"
            if (c["unit"] as? String) != "kw", v > 0 { capAmps = Int(v) }
            capManual = (c["manual"] as? Bool) ?? false
            capKind = c["kind"] as? String
            capEnds = num(c["ends"]).map { Date(timeIntervalSince1970: $0) }
        }
        targetSoc = num((d["target"] as? [String: Any])?["soc"])
        amps = AmpsCap(d["amps"])
        lowSocHold = (d["low_soc_hold"] as? Bool) ?? false
    }
}

/// live.json "night": {f56_tonight, protection, low_soc_hold}.
struct NightState: Equatable, Sendable {
    var f56Tonight = 0
    var protection: String?

    init?(_ any: Any?) {
        guard let d = any as? [String: Any] else { return nil }
        f56Tonight = Int(num(d["f56_tonight"]) ?? 0)
        protection = d["protection"] as? String
    }
}

extension Req {
    static let preset = "preset.request"
}

/// live.json "pause": {paused, since, why, source, resume_at, text} while auto charging is paused (else null).
struct PauseState: Equatable, Sendable {
    var text: String
    var since: Date?
    var why: String

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], (d["paused"] as? Bool) == true else { return nil }
        text = (d["text"] as? String) ?? "⏸ Авто-зарядка на паузі"
        since = num(d["since"]).map { Date(timeIntervalSince1970: $0) }
        why = (d["why"] as? String) ?? "manual"
    }
}

extension Store {
    /// ▶ one tap: AUTO on through the bot's normal path (it starts at 5 A and climbs +5 A after each stable hold).
    func resumeAuto() {
        guard busy == nil, !requestPending(Req.settings) else { return }
        guard Dialogs.confirm(title: "Відновити авто-зарядку?",
                              message: "Бот знову керуватиме зарядкою: почне з 5 А і підніматиме по +5 А після стабільної паузи.",
                              ok: "Відновити") else { return }
        if sendRequest(Req.settings, json: ["changes": ["AUTO": true], "source": "widget",
                                            "requested_at": Date().timeIntervalSince1970]) {
            syncRequests()
            show("Запит надіслано: бот відновить авто-зарядку з 5 А", ok: true)
        }
    }
}

/// One widget preset: the bot's key and what the chip says.
struct WidgetPreset: Identifiable, Hashable {
    let key: String
    let title: String
    let symbol: String
    var id: String { key }

    static let rows: [[WidgetPreset]] = [
        [.init(key: "n30", title: "30 хв", symbol: "bolt.fill"), .init(key: "n60", title: "1 год", symbol: "bolt.fill"),
         .init(key: "s50", title: "До 50 %", symbol: "battery.50percent"), .init(key: "s80", title: "До 80 %", symbol: "battery.75percent")],
        [.init(key: "night", title: "Нічний 15 А", symbol: "moon.fill"), .init(key: "quiet", title: "Тихо 1,5 кВт", symbol: "speaker.slash.fill"),
         .init(key: "min", title: "Стоп: 5 А", symbol: "stop.fill"), .init(key: "clear", title: "Зняти", symbol: "arrow.uturn.backward")],
        [.init(key: "kw2", title: "2 кВт", symbol: "powerplug.fill"), .init(key: "kw3", title: "3 кВт", symbol: "powerplug.fill"),
         .init(key: "kw45", title: "4,5 кВт", symbol: "powerplug.fill"), .init(key: "kw63", title: "6,3 кВт", symbol: "powerplug.fill")],
    ]
}

extension Store {
    /// A preset chip: preset.request to the bot (it only sets a goal or a lower limit; raises stay +5 A steps).
    func applyPreset(_ p: WidgetPreset) {
        guard busy == nil, !requestPending(Req.preset) else { return }
        if sendRequest(Req.preset, json: ["key": p.key, "source": "widget", "requested_at": Date().timeIntervalSince1970]) {
            syncRequests()
            show("Пресет «\(p.title)» надіслано боту: струм росте лише по +5 А після стабільної паузи", ok: true)
        }
    }

    /// «Як заряджається»: amps, target, next +5 A step, what it waits on.
    func chargingLine() -> String {
        let e = live.ext
        var parts: [String] = []
        if let a = e.safety?.amps { parts.append("зараз \(a) А") }
        if let t = e.presets?.targetSoc { parts.append("ціль \(Int(t)) %") }
        if let c = e.presets?.capText { parts.append("межа \(c)") }
        if let n = e.safety?.nextStepIn, n > 0, e.hold == nil { parts.append("+5 А через \(n / 60):\(String(format: "%02d", n % 60))") }
        if let h = e.hold { parts.append("чекаю: \(h.label)") }
        else if e.safety?.standbyV != nil { parts.append("чекаю: інвертор в очікуванні") }
        else if let p = e.safety?.lastProblem { parts.append("остання проблема: \(p)") }
        if let s = e.safety { parts.append("пауза \(s.holdS) с, ≥ \(Int(s.minVolts)) В") }
        if let t = e.eta { parts.append(t.replacingOccurrences(of: "🕒 ", with: "")) }
        return parts.isEmpty ? "Немає даних від бота" : parts.joined(separator: " · ")
    }
}

/// The preset chips, the «Як заряджається» line and, on a hard night, the F56 note.
struct PresetsCard: View {
    @EnvironmentObject var store: Store

    var body: some View {
        VStack(alignment: .leading, spacing: Space.s) {
            if let n = store.live.ext.night, let p = n.protection {
                HStack(alignment: .top, spacing: Space.s) {
                    Image(systemName: "shield.lefthalf.filled").foregroundStyle(Palette.orange).accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Захист інвертора, не бот").font(.callout.weight(.medium))
                        Text(p).font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    }
                    Spacer(minLength: 0)
                }
                .padding(Space.m)
                .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(Palette.orange.opacity(0.12)))
                .accessibilityElement(children: .combine)
            }
            HStack(spacing: Space.s) {
                Image(systemName: "gauge.with.needle").foregroundStyle(.secondary).accessibilityHidden(true)
                Text("Як заряджається: " + store.chargingLine()).font(.caption).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let n = store.live.ext.night, n.f56Tonight > 0 {
                Text("F56 за ніч: \(n.f56Tonight)" + ((store.live.ext.presets?.lowSocHold ?? false) ? " · тримання 5 А при низькій батареї увімкнено" : ""))
                    .font(.caption).foregroundStyle(.secondary)
            }
            ForEach(Array(WidgetPreset.rows.enumerated()), id: \.offset) { _, row in
                HStack(spacing: Space.xs) {
                    ForEach(row) { p in
                        Button { store.applyPreset(p) } label: {
                            Label(p.title, systemImage: p.symbol).lineLimit(1).font(.caption)
                        }
                        .buttonStyle(.bordered).controlSize(.small)
                        .disabled(store.busy != nil || store.requestPending(Req.preset))
                        .help("Пресет: лише ціль або нижча межа; струм росте по +5 А після стабільної паузи")
                    }
                }
            }
        }
    }
}
