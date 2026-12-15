import Charts
import SwiftUI

/// The bot's 24 h charge forecast (live.json soc_forecast), drawn like the Mini App's:
/// SOC % over the next day, planned outages shaded, "зараз" marked, and one takeaway line.
struct ForecastCard: View {
    @EnvironmentObject var store: Store
    let f: SocForecast
    @State private var hoverAt: Date?

    var body: some View {
        let start = f.points[0].t, end = f.points[f.points.count - 1].t
        let offs = offWindows(start, end)
        let low = f.points.min { $0.soc < $1.soc }
        VStack(alignment: .leading, spacing: Space.s) {
            HStack {
                SectionTitle(text: "Прогноз заряду · 24 год", symbol: "chart.line.uptrend.xyaxis")
                Spacer()
                if f.assumedOff {
                    Text("якщо світла не буде").font(.caption2).foregroundStyle(.tertiary)
                }
            }
            takeaway(low: low)
            Chart {
                ForEach(Array(offs.enumerated()), id: \.offset) { _, w in
                    RectangleMark(xStart: .value("від", w.lowerBound), xEnd: .value("до", w.upperBound),
                                  yStart: .value("", 0), yEnd: .value("", 100))
                        .foregroundStyle(Palette.red.opacity(0.10))
                }
                ForEach(f.points, id: \.t) { p in
                    AreaMark(x: .value("Час", p.t), yStart: .value("", 0), yEnd: .value("Заряд", p.soc))
                        .interpolationMethod(.monotone)
                        .foregroundStyle(LinearGradient(colors: [tint.opacity(0.28), tint.opacity(0.02)],
                                                        startPoint: .top, endPoint: .bottom))
                    LineMark(x: .value("Час", p.t), y: .value("Заряд", p.soc))
                        .interpolationMethod(.monotone)
                        .foregroundStyle(tint)
                        .lineStyle(StrokeStyle(lineWidth: 2, lineCap: .round))
                }
                if (start...end).contains(store.now) {
                    RuleMark(x: .value("зараз", store.now))
                        .foregroundStyle(.secondary.opacity(0.6))
                        .lineStyle(StrokeStyle(lineWidth: 1, dash: [3, 3]))
                        .annotation(position: .top, alignment: .leading, spacing: 2) {
                            Text("зараз").font(Typo.micro).foregroundStyle(.secondary)
                        }
                }
                if let h = hoverAt, let v = f.soc(at: h) {
                    RuleMark(x: .value("час", h)).foregroundStyle(.secondary.opacity(0.35))
                    PointMark(x: .value("час", h), y: .value("Заряд", v))
                        .symbolSize(36).foregroundStyle(tint)
                        .annotation(position: .top, alignment: .center, spacing: 4) {
                            Text("\(Fmt.time(h, tz: store.tz)) · \(Int(v.rounded()))%")
                                .font(Typo.micro.weight(.semibold)).monospacedDigit()
                                .padding(.horizontal, 5).padding(.vertical, 2)
                                .background(Capsule().fill(Palette.card2))
                        }
                }
                if let l = low, l.soc < 99, hoverAt == nil {
                    PointMark(x: .value("Час", l.t), y: .value("Заряд", l.soc))
                        .symbolSize(28).foregroundStyle(tint)
                        .annotation(position: abs(l.t.timeIntervalSince(store.now)) < 5400 ? .trailing : .bottom, spacing: 3) {
                            Text("\(Int(l.soc.rounded()))%").font(Typo.micro.weight(.semibold)).foregroundStyle(tint)
                        }
                }
            }
            .chartYScale(domain: 0...100)
            .chartXScale(domain: start...end)
            .chartYAxis {
                AxisMarks(position: .leading, values: [0, 50, 100]) { v in
                    AxisGridLine().foregroundStyle(.quaternary)
                    AxisValueLabel { if let n = v.as(Int.self) { Text("\(n)%").font(Typo.micro) } }
                }
            }
            .chartXAxis {
                AxisMarks(values: ticks(start, end)) { v in
                    AxisGridLine().foregroundStyle(.quaternary)
                    AxisValueLabel { if let d = v.as(Date.self) { Text(Fmt.time(d, tz: store.tz)).font(Typo.micro) } }
                }
            }
            .chartOverlay { proxy in
                GeometryReader { g in
                    Rectangle().fill(.clear).contentShape(Rectangle())
                        .onContinuousHover { phase in
                            switch phase {
                            case .active(let p):
                                let x = p.x - (proxy.plotFrame.map { g[$0].origin.x } ?? 0)
                                hoverAt = proxy.value(atX: x, as: Date.self).map { min(max($0, start), end) }
                            case .ended: hoverAt = nil
                            }
                        }
                }
            }
            .frame(height: 104)
            .padding(.top, 6)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Прогноз заряду на 24 години. " + summary(low: low))
            .accessibilityChartDescriptor(TimeSeriesDescriptor(
                title: "Прогноз заряду на 24 години", summary: summary(low: low), tz: store.tz,
                series: [.init(name: "Заряд", unit: "%", range: 0...100, points: f.points.map { ($0.t, $0.soc) })]))
            if !offs.isEmpty {
                HStack(spacing: 4) {
                    RoundedRectangle(cornerRadius: 2).fill(Palette.red.opacity(0.25)).frame(width: 10, height: 8)
                    Text("планові відключення").font(.caption2).foregroundStyle(.tertiary)
                }
            }
        }
        .card()
    }

    /// Every 6 h on the clock (Kyiv), not too close to the edges so no label is cut.
    func ticks(_ a: Date, _ b: Date) -> [Date] {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = store.tz
        var out: [Date] = []
        var d = cal.dateInterval(of: .day, for: a)?.start ?? a
        while d < b {
            if d > a.addingTimeInterval(1800), d < b.addingTimeInterval(-9000) { out.append(d) }
            d = d.addingTimeInterval(6 * 3600)
        }
        return out
    }

    var tint: Color {
        if f.emptyAt != nil { return Palette.red }
        if let m = f.min ?? f.points.map(\.soc).min(), m < 25 { return Palette.orange }
        return Palette.battery
    }

    /// Planned outages from schedule.json, clipped to the forecast window; the bot's own off points if none.
    func offWindows(_ a: Date, _ b: Date) -> [ClosedRange<Date>] {
        let planned = store.outages.compactMap { o -> ClosedRange<Date>? in
            let s = max(o.start, a), e = min(o.end, b)
            return s < e ? s...e : nil
        }
        if !planned.isEmpty { return planned }
        var out: [ClosedRange<Date>] = []
        var runStart: Date?
        for (i, p) in f.points.enumerated() {
            if !p.gridOn, runStart == nil { runStart = p.t }
            if let s = runStart, p.gridOn || i == f.points.count - 1 { out.append(s...p.t); runStart = nil }
        }
        return out
    }

    /// The next 07:00 (Kyiv) inside the window, as the morning checkpoint.
    var morning: Date? {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = store.tz
        guard let d = cal.nextDate(after: store.now, matching: DateComponents(hour: 7, minute: 0), matchingPolicy: .nextTime),
              d <= f.points[f.points.count - 1].t else { return nil }
        return d
    }

    func summary(low: SocForecast.Point?) -> String {
        let tz = store.tz
        if let e = f.emptyAt { return "За прогнозом батарея сяде о \(Fmt.time(e, tz: tz))" }
        var parts: [String] = []
        if let m = morning, let s = f.soc(at: m) { parts.append("До 07:00 буде ~\(Int(s.rounded()))%") }
        if let l = low, l.soc < 99 { parts.append("мінімум \(Int(l.soc.rounded()))% о \(Fmt.time(l.t, tz: tz))") }
        if let full = f.fullAt { parts.append("100% о \(Fmt.time(full, tz: tz))") }
        if parts.isEmpty { return "Протримається всі планові відключення" }
        let s = parts.joined(separator: " · ")
        return s.prefix(1).uppercased() + s.dropFirst()
    }

    func takeaway(low: SocForecast.Point?) -> some View {
        Text(summary(low: low))
            .font(.callout.weight(f.emptyAt != nil ? .semibold : .regular))
            .foregroundStyle(f.emptyAt != nil ? Palette.red : .primary)
            .monospacedDigit()
            .fixedSize(horizontal: false, vertical: true)
    }
}
