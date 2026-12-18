import SwiftUI

// «Ліміт заряду» (2026-12-18): quick Max A presets on the charging card. A chip sets a CAP, not a current and not a
// pause: auto control stays on and the bot climbs +5 A per stable hold up to the lowest of the cap, 95 A, the grid
// limit and the BMS limit, with every step-down still in force. The widget never writes Max A Charge to the inverter:
// it only drops preset.request for the bot, the same path as the other preset chips (Presets.swift). The bot drops
// the cap after 12 h; «Авто» clears it at once.

/// live.json presets.amps: {choices: [A], max: 95, manual: N|null, ends: epoch|null}. Optional: older bots lack it.
struct AmpsCap: Equatable, Sendable {
    var choices: [Int]
    var max: Int
    var manual: Int?
    var ends: Date?

    init?(_ any: Any?) {
        guard let d = any as? [String: Any] else { return nil }
        choices = ((d["choices"] as? [Any]) ?? []).compactMap { num($0).map { Int($0) } }.filter { $0 > 0 }
        max = Int(num(d["max"]) ?? Double(MaxACap.max))
        manual = num(d["manual"]).map { Int($0) }
        ends = num(d["ends"]).map { Date(timeIntervalSince1970: $0) }
    }
}

enum MaxACap {
    /// The chips when live.json has no presets.amps.choices (the bot's list; «Авто» = no cap, up to 95 A).
    static let values = [5, 10, 15, 20, 30, 40, 60, 80]
    static let max = 95
    static let columns = 5

    /// THE request shape, in one place: `amps` nil clears the cap («Авто»). Change the wire format here only.
    static func request(amps: Int?) -> [String: Any] {
        if let amps { return ["preset": "cap_a", "amps": amps, "source": "widget"] }
        return ["preset": "cap_clear", "source": "widget"]
    }
}

extension Store {
    /// The amps cap in force (nil = «Авто»), when it ends, the chip list and the ceiling.
    var ampsCap: (manual: Int?, ends: Date?, choices: [Int], max: Int) {
        let p = live.ext.presets
        let a = p?.amps
        let manual = a?.manual ?? ((p?.capManual ?? false) ? p?.capAmps : nil)
        let choices = (a?.choices).flatMap { $0.isEmpty ? nil : $0 } ?? MaxACap.values
        return (manual, a?.ends ?? (manual != nil ? p?.capEnds : nil), choices, a?.max ?? MaxACap.max)
    }

    /// What the step rule holds now (the same number as «Як заряджається»).
    var ampsNow: Int? { live.ext.safety?.amps ?? live.charge.amps }

    /// Confirm, then ask the bot for a charge cap (nil = «Авто»: clear it). Nothing goes to the inverter from here.
    func setChargeCap(_ amps: Int?) {
        guard busy == nil, !requestPending(Req.preset), !dataIsOld else { return }
        let ok: Bool
        if let n = amps {
            let lower = ampsNow.map { n < $0 } ?? false
            let headline = lower ? "Ліміт заряду \(n) А: застосується одразу"
                                 : "Ліміт заряду \(n) А: бот підніматиме до \(n) А кроками +5 А"
            let how = lower
                ? "Струм зараз \(ampsNow ?? 0) А — бот одразу знизить його до \(n) А."
                : "Кожен крок — після стабільної паузи й перевірок. Якщо напруга просідає, бот сам знижує струм."
            ok = Dialogs.confirm(
                title: headline,
                message: how + " Авто-керування лишається увімкненим, на інвертор напряму нічого не надсилається.\n\n"
                    + "Ліміт діє до «Авто», але не довше 12 год.",
                ok: "Встановити \(n) А")
        } else {
            ok = Dialogs.confirm(
                title: "Зняти ліміт заряду?",
                message: "Бот знову сам вибиратиме струм: кроками +5 А після стабільної паузи, "
                    + "до \(ampsCap.max) А або меж мережі й батареї. Якщо напруга просідає, бот знижує струм.",
                ok: "Авто")
        }
        guard ok else { return }
        var body = MaxACap.request(amps: amps)
        body["requested_at"] = Date().timeIntervalSince1970
        if sendRequest(Req.preset, json: body) {
            syncRequests()
            show(amps.map { "Ліміт \($0) А надіслано боту" } ?? "Запит надіслано: бот зніме ліміт заряду", ok: true)
        }
    }
}

/// Status pill, a slim gauge of the current against the cap, and the chips in a 5-column grid:
/// 5 · 10 · 15 · 20 · 30 / 40 · 60 · 80 · [  Авто  ].
struct MaxACapCard: View {
    @EnvironmentObject var store: Store
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let info = store.ampsCap
        let cap = info.manual
        let amps = store.ampsNow
        let old = store.dataIsOld
        let pending = store.requestPending(Req.preset)
        let locked = old || pending || store.busy != nil
        let tint = cap == nil ? Palette.battery : Palette.limit
        VStack(alignment: .leading, spacing: Space.m) {
            HStack(alignment: .firstTextBaseline, spacing: Space.s) {
                Image(systemName: "dial.medium").font(.system(size: 12, weight: .semibold)).foregroundStyle(tint)
                    .accessibilityHidden(true)
                Text("Ліміт заряду").font(.callout.weight(.semibold))
                Spacer(minLength: 0)
                if pending {
                    HStack(spacing: 5) {
                        ProgressView().controlSize(.mini)
                        Text("Чекаю на бота…").font(.caption).foregroundStyle(.secondary)
                    }
                } else {
                    Pill(text: status(cap, info.ends), color: tint)
                }
            }
            .accessibilityElement(children: .combine)
            .accessibilityLabel("Ліміт заряду")
            .accessibilityValue(pending ? "чекаю на бота" : status(cap, info.ends) + (amps.map { ", зараз \($0) ампер" } ?? ""))

            CapGauge(amps: amps, cap: cap, max: info.max)

            if old {
                Label("Дані застарілі: ліміт можна змінити, коли бот знову на зв'язку", systemImage: "clock.badge.exclamationmark")
                    .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            } else {
                chips(info.choices, cap: cap)
                    .disabled(locked)
                    .opacity(pending ? 0.55 : 1)
                    .animation(.snappy(duration: 0.25), value: cap)
                Text("Струм росте лише по +5 А після стабільної паузи; при просіданні напруги бот знижує сам.")
                    .font(.caption2).foregroundStyle(.tertiary).fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(Space.m)
        .background {
            let shape = RoundedRectangle(cornerRadius: Radius.inner + 2, style: .continuous)
            ZStack {
                shape.fill(Palette.card2)
                shape.fill(LinearGradient(colors: [tint.opacity(scheme == .dark ? 0.14 : 0.07), .clear],
                                          startPoint: .topLeading, endPoint: .bottomTrailing))
                shape.strokeBorder(tint.opacity(0.16), lineWidth: 0.5)
            }
        }
        .animation(.smooth(duration: 0.35), value: cap)
    }

    /// Rows of `columns` chips; «Авто» takes the rest of the last row (or a full row of its own).
    func chips(_ values: [Int], cap: Int?) -> some View {
        let n = MaxACap.columns
        let rows = stride(from: 0, to: values.count, by: n).map { Array(values[$0..<min($0 + n, values.count)]) }
        let lastFull = (rows.last?.count ?? n) == n
        return Grid(horizontalSpacing: Space.xs, verticalSpacing: Space.xs) {
            ForEach(0..<rows.count, id: \.self) { r in
                GridRow {
                    ForEach(rows[r], id: \.self) { a in
                        CapChip(title: "\(a)", unit: "А", symbol: nil, selected: cap == a, accent: Palette.limit) {
                            store.setChargeCap(a)
                        }
                        .accessibilityLabel("Ліміт \(a) ампер")
                        .accessibilityHint("Бот обмежить струм заряду до \(a) ампер. Спершу попросить підтвердження")
                    }
                    if r == rows.count - 1, !lastFull { auto(cap).gridCellColumns(n - rows[r].count) }
                }
            }
            if lastFull { GridRow { auto(cap).gridCellColumns(n) } }
        }
    }

    func auto(_ cap: Int?) -> some View {
        CapChip(title: "Авто", unit: nil, symbol: "sparkles", selected: cap == nil, accent: Palette.battery) {
            store.setChargeCap(nil)
        }
        .accessibilityLabel("Авто, без ручного ліміту")
        .accessibilityHint("Бот сам вибиратиме струм, до 95 ампер. Спершу попросить підтвердження")
    }

    func status(_ cap: Int?, _ ends: Date?) -> String {
        guard let cap else { return "Авто" }
        var s = "Вручну · \(cap)\u{00A0}А"
        if let e = ends, e > store.now { s += " до " + Fmt.clock(e, tz: store.tz, now: store.now) }
        return s
    }
}

/// 0…max A: the current as a filled track, the cap as an indigo tick (none in «Авто»).
private struct CapGauge: View {
    let amps: Int?
    let cap: Int?
    let max: Int

    var body: some View {
        VStack(spacing: 3) {
            GeometryReader { g in
                let w = g.size.width
                let x = { (a: Int) in w * CGFloat(Swift.min(Swift.max(a, 0), max)) / CGFloat(Swift.max(max, 1)) }
                ZStack(alignment: .leading) {
                    Capsule().fill(Palette.track)
                    if let cap { Capsule().fill(Palette.limit.opacity(0.16)).frame(width: x(cap)) }
                    if let a = amps, a > 0 {
                        Capsule().fill(LinearGradient(colors: [Palette.battery.opacity(0.7), Palette.battery],
                                                      startPoint: .leading, endPoint: .trailing))
                            .frame(width: Swift.max(6, x(a)))
                    }
                    if let cap {
                        RoundedRectangle(cornerRadius: 1).fill(Palette.limit).frame(width: 2.5, height: 12)
                            .offset(x: Swift.min(Swift.max(0, x(cap) - 1.25), w - 2.5))
                    }
                }
                .frame(height: 6).frame(maxHeight: .infinity)
            }
            .frame(height: 12)
            HStack {
                Text(amps.map { "зараз \($0) А" } ?? "зараз —").foregroundStyle(Palette.battery)
                Spacer()
                Text(cap.map { "ліміт \($0) А" } ?? "до \(max) А").foregroundStyle(cap == nil ? Color.secondary : Palette.limit)
            }
            .font(Typo.micro).monospacedDigit()
        }
        .accessibilityHidden(true)   // the header reads both numbers
    }
}

/// One chip: equal width, a soft fill; selected = solid accent with a light top sheen.
private struct CapChip: View {
    let title: String
    let unit: String?
    let symbol: String?
    let selected: Bool
    let accent: Color
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(alignment: .firstTextBaseline, spacing: 1.5) {
                if let symbol { Image(systemName: symbol).font(.system(size: 9, weight: .bold)) }
                Text(title).font(Typo.number(13, .semibold))
                if let unit { Text(unit).font(.system(size: 9.5, weight: .semibold)).opacity(0.7) }
            }
            .lineLimit(1).minimumScaleFactor(0.8)
            .monospacedDigit()
            .frame(maxWidth: .infinity, minHeight: 28)
        }
        .buttonStyle(CapChipStyle(selected: selected, accent: accent))
        .accessibilityAddTraits(selected ? .isSelected : [])
        .accessibilityValue(selected ? "вибрано" : "")
    }
}

private struct CapChipStyle: ButtonStyle {
    let selected: Bool
    let accent: Color

    func makeBody(configuration: Configuration) -> some View { Styled(configuration: configuration, selected: selected, accent: accent) }

    struct Styled: View {
        let configuration: Configuration
        let selected: Bool
        let accent: Color
        @State private var hover = false
        @Environment(\.isEnabled) private var enabled
        @Environment(\.colorScheme) private var scheme

        var body: some View {
            let shape = RoundedRectangle(cornerRadius: Radius.chip, style: .continuous)
            configuration.label
                // dark accents are light tints: dark text on them keeps the contrast
                .foregroundStyle(selected ? (scheme == .dark ? Color.black.opacity(0.85) : Color.white)
                                          : Color.primary.opacity(enabled ? 0.85 : 0.4))
                .background {
                    ZStack {
                        if selected {
                            shape.fill(accent)
                            shape.fill(LinearGradient(colors: [.white.opacity(0.22), .clear], startPoint: .top, endPoint: .center))
                        } else {
                            shape.fill(scheme == .dark ? Color.white.opacity(hover ? 0.12 : 0.07)
                                                       : Color.white.opacity(hover ? 1 : 0.85))
                        }
                        shape.strokeBorder(selected ? Color.white.opacity(0.18) : Color.primary.opacity(0.07), lineWidth: 0.5)
                    }
                    .shadow(color: selected ? accent.opacity(0.35) : .black.opacity(scheme == .dark ? 0 : 0.04),
                            radius: selected ? 5 : 1.5, y: selected ? 2 : 1)
                }
                .scaleEffect(configuration.isPressed ? 0.95 : 1)
                .animation(.snappy(duration: 0.15), value: configuration.isPressed)
                .onHover { hover = $0 && enabled }
                .contentShape(shape)
        }
    }
}
