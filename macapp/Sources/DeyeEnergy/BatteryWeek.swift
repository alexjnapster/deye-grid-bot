import SwiftUI

/// «Здоров'я батареї»: the bot's weekly report (live.json battery_week) — verdict, summary, this week
/// against the week before, tips. Every number is the bot's; missing ones are simply not shown.
struct BatteryWeekView: View {
    @EnvironmentObject var store: Store
    let r: BatteryWeekReport

    var body: some View {
        let watch = r.verdict == "watch"
        VStack(alignment: .leading, spacing: Space.s) {
            HStack(alignment: .firstTextBaseline) {
                SectionTitle(text: "Здоров'я батареї", symbol: "heart.text.square")
                Spacer()
                if let v = r.verdict {
                    Label(v == "watch" ? "Варто глянути" : "Усе добре",
                          systemImage: v == "watch" ? "exclamationmark.circle.fill" : "checkmark.circle.fill")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(watch ? Palette.orange : Palette.green)
                        .padding(.horizontal, 8).padding(.vertical, 3)
                        .background(Capsule().fill((watch ? Palette.orange : Palette.green).opacity(0.14)))
                }
            }
            if let t = r.text { Text(t).font(.callout).fixedSize(horizontal: false, vertical: true) }
            if let w = r.week {
                let p = r.prev
                let tiles = weekTiles(w, p)
                if !tiles.isEmpty {
                    HStack(spacing: Space.s) {
                        ForEach(tiles, id: \.label) { t in tile(t) }
                    }
                }
                let extra = extraLine(w)
                if !extra.isEmpty {
                    Text(extra).font(.caption).foregroundStyle(.secondary).monospacedDigit()
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            if let h = r.health {
                let line = healthLine(h)
                if !line.isEmpty {
                    Label(line, systemImage: "battery.100percent")
                        .font(.caption).foregroundStyle(.secondary).monospacedDigit()
                }
            }
            if !r.tips.isEmpty {
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(r.tips, id: \.self) { k in
                        let t = Self.tip(k)
                        HStack(alignment: .firstTextBaseline, spacing: 6) {
                            Label(t.title, systemImage: t.symbol)
                                .font(.caption.weight(.semibold)).foregroundStyle(Palette.orange)
                                .padding(.horizontal, 7).padding(.vertical, 2)
                                .background(Capsule().fill(Palette.orange.opacity(0.12)))
                                .fixedSize()
                            Text(t.text).font(.caption).foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                }
            }
            if let at = r.at {
                Text("За 7 днів · оновлено \(Fmt.clock(at, tz: store.tz, now: store.now))")
                    .font(.caption2).foregroundStyle(.tertiary)
            }
        }
    }

    // MARK: tiles

    struct Tile { let value: String; let label: String; let trend: String?; let good: Bool?; let color: Color }

    /// Arrow against the week before: "↑0.4" / "↓3". `higherIsBetter` nil: neutral grey.
    func trend(_ now: Double?, _ was: Double?, digits: Int, higherIsBetter: Bool?) -> (String, Bool?)? {
        guard let n = now, let w = was else { return nil }
        let d = n - w
        let eps = digits == 0 ? 0.5 : 0.05
        if abs(d) < eps { return ("=", nil) }
        let s = (d > 0 ? "↑" : "↓") + String(format: "%.\(digits)f", abs(d))
        return (s, higherIsBetter.map { $0 == (d > 0) })
    }

    func weekTiles(_ w: BatteryWeekReport.Stats, _ p: BatteryWeekReport.Stats?) -> [Tile] {
        var out: [Tile] = []
        if let c = w.cycles {
            let t = trend(c, p?.cycles, digits: 1, higherIsBetter: nil)
            out.append(Tile(value: String(format: c < 10 ? "%.1f" : "%.0f", c), label: "циклів", trend: t?.0, good: t?.1, color: .primary))
        }
        if let m = w.minSoc {
            let t = trend(m, p?.minSoc, digits: 0, higherIsBetter: true)
            out.append(Tile(value: "\(Int(m.rounded()))%", label: "мін. заряд", trend: t?.0, good: t?.1,
                            color: m < 15 ? Palette.red : m < 25 ? Palette.orange : .primary))
        }
        if let o = w.outKWh {
            let t = trend(o, p?.outKWh, digits: 1, higherIsBetter: nil)
            out.append(Tile(value: String(format: o < 100 ? "%.1f" : "%.0f", o), label: "кВт·год віддала", trend: t?.0, good: t?.1, color: .primary))
        }
        return out
    }

    func extraLine(_ w: BatteryWeekReport.Stats) -> String {
        var parts: [String] = []
        if let i = w.inKWh { parts.append(String(format: "прийняла %.1f кВт·год", i)) }
        if w.tempMin != nil || w.tempMax != nil {
            let lo = Int((w.tempMin ?? w.tempMax!).rounded()), hi = Int((w.tempMax ?? w.tempMin!).rounded())
            parts.append(lo == hi ? "\(hi) °C" : "\(lo)–\(hi) °C")
        }
        if let d = w.deep, d >= 1 { parts.append("глибоких розрядів: \(Int(d))") }
        if let l = w.lowHours, l >= 0.1 { parts.append("нижче 20%: " + Self.hours(l)) }
        if let f = w.fullHours, f >= 0.1 { parts.append("на 100%: " + Self.hours(f)) }
        if let m = w.minSoc, let at = w.minSocAt, m < 99 { parts.append("мінімум \(Fmt.clock(at, tz: store.tz, now: store.now))") }
        let s = parts.joined(separator: " · ")
        return s.prefix(1).uppercased() + s.dropFirst()
    }

    func healthLine(_ h: BatteryHealth) -> String {
        var parts: [String] = []
        if let k = h.capacityKWh {
            parts.append(String(format: "Ємність %.1f кВт·год", k) + (h.pctOfRated.map { " (\(Int($0.rounded()))%)" } ?? ""))
        }
        if let e = h.efficiencyPct { parts.append("ККД \(Int(e.rounded()))%") }
        if let y = h.fadePctYear { parts.append(String(format: "старіння ≈%.1f%%/рік", abs(y))) }
        return parts.joined(separator: " · ")
    }

    static let tileHelp: [String: String] = [
        "циклів": "Повних циклів за тиждень: уся віддана енергія ÷ ємність батареї. Стрілка — порівняно з минулим тижнем",
        "мін. заряд": "Найнижчий заряд за тиждень. Що вище — то краще для батареї",
        "кВт·год віддала": "Скільки енергії батарея віддала будинку за тиждень",
    ]

    static func hours(_ h: Double) -> String {
        h < 1 ? "\(Int((h * 60).rounded())) хв" : String(format: h < 10 ? "%.1f год" : "%.0f год", h)
    }

    static func tip(_ k: String) -> (title: String, symbol: String, text: String) {
        switch k {
        case "deep": return ("Глибокі розряди", "battery.25percent", "часто нижче 20% — батарея старіє швидше")
        case "cold": return ("Холодно", "thermometer.snowflake", "заряд повільніший, доступна ємність менша")
        case "hot": return ("Жарко", "thermometer.sun.fill", "висока температура прискорює старіння")
        case "capacity": return ("Ємність", "chart.line.downtrend.xyaxis", "ємність помітно менша за номінальну")
        default: return (k, "info.circle", "")
        }
    }

    func tile(_ t: Tile) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack(alignment: .firstTextBaseline, spacing: 3) {
                Text(t.value).font(Typo.number(17)).monospacedDigit().foregroundStyle(t.color)
                    .lineLimit(1).minimumScaleFactor(0.7)
                if let tr = t.trend {
                    Text(tr).font(.caption2.weight(.semibold)).monospacedDigit()
                        .foregroundStyle(t.good == nil ? Color.secondary : t.good! ? Palette.green : Palette.orange)
                        .lineLimit(1).fixedSize()
                }
            }
            Text(t.label).font(.caption2).foregroundStyle(.secondary).lineLimit(1).minimumScaleFactor(0.75)
        }
        .help(Self.tileHelp[t.label] ?? "")
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(Space.m)
        .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(Palette.card2))
        .accessibilityElement(children: .combine)
    }
}
