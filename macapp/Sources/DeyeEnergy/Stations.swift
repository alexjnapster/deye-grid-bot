import SwiftUI

// MARK: - EcoFlow / Anker power stations (live.json "stations", written by the bot)

struct Station: Identifiable, Equatable {
    let id: String
    let brand: String
    let model: String
    let name: String
    let important: Bool
    let online: Bool
    let soc: Double?
    let inW: Double?
    let outW: Double?
    let minutesLeft: Double?
    let state: String          // charging | discharging | idle
    let updated: Date?

    init?(_ d: [String: Any]) {
        guard let id = d["id"] as? String else { return nil }
        self.id = id
        brand = d["brand"] as? String ?? ""
        model = d["model"] as? String ?? ""
        name = d["name"] as? String ?? id
        important = d["important"] as? Bool ?? false
        online = d["online"] as? Bool ?? false
        soc = num(d["soc"])
        inW = num(d["in_w"])
        outW = num(d["out_w"])
        minutesLeft = num(d["minutes_left"])
        state = d["state"] as? String ?? "idle"
        updated = num(d["updated"]).map { Date(timeIntervalSince1970: $0) }
    }

    static func list(_ any: Any?) -> [Station] {
        guard let d = any as? [String: Any], let units = d["units"] as? [[String: Any]] else { return [] }
        return units.compactMap(Station.init)
    }

    var charging: Bool { state == "charging" }
    var discharging: Bool { state == "discharging" }

    var symbol: String {
        guard online else { return "battery.0percent" }
        if charging { return "battery.100percent.bolt" }
        let s = soc ?? 0
        return s >= 88 ? "battery.100percent" : s >= 63 ? "battery.75percent" : s >= 38 ? "battery.50percent"
            : s >= 13 ? "battery.25percent" : "battery.0percent"
    }

    /// "живить 1.2 кВт · ≈ 5 год" / "заряд 800 Вт · повна через 40 хв" / "очікує"
    var detail: String {
        guard online else { return "не на зв'язку" }
        var parts: [String] = []
        if charging { parts.append("заряд \(Fmt.power(inW))") }
        else if discharging { parts.append("живить \(Fmt.power(outW))") }
        else { parts.append("очікує") }
        if let m = minutesLeft, m > 0 {
            parts.append(charging ? "повна через \(Fmt.duration(m * 60))" : "≈ \(Fmt.duration(m * 60))")
        }
        return parts.joined(separator: " · ")
    }
}

struct StationsCard: View {
    @EnvironmentObject var store: Store

    var body: some View {
        let all = store.live.stations
        let main = all.filter(\.important)
        let rest = all.filter { !$0.important }
        VStack(alignment: .leading, spacing: Space.m) {
            HStack {
                SectionTitle(text: "Зарядні станції", symbol: "powerplug.portrait.fill")
                Spacer()
                let low = all.filter { $0.online && ($0.soc ?? 100) < 25 }.count
                if low > 0 { Pill(text: "\(low) низький заряд", color: Palette.red) }
            }
            ForEach(main) { s in HeroStation(station: s, animate: store.panelVisible) }
            if !rest.isEmpty {
                VStack(spacing: 0) {
                    ForEach(Array(rest.enumerated()), id: \.element.id) { i, s in
                        if i > 0 { Divider().padding(.leading, 36) }
                        StationRow(station: s)
                    }
                }
                .padding(.horizontal, Space.m).padding(.vertical, Space.xs)
                .background(RoundedRectangle(cornerRadius: Radius.inner + 2, style: .continuous).fill(Palette.card2))
            }
        }
        .card()
        .animation(.smooth(duration: 0.35), value: all)
    }
}

/// The important station: big number, a long bar, power in and out.
struct HeroStation: View {
    let station: Station
    var animate = true

    var body: some View {
        let s = station
        let c = s.online ? Palette.soc(s.soc) : Color.secondary
        VStack(alignment: .leading, spacing: Space.s) {
            HStack(alignment: .firstTextBaseline) {
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 5) {
                        Image(systemName: "star.fill").font(.system(size: 9, weight: .bold)).foregroundStyle(Palette.yellow)
                        Text(s.name).font(.callout.weight(.semibold)).lineLimit(1)
                    }
                    Text([s.brand, s.model].filter { !$0.isEmpty }.joined(separator: " · "))
                        .font(.caption2).foregroundStyle(.tertiary)
                }
                Spacer()
                HStack(alignment: .firstTextBaseline, spacing: 1) {
                    Text(s.soc.map { "\(Int($0.rounded()))" } ?? "—")
                        .font(Typo.number(30)).monospacedDigit().lineLimit(1).minimumScaleFactor(0.7)
                        .foregroundStyle(s.online ? Color.primary : Color.secondary)
                        .contentTransition(.numericText(value: s.soc ?? 0))
                    Text("%").font(Typo.number(14, .medium)).foregroundStyle(.secondary)
                }
            }
            SocBar(soc: s.soc, color: c, charging: s.charging && animate, height: 8)
            HStack(spacing: Space.m) {
                flow("arrow.down", s.inW, Palette.battery, "Вхід")
                flow("arrow.up", s.outW, Palette.home, "Вихід")
                Spacer()
                Text(s.detail).font(.caption).foregroundStyle(s.online ? Color.secondary : Palette.orange)
                    .monospacedDigit().lineLimit(1).minimumScaleFactor(0.8)
            }
        }
        .padding(Space.m)
        .background(RoundedRectangle(cornerRadius: Radius.inner + 2, style: .continuous).fill(Palette.card2))
        .overlay(RoundedRectangle(cornerRadius: Radius.inner + 2, style: .continuous)
            .strokeBorder(c.opacity(0.25), lineWidth: 0.5))
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(s.name), \(s.soc.map { "\(Int($0.rounded())) відсотків" } ?? "невідомо"), \(s.detail)")
    }

    func flow(_ symbol: String, _ w: Double?, _ color: Color, _ help: String) -> some View {
        HStack(spacing: 3) {
            Image(systemName: symbol).font(.system(size: 9, weight: .bold)).foregroundStyle(color)
            Text(Fmt.power(w)).font(.caption.weight(.semibold)).monospacedDigit()
                .foregroundStyle((w ?? 0) > 0 ? Color.primary : Color.secondary)
                .contentTransition(.numericText())
        }
        .help(help)
    }
}

struct StationRow: View {
    let station: Station

    var body: some View {
        let s = station
        let c = s.online ? Palette.soc(s.soc) : Color.secondary
        HStack(spacing: Space.s) {
            Image(systemName: s.symbol)
                .font(.system(size: 15)).symbolRenderingMode(.hierarchical)
                .foregroundStyle(c).frame(width: 26)
            VStack(alignment: .leading, spacing: 1) {
                Text(s.name).font(.callout).lineLimit(1)
                Text(s.detail).font(.caption2).foregroundStyle(s.online ? Color.secondary : Palette.orange)
                    .monospacedDigit().lineLimit(1).minimumScaleFactor(0.85)
            }
            .layoutPriority(1)
            Spacer(minLength: Space.s)
            SocBar(soc: s.soc, color: c, charging: false, height: 5).frame(width: 44)
            Text(s.soc.map { "\(Int($0.rounded()))%" } ?? "—")
                .font(.callout.weight(.semibold)).monospacedDigit()
                .foregroundStyle(s.online ? Color.primary : Color.secondary)
                .frame(width: 42, alignment: .trailing)
                .contentTransition(.numericText(value: s.soc ?? 0))
        }
        .padding(.vertical, 7)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(s.name), \(s.soc.map { "\(Int($0.rounded())) відсотків" } ?? "невідомо"), \(s.detail)")
    }
}

struct SocBar: View {
    let soc: Double?
    let color: Color
    var charging = false
    var height: CGFloat = 6
    @State private var shimmer = false

    var body: some View {
        let frac = min(1, max(0, (soc ?? 0) / 100))
        GeometryReader { g in
            ZStack(alignment: .leading) {
                Capsule().fill(Palette.track)
                Capsule()
                    .fill(LinearGradient(colors: [color.opacity(0.7), color], startPoint: .leading, endPoint: .trailing))
                    .frame(width: max(height, g.size.width * frac))
                    .overlay(alignment: .leading) {
                        if charging {   // a soft light running along the bar while it charges
                            Capsule().fill(LinearGradient(colors: [.clear, .white.opacity(0.45), .clear],
                                                          startPoint: .leading, endPoint: .trailing))
                                .frame(width: 30)
                                .offset(x: shimmer ? max(0, g.size.width * frac - 30) : 0)
                                .animation(.easeInOut(duration: 1.6).repeatForever(autoreverses: false), value: shimmer)
                                .onAppear { shimmer = true }
                                .onDisappear { shimmer = false }
                        }
                    }
                    .clipShape(Capsule())
                    .animation(.spring(duration: 0.8), value: frac)
            }
        }
        .frame(height: height)
    }
}
