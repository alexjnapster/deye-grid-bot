import SwiftUI

/// live.json charge.rules: the voltage rule in force. Volts and amps as the bot uses them;
/// native_from is the battery % from which the inverter's own (factory) charging takes over.
struct ChargeRules: Equatable, Sendable {
    var up: Double          // ≥ up: +step
    var floor: Double       // floor…up: hold
    var hard: Double        // hard…floor: −step; < hard: back to start (0 = off)
    var start: Int
    var step: Int
    var max: Int
    var nativeFrom: Double?

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], let up = num(d["up"]), up > 0, up < 400 else { return nil }
        self.up = up
        floor = Swift.min(num(d["floor"]).flatMap { $0 > 0 ? $0 : nil } ?? up, up)
        hard = Swift.min(num(d["hard"]) ?? 0, floor)
        start = Swift.max(1, Int(num(d["start"]) ?? 5))
        step = Swift.max(1, Int(num(d["step"]) ?? 5))
        max = Int(num(d["max"]) ?? 0)
        nativeFrom = num(d["native_from"]).flatMap { $0 > 0 && $0 <= 100 ? $0 : nil }
    }

    enum Zone: Int { case reset, down, hold, up }

    func zone(_ v: Double) -> Zone {
        if v >= up { return .up }
        if v >= floor { return .hold }
        if hard > 0, v < hard { return .reset }
        return .down
    }
}

/// Compact display of the rule, low voltage to high, with the zone the grid is in now outlined:
/// <150 В → 5 А · 150–160 В −5 А · 160–165 В тримає · ≥165 В +5 А; then старт · макс · заводський.
struct ChargeRulesView: View {
    @EnvironmentObject var store: Store
    let rules: ChargeRules

    struct Tile: Identifiable {
        let zone: ChargeRules.Zone
        let volts: String
        let action: String
        let tint: Color
        var id: Int { zone.rawValue }
    }

    var tiles: [Tile] {
        let r = rules
        func v(_ x: Double) -> String { x.rounded() == x ? "\(Int(x))" : String(format: "%.1f", x) }
        var t: [Tile] = []
        if r.hard > 0 { t.append(Tile(zone: .reset, volts: "<\(v(r.hard)) В", action: "\(r.start) А", tint: Palette.red)) }
        if r.floor > r.hard {
            t.append(Tile(zone: .down, volts: r.hard > 0 ? "\(v(r.hard))–\(v(r.floor)) В" : "<\(v(r.floor)) В",
                          action: "−\(r.step) А", tint: Palette.orange))
        }
        if r.up > r.floor { t.append(Tile(zone: .hold, volts: "\(v(r.floor))–\(v(r.up)) В", action: "тримає", tint: .gray)) }
        t.append(Tile(zone: .up, volts: "≥\(v(r.up)) В", action: "+\(r.step) А", tint: Palette.battery))
        return t
    }

    var body: some View {
        let now: ChargeRules.Zone? = store.live.grid == "on" ? (store.live.charge.extra.voltage ?? store.live.voltage).map { rules.zone($0) } : nil   // same voltage as the header
        VStack(alignment: .leading, spacing: Space.s) {
            HStack(spacing: Space.xs) {
                ForEach(tiles) { t in
                    let here = now == t.zone
                    VStack(spacing: 2) {
                        Text(t.action).font(.caption.weight(.semibold)).monospacedDigit()
                            .foregroundStyle(here ? t.tint : .primary)
                        Text(t.volts).font(Typo.micro).monospacedDigit()
                            .foregroundStyle(here ? Palette.voltage : .secondary)
                            .lineLimit(1).minimumScaleFactor(0.8)
                    }
                    .frame(maxWidth: .infinity).padding(.vertical, Space.s)
                    .background(RoundedRectangle(cornerRadius: Radius.chip, style: .continuous)
                        .fill(here ? t.tint.opacity(0.16) : Palette.card2))
                    .overlay(RoundedRectangle(cornerRadius: Radius.chip, style: .continuous)
                        .strokeBorder(here ? Palette.voltage : Color.primary.opacity(0.05), lineWidth: here ? 1.5 : 0.5))
                    .overlay(alignment: .top) {
                        if here {
                            Image(systemName: "arrowtriangle.down.fill").font(.system(size: 7)).foregroundStyle(Palette.voltage)
                                .offset(y: -6).transition(.opacity)
                        }
                    }
                    .accessibilityElement(children: .combine)
                    .accessibilityAddTraits(here ? .isSelected : [])
                    .help("Як бот змінює струм заряду, коли напруга в цьому діапазоні" + (here ? " · зараз тут" : ""))
                }
            }
            .animation(.smooth(duration: 0.35), value: now)
            HStack(spacing: 6) {
                Text("старт \(rules.start) А")
                if rules.max > 0 { Text("·"); Text("макс \(rules.max) А") }
                if let n = rules.nativeFrom { Text("·"); Text("з \(Int(n))% заводський") }
            }
            .font(.caption).foregroundStyle(.secondary).monospacedDigit()
            .help(rules.nativeFrom.map { "Від \(Int($0))% заряду батареї працює заводське налаштування інвертора" } ?? "")
        }
    }
}
