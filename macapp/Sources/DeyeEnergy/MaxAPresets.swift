import SwiftUI

// «Ліміт заряду» (2026-12-18): quick charge-current presets on the charging card, with an «Авто | Вручну» toggle.
//  • Авто: a chip is a STARTING POINT. The bot climbs to N fast (its own +15 A steps with short holds, down on a sag),
//    then normal auto control carries on from there. A chip below the current amps lowers at once.
//  • Вручну: manual charge control. Auto's own decisions stop; a chip is the level the bot ramps to safely and holds
//    (12 h at most). Step-downs on sag, the 5 A start after a grid loss and the F56 holds still apply.
// The widget never writes Max A Charge to the inverter: it only drops preset.request for the bot, the same path as the
// other preset chips (Presets.swift). Going back to Авто from Вручну sends cap_clear.

/// live.json presets.amps: {choices, max, manual, ends, mode?, target?}. Every key optional: older bots lack it.
struct AmpsCap: Equatable, Sendable {
    var choices: [Int]
    var max: Int
    var manual: Int?
    var target: Int?
    var ends: Date?
    var mode: String?           // "fixed_a" / "fixed" / "manual" = Вручну; anything else = Авто

    init?(_ any: Any?) {
        guard let d = any as? [String: Any] else { return nil }
        choices = ((d["choices"] as? [Any]) ?? []).compactMap { num($0).map { Int($0) } }.filter { $0 > 0 }
        max = Int(num(d["max"]) ?? Double(MaxACap.max))
        manual = num(d["manual"]).map { Int($0) }
        target = num(d["target"]).map { Int($0) }
        ends = num(d["ends"]).map { Date(timeIntervalSince1970: $0) }
        mode = d["mode"] as? String
    }
}

enum MaxACap {
    /// The chips when live.json has no presets.amps.choices (the bot's list).
    static let values = [5, 10, 15, 20, 30, 40, 60, 80, 95]   // 95 shows as «Макс»
    static let max = 95
    static let columns = 5

    enum Mode: String, Hashable { case auto, manual }

    enum Ask { case start(Int), fixed(Int), clear }

    /// THE request shapes, in one place (names may still change on the bot side). Change the wire format here only.
    static func request(_ ask: Ask) -> [String: Any] {
        switch ask {
        case .start(let n): return ["preset": "start_a", "amps": n, "source": "widget"]
        case .fixed(let n): return ["preset": "fixed_a", "amps": n, "source": "widget"]
        case .clear: return ["preset": "cap_clear", "source": "widget"]
        }
    }

    /// The last request this widget sent: the fallback while the bot does not report the mode / climb target.
    static let sentModeKey = "maxa.sentMode"
    static let startKey = "maxa.startAmps", startAtKey = "maxa.startAt"
    static var startTTL: TimeInterval = 2 * 3600
}

/// What the card shows: the mode in force, the manual level, the Авто climb target, ceiling and chips.
struct AmpsInfo: Equatable {
    var mode: MaxACap.Mode
    var level: Int?             // Вручну: the level held
    var target: Int?            // Авто: where the fast climb is heading (nil once reached)
    var ends: Date?
    var choices: [Int]
    var max: Int
}

extension Store {
    var ampsInfo: AmpsInfo {
        let p = live.ext.presets
        let a = p?.amps
        let kind = p?.capKind
        let reported: MaxACap.Mode? = {
            if let m = a?.mode?.lowercased() { return m.hasPrefix("fixed") || m == "manual" ? .manual : .auto }
            if let kind { return kind.hasPrefix("fixed") ? .manual : .auto }
            return nil
        }()
        let sent = UserDefaults.standard.string(forKey: MaxACap.sentModeKey).flatMap(MaxACap.Mode.init(rawValue:))
        let held = a?.manual ?? (kind?.hasPrefix("fixed") == true || (p?.capManual ?? false) ? p?.capAmps : nil)
        let mode: MaxACap.Mode = held == nil ? .auto : (reported ?? sent ?? .auto)
        var target: Int?
        if mode == .auto {
            target = a?.target ?? (reported == .auto ? a?.manual : nil)
            if target == nil, let n = UserDefaults.standard.object(forKey: MaxACap.startKey) as? Int,
               let at = UserDefaults.standard.object(forKey: MaxACap.startAtKey) as? Double,
               now.timeIntervalSince1970 - at < MaxACap.startTTL { target = n }
            if let t = target, let x = ampsNow, x >= t { target = nil }   // reached: normal auto from here
        }
        var choices = (a?.choices).flatMap { $0.isEmpty ? nil : $0 } ?? MaxACap.values
        let top = a?.max ?? MaxACap.max
        if top >= MaxACap.max, !choices.contains(where: { $0 >= MaxACap.max }) { choices.append(top) }   // the bot lists 5..80 and max 95: «Макс» always ends the row
        return AmpsInfo(mode: mode, level: mode == .manual ? held : nil, target: target,
                        ends: mode == .manual ? (a?.ends ?? p?.capEnds) : nil, choices: choices, max: a?.max ?? MaxACap.max)
    }

    /// What the step rule holds now (the same number as «Як заряджається»).
    var ampsNow: Int? { live.ext.safety?.amps ?? live.charge.amps }

    /// Confirm, then ask the bot. Nothing goes to the inverter from here. True when the request was written.
    @discardableResult
    func askAmps(_ ask: MaxACap.Ask) -> Bool {
        guard busy == nil, !requestPending(Req.preset), !dataIsOld else { return false }
        let title: String, message: String, ok: String, toast: String
        switch ask {
        case .start(let n):
            let lower = ampsNow.map { n < $0 } ?? false
            title = lower ? "Знизити до \(n) А одразу, далі бот керує сам" : "Швидкий підйом до \(n) А, далі бот керує сам"
            message = "Якщо напруга просяде — бот знизить сам.\n\nНа інвертор напряму нічого не надсилається: запит іде боту."
            ok = lower ? "Знизити до \(n) А" : "Підняти до \(n) А"
            toast = "Запит надіслано: бот " + (lower ? "знизить до \(n) А" : "швидко підніметься до \(n) А")
        case .fixed(let n):
            title = "Ручне керування: бот не змінює заряд сам, тримає \(n) А (до 12 год). Безпека при просіданні напруги діє"
            message = "Бот дійде до \(n) А кроками +5 А з паузами й триматиме. Після зникнення світла він почне з 5 А, "
                + "на F56 — чекатиме. Повернути авто: перемикач «Авто»."
            ok = "Тримати \(n) А"; toast = "Ручне керування: \(n) А надіслано боту"
        case .clear:
            title = "Повернути авто-керування?"
            message = "Бот знову сам вибиратиме струм: кроками +5 А після стабільної паузи, "
                + "до \(ampsInfo.max) А або меж мережі й батареї. Якщо напруга просяде — бот знизить сам."
            ok = "Авто"; toast = "Запит надіслано: бот повернеться до авто"
        }
        guard Dialogs.confirm(title: title, message: message, ok: ok) else { return false }
        var body = MaxACap.request(ask)
        body["requested_at"] = Date().timeIntervalSince1970
        guard sendRequest(Req.preset, json: body) else { return false }
        let d = UserDefaults.standard
        switch ask {
        case .start(let n):
            d.set(MaxACap.Mode.auto.rawValue, forKey: MaxACap.sentModeKey)
            d.set(n, forKey: MaxACap.startKey); d.set(Date().timeIntervalSince1970, forKey: MaxACap.startAtKey)
        case .fixed:
            d.set(MaxACap.Mode.manual.rawValue, forKey: MaxACap.sentModeKey); d.removeObject(forKey: MaxACap.startKey)
        case .clear:
            d.set(MaxACap.Mode.auto.rawValue, forKey: MaxACap.sentModeKey); d.removeObject(forKey: MaxACap.startKey)
        }
        syncRequests()
        show(toast, ok: true)
        return true
    }
}

/// Header + status pill, the «Авто | Вручну» toggle, a slim gauge (current vs target/level), and 4 × 2 chips.
struct MaxACapCard: View {
    @EnvironmentObject var store: Store
    @Environment(\.colorScheme) private var scheme
    /// The toggle as the user set it before anything was sent (nil = follow the bot).
    @State private var picked: MaxACap.Mode?

    var body: some View {
        let info = store.ampsInfo
        let shown = picked ?? info.mode
        let amps = store.ampsNow
        let pending = store.requestPending(Req.preset)
        let locked = store.dataIsOld || pending || store.busy != nil
        let manualOn = info.mode == .manual
        let tint = manualOn ? Palette.orange : Palette.battery
        let accent = shown == .manual ? Palette.orange : Palette.limit
        VStack(alignment: .leading, spacing: Space.m) {
            header(info, amps: amps, pending: pending, manualOn: manualOn, tint: tint)
            toggle(info, shown: shown).disabled(locked)

            CapGauge(amps: amps, mark: manualOn ? info.level : info.target, max: info.max, manual: manualOn)

            if store.dataIsOld {
                Label("Дані застарілі: струм можна змінити, коли бот знову на зв'язку", systemImage: "clock.badge.exclamationmark")
                    .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            } else {
                chips(info.choices, selected: shown == .manual ? (manualOn ? info.level : nil) : (manualOn ? nil : info.target),
                      mode: shown, accent: accent)
                    .disabled(locked)
                    .opacity(pending ? 0.55 : 1)
                Text(shown == .auto
                     ? "Авто: чип — швидкий підйом до обраного струму, далі бот керує сам. При просіданні напруги знижує."
                     : "Вручну: авто вимкнено, бот дійде до обраного струму по +5\u{00A0}А і триматиме до 12 год. Безпека при просіданні діє.")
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
        .animation(.smooth(duration: 0.35), value: info)
        .animation(.smooth(duration: 0.3), value: shown)
        .onChange(of: info.mode) { picked = nil }
    }

    func header(_ info: AmpsInfo, amps: Int?, pending: Bool, manualOn: Bool, tint: Color) -> some View {
        HStack(alignment: .center, spacing: Space.s) {
                Image(systemName: manualOn ? "hand.raised.fill" : "dial.medium")
                    .font(.system(size: 12, weight: .semibold)).foregroundStyle(tint)
                    .accessibilityHidden(true)
                Text("Струм заряду").font(.callout.weight(.semibold))
                Spacer(minLength: 0)
                if pending {
                    HStack(spacing: 5) {
                        ProgressView().controlSize(.mini)
                        Text("Чекаю на бота…").font(.caption).foregroundStyle(.secondary)
                    }
                } else {
                    StatusPill(info: info, amps: amps, ends: endsText(info), color: tint)
                }
            }
            .accessibilityElement(children: .combine)
            .accessibilityLabel("Струм заряду")
            .accessibilityValue(pending ? "чекаю на бота" : spoken(info, amps))

    }

    func toggle(_ info: AmpsInfo, shown: MaxACap.Mode) -> some View {
        let title: (MaxACap.Mode) -> String = { $0 == .auto ? "Авто" : "Вручну" }
        let symbol: (MaxACap.Mode) -> String = { $0 == .auto ? "sparkles" : "hand.raised.fill" }
        let tint: (MaxACap.Mode) -> Color? = { $0 == .auto ? Palette.battery : Palette.orange }
        let hint = "Авто: бот керує струмом сам, чип лише швидко піднімає до обраного. Вручну вимикає автоматичне керування: бот тримає обраний струм до 12 годин"
        let bar = SegmentBar<MaxACap.Mode>(items: [.auto, .manual], selection: shown, title: title, symbol: symbol, tint: tint) { m in
            pick(m, info)
        }
        return bar
            .accessibilityElement(children: .contain)
            .accessibilityLabel("Режим керування зарядом")
            .accessibilityValue(title(shown))
            .accessibilityHint(hint)
    }

    /// Toggle: back to Авто while manual control is on = cap_clear (confirmed); otherwise it only changes what chips mean.
    func pick(_ m: MaxACap.Mode, _ info: AmpsInfo) {
        if m == .auto, info.mode == .manual {
            if store.askAmps(.clear) { picked = nil }
        } else {
            picked = m == info.mode ? nil : m
        }
    }

    /// 5 columns: 5 10 15 20 30 / 40 60 80 [ ⚡ Макс ]: a «Макс» chip ending a short row takes the rest of it.
    func chips(_ values: [Int], selected: Int?, mode: MaxACap.Mode, accent: Color) -> some View {
        let n = MaxACap.columns
        let rows = stride(from: 0, to: values.count, by: n).map { Array(values[$0..<min($0 + n, values.count)]) }
        return Grid(horizontalSpacing: Space.xs, verticalSpacing: Space.xs) {
            ForEach(0..<rows.count, id: \.self) { r in
                GridRow {
                    ForEach(rows[r], id: \.self) { a in
                        let isMax = a >= MaxACap.max
                        chip(a, selected: selected == a, mode: mode, accent: accent)
                            .gridCellColumns(isMax && a == rows[r].last ? n - rows[r].count + 1 : 1)
                    }
                }
            }
        }
    }

    func chip(_ a: Int, selected: Bool, mode: MaxACap.Mode, accent: Color) -> some View {
        let isMax = a >= MaxACap.max
        let label = isMax ? "Максимум, \(a) ампер" : (mode == .auto ? "Швидко до \(a) ампер" : "Тримати \(a) ампер вручну")
        let hint = mode == .auto
            ? "Бот швидко підніметься до \(a) ампер, наскільки дозволить напруга, далі керуватиме сам. Спершу попросить підтвердження"
            : "Автоматичне керування вимкнеться, бот триматиме \(a) ампер. Спершу попросить підтвердження"
        return CapChip(title: isMax ? "Макс" : "\(a)", unit: isMax ? "\u{2009}· \(a) А" : "А", symbol: isMax ? "bolt.fill" : nil,
                       selected: selected, accent: accent, hero: isMax) {
            store.askAmps(mode == .auto ? .start(a) : .fixed(a))
        }
        .accessibilityLabel(label)
        .accessibilityHint(hint)
    }

    func endsText(_ info: AmpsInfo) -> String? {
        guard let e = info.ends, e > store.now else { return nil }
        return Fmt.clock(e, tz: store.tz, now: store.now)
    }

    func spoken(_ info: AmpsInfo, _ amps: Int?) -> String {
        if info.mode == .manual, let l = info.level {
            return "Вручну, тримаю \(l) ампер" + (endsText(info).map { " до \($0)" } ?? "") + (amps.map { ", зараз \($0)" } ?? "")
        }
        if let t = info.target, let a = amps { return "Авто, швидкий підйом з \(a) до \(t) ампер" }
        return "Авто" + (amps.map { ", зараз \($0) ампер" } ?? "")
    }
}

/// «Авто · ↑ 25 → 40 А» (arrow pulses), «Авто · зараз X А» or «Вручну · 40 А до HH:MM».
private struct StatusPill: View {
    let info: AmpsInfo
    let amps: Int?
    let ends: String?
    let color: Color
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        HStack(spacing: 3) {
            if info.mode == .manual, let l = info.level {
                Text("Вручну · \(l)\u{00A0}А" + (ends.map { " до \($0)" } ?? ""))
            } else if let t = info.target, let a = amps {
                Text("Авто ·")
                Image(systemName: "arrow.up").font(.system(size: 9, weight: .heavy))
                    .symbolEffect(.pulse, options: .repeating, isActive: !reduceMotion)
                Text("\(a) → \(t)\u{00A0}А").contentTransition(.numericText())
            } else {
                Text("Авто" + (amps.map { " · зараз \($0)\u{00A0}А" } ?? ""))
            }
        }
        .font(.caption.weight(.semibold)).monospacedDigit()
        .foregroundStyle(color)
        .padding(.horizontal, Space.s).padding(.vertical, 3)
        .background(Capsule().fill(color.opacity(0.14)))
        .overlay(Capsule().strokeBorder(color.opacity(0.18), lineWidth: 0.5))
    }
}

/// 0…max A: the current as a filled track; the Авто target (indigo) or the Вручну level (orange) as a tick.
private struct CapGauge: View {
    let amps: Int?
    let mark: Int?
    let max: Int
    var manual = false

    var body: some View {
        let c = manual ? Palette.orange : Palette.limit
        VStack(spacing: 3) {
            GeometryReader { g in
                let w = g.size.width
                let x = { (a: Int) in w * CGFloat(Swift.min(Swift.max(a, 0), max)) / CGFloat(Swift.max(max, 1)) }
                ZStack(alignment: .leading) {
                    Capsule().fill(Palette.track)
                    if let mark { Capsule().fill(c.opacity(0.16)).frame(width: x(mark)) }
                    if let a = amps, a > 0 {
                        Capsule().fill(LinearGradient(colors: [Palette.battery.opacity(0.7), Palette.battery],
                                                      startPoint: .leading, endPoint: .trailing))
                            .frame(width: Swift.max(6, x(a)))
                    }
                    if let mark {
                        RoundedRectangle(cornerRadius: 1).fill(c).frame(width: 2.5, height: 12)
                            .offset(x: Swift.min(Swift.max(0, x(mark) - 1.25), w - 2.5))
                    }
                }
                .frame(height: 6).frame(maxHeight: .infinity)
            }
            .frame(height: 12)
            HStack {
                Text(amps.map { "зараз \($0) А" } ?? "зараз —").foregroundStyle(Palette.battery)
                Spacer()
                Text(mark.map { manual ? "тримати \($0) А" : "ціль \($0) А" } ?? "до \(max) А")
                    .foregroundStyle(mark == nil ? Color.secondary : c)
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
    var hero = false            // «Макс»: a soft accent wash even when not selected
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(alignment: .firstTextBaseline, spacing: 1.5) {
                if let symbol { Image(systemName: symbol).font(.system(size: 10, weight: .bold)).padding(.trailing, 2) }
                Text(title).font(Typo.number(13, .semibold))
                if let unit { Text(unit).font(.system(size: 9.5, weight: .semibold)).opacity(0.7) }
            }
            .lineLimit(1).minimumScaleFactor(0.8)
            .monospacedDigit()
            .frame(maxWidth: .infinity, minHeight: 28)
        }
        .buttonStyle(CapChipStyle(selected: selected, accent: accent, hero: hero))
        .accessibilityAddTraits(selected ? .isSelected : [])
        .accessibilityValue(selected ? "вибрано" : "")
    }
}

private struct CapChipStyle: ButtonStyle {
    let selected: Bool
    let accent: Color
    var hero = false

    func makeBody(configuration: Configuration) -> some View {
        Styled(configuration: configuration, selected: selected, accent: accent, hero: hero)
    }

    struct Styled: View {
        let configuration: Configuration
        let selected: Bool
        let accent: Color
        let hero: Bool
        @State private var hover = false
        @Environment(\.isEnabled) private var enabled
        @Environment(\.colorScheme) private var scheme

        var body: some View {
            let shape = RoundedRectangle(cornerRadius: Radius.chip, style: .continuous)
            configuration.label
                // dark accents are light tints: dark text on them keeps the contrast
                .foregroundStyle(selected ? (scheme == .dark ? Color.black.opacity(0.85) : Color.white)
                                 : hero ? accent.opacity(enabled ? 1 : 0.4) : Color.primary.opacity(enabled ? 0.85 : 0.4))
                .background {
                    ZStack {
                        if selected {
                            shape.fill(accent)
                            shape.fill(LinearGradient(colors: [.white.opacity(0.22), .clear], startPoint: .top, endPoint: .center))
                        } else {
                            shape.fill(scheme == .dark ? Color.white.opacity(hover ? 0.12 : 0.07)
                                                       : Color.white.opacity(hover ? 1 : 0.85))
                            if hero {
                                shape.fill(LinearGradient(colors: [accent.opacity(hover ? 0.10 : 0.06), accent.opacity(hover ? 0.26 : 0.18)],
                                                          startPoint: .leading, endPoint: .trailing))
                            }
                        }
                        shape.strokeBorder(selected ? Color.white.opacity(0.18) : hero ? accent.opacity(0.35) : Color.primary.opacity(0.07),
                                           lineWidth: hero && !selected ? 0.75 : 0.5)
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
