import Charts
import SwiftUI

// MARK: - «Пікове навантаження»: per-minute peak grid current over 24 h (peaks.json, cloud/peaks.py)

/// peaks.json, written by cloud/mirror.py from the verified home Wi-Fi reads:
/// rows [minute_ts, peak_amps, second_of_peak, peak_kva, avg_amps, peak_kw_est] (oldest first; older rows have 5 values),
/// "now" {amps, kva, volts, at, pf}. peak_kw_est = kVA × the cloud's power factor (cloud/peaks.py), or null.
struct PeakData: Equatable {
    struct Row: Equatable { let t: Date; let amps: Double; let at: Date; let kva: Double; let avg: Double; let kw: Double? }
    var rows: [Row]
    var nowAmps: Double?
    var nowKVA: Double?
    var pf: Double?
    var volts: Double?
    var nowAt: Date?

    init?(_ data: Data) {
        guard let d = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let raw = d["rows"] as? [[Any]] else { return nil }
        rows = raw.compactMap { r in
            guard r.count >= 5, let m = num(r[0]), let a = num(r[1]), let s = num(r[2]), let k = num(r[3]), let v = num(r[4])
            else { return nil }
            let t = Date(timeIntervalSince1970: m)
            return Row(t: t, amps: a, at: t.addingTimeInterval(s), kva: k, avg: v, kw: r.count > 5 ? num(r[5]) : nil)
        }
        let n = d["now"] as? [String: Any]
        nowAmps = num(n?["amps"]); nowKVA = num(n?["kva"]); volts = num(n?["volts"]); pf = num(n?["pf"])
        nowAt = num(n?["at"]).map { Date(timeIntervalSince1970: $0) }
        if rows.isEmpty { return nil }
    }
}

struct PeakLoadCard: View {
    @EnvironmentObject var store: Store
    @State private var data: PeakData?
    @State private var mtime: Date?
    @State private var span: Span = .day
    @State private var center: Date?          // middle of the zoomed window; nil = ends now
    @State private var hoverAt: Date?

    enum Span: Double, CaseIterable {
        case day = 86400, six = 21600, hour = 3600
        var label: String { self == .day ? "24 год" : self == .six ? "6 год" : "1 год" }
        var bucket: TimeInterval { self == .day ? 600 : self == .six ? 120 : 60 }   // one bar = max of this many seconds
        var next: Span { self == .day ? .six : self == .six ? .hour : .day }
    }

    struct Bar: Identifiable { let t: Date; let amps: Double; let peakAt: Date; let kva: Double; let kw: Double?; var id: Date { t } }

    var body: some View {
        Group {
            if let d = data { content(d) } else { Color.clear.frame(height: 0) }   // hidden without peaks.json
        }
        .onAppear(perform: load)
        .onChange(of: store.now) { _, _ in load() }
    }

    func load() {
        let url = store.dir.appendingPathComponent("peaks.json")
        let m = (try? FileManager.default.attributesOfItem(atPath: url.path))?[.modificationDate] as? Date
        guard m != mtime || m == nil else { return }
        mtime = m
        data = m == nil ? nil : (try? Data(contentsOf: url)).flatMap(PeakData.init)
    }

    /// Volts for turning the kW limits into amps: the latest read, else the panel's grid voltage, else 220.
    func volts(_ d: PeakData) -> Double {
        if let v = d.volts, v > 100 { return v }
        if let v = store.live.voltage, v > 100 { return v }
        return 220
    }

    func limitsKW() -> [Double] {
        let grid = store.live.ext.gridPreset?.limitKW ?? 6.3
        return grid == 7 ? [7] : [grid, 7].sorted()
    }

    func window(_ d: PeakData) -> ClosedRange<Date> {
        let end = max(d.rows.last.map { $0.t.addingTimeInterval(60) } ?? store.now, store.now)
        let first = end.addingTimeInterval(-Span.day.rawValue)
        guard span != .day, let c = center else { return end.addingTimeInterval(-span.rawValue)...end }
        let half = span.rawValue / 2
        let lo = min(max(c.addingTimeInterval(-half), first), end.addingTimeInterval(-span.rawValue))
        return lo...lo.addingTimeInterval(span.rawValue)
    }

    func bars(_ d: PeakData, _ w: ClosedRange<Date>) -> [Bar] {
        var out: [Date: Bar] = [:]
        for r in d.rows where w.contains(r.t) {
            let k = Date(timeIntervalSince1970: (r.t.timeIntervalSince1970 / span.bucket).rounded(.down) * span.bucket)
            if let b = out[k], b.amps >= r.amps { continue }
            out[k] = Bar(t: k, amps: r.amps, peakAt: r.at, kva: r.kva, kw: r.kw)
        }
        return out.values.sorted { $0.t < $1.t }
    }

    @ViewBuilder
    func content(_ d: PeakData) -> some View {
        let w = window(d)
        let bs = bars(d, w)
        let v = volts(d)
        let limits = limitsKW().map { (kw: $0, amps: $0 * 1000 / v) }
        let top = bs.max { $0.amps < $1.amps }
        let dayTop = d.rows.filter { $0.t > store.now.addingTimeInterval(-86400) }.max { $0.amps < $1.amps }
        let yMax = max((top?.amps ?? 0) * 1.2, (limits.last?.amps ?? 30) * 1.25, 5)
        // the top-peak label points toward the middle; the limit labels sit at the far edge on the other side,
        // so the two never meet wherever the peak is
        let peakRight = top.map { $0.t.timeIntervalSince(w.lowerBound) > w.upperBound.timeIntervalSince(w.lowerBound) / 2 } ?? false
        let hover = hoverAt.flatMap { h in bs.min { abs($0.t.timeIntervalSince(h)) < abs($1.t.timeIntervalSince(h)) } }
        VStack(alignment: .leading, spacing: Space.s) {
            HStack {
                SectionTitle(text: "Пікове навантаження", symbol: "bolt.horizontal.fill")
                Spacer()
                Button {
                    withAnimation(.snappy(duration: 0.25)) { span = span.next; if span == .day { center = nil } }
                } label: {
                    Text(span.label).font(Typo.micro.weight(.semibold)).monospacedDigit()
                        .padding(.horizontal, 7).padding(.vertical, 2)
                        .background(Capsule().fill(Palette.card2))
                }
                .buttonStyle(.plain)
                .help("Масштаб: 24 год → 6 год → 1 год (або клацніть по графіку)")
            }
            if let t = dayTop {
                HStack(spacing: 4) {
                    Text("Пік за добу \(Int(t.amps.rounded())) А · \(String(format: "%.1f", t.kva)) кВА\(kwText(t.kw, " ")) о \(Fmt.time(t.at, tz: store.tz))")
                    Spacer()
                    if let a = d.nowAmps, let at = d.nowAt, store.now.timeIntervalSince(at) < 120 {
                        Text("зараз \(Int(a.rounded())) А").foregroundStyle(.secondary)
                    }
                }
                .font(.caption).monospacedDigit()
            }
            Chart {
                ForEach(limits, id: \.kw) { l in
                    RuleMark(y: .value("ліміт", l.amps))
                        .foregroundStyle(Palette.red.opacity(l.kw == limits.first?.kw ? 0.75 : 0.45))
                        .lineStyle(StrokeStyle(lineWidth: 1, dash: [4, 3]))
                        .annotation(position: l.kw == limits.last?.kw ? .top : .bottom, alignment: peakRight && hover == nil ? .leading : .trailing, spacing: 1) {
                            Text("\(String(format: l.kw.truncatingRemainder(dividingBy: 1) == 0 ? "%.0f" : "%.1f", l.kw)) кВт ≈ \(Int(l.amps.rounded())) А")
                                .font(Typo.micro).foregroundStyle(Palette.red.opacity(0.85))
                        }
                }
                ForEach(bs) { b in
                    BarMark(x: .value("Час", b.t, unit: .second), y: .value("Пік, А", b.amps),
                            width: .fixed(barWidth))
                        .foregroundStyle(b.amps >= (limits.first?.amps ?? .infinity) ? Palette.red : Palette.orange)
                        .opacity(hover == nil || hover?.t == b.t ? 1 : 0.55)
                }
                if let h = hover {
                    RuleMark(x: .value("час", h.t)).foregroundStyle(.secondary.opacity(0.35))
                        .annotation(position: .top, alignment: .center, spacing: 2) {
                            Text("\(Fmt.time(h.peakAt, tz: store.tz)) · \(Int(h.amps.rounded())) А · \(String(format: "%.1f", h.kva)) кВА\(vsLimits(h.kw))")
                                .font(Typo.micro.weight(.semibold)).monospacedDigit()
                                .padding(.horizontal, 5).padding(.vertical, 2)
                                .background(Capsule().fill(Palette.card2))
                        }
                } else if let t = top {
                    PointMark(x: .value("Час", t.t), y: .value("Пік, А", t.amps))
                        .symbolSize(24).foregroundStyle(Palette.orange)
                        .annotation(position: peakRight ? .leading : .trailing,
                                    alignment: .center, spacing: 3) {
                            Text("\(Fmt.time(t.peakAt, tz: store.tz)) · \(Int(t.amps.rounded())) А\(kwText(t.kw, " "))")
                                .font(Typo.micro.weight(.semibold)).monospacedDigit().foregroundStyle(Palette.orange)
                                .padding(.horizontal, 4).padding(.vertical, 1)
                                .background(Capsule().fill(Palette.card2))
                        }
                }
            }
            .chartXScale(domain: w)
            .chartYScale(domain: 0...yMax)
            .chartYAxis {
                AxisMarks(position: .leading, values: .automatic(desiredCount: 3)) { v in
                    AxisGridLine().foregroundStyle(.quaternary)
                    AxisValueLabel { if let n = v.as(Double.self) { Text("\(Int(n)) А").font(Typo.micro) } }
                }
            }
            .chartXAxis {
                AxisMarks(values: ticks(w)) { v in
                    AxisGridLine().foregroundStyle(.quaternary)
                    AxisValueLabel { if let x = v.as(Date.self) { Text(Fmt.time(x, tz: store.tz)).font(Typo.micro) } }
                }
            }
            .chartOverlay { proxy in
                GeometryReader { g in
                    Rectangle().fill(.clear).contentShape(Rectangle())
                        .onContinuousHover { phase in
                            switch phase {
                            case .active(let p):
                                let x = p.x - (proxy.plotFrame.map { g[$0].origin.x } ?? 0)
                                hoverAt = proxy.value(atX: x, as: Date.self)
                            case .ended: hoverAt = nil
                            }
                        }
                        .onTapGesture { p in      // zoom in around the tapped time: 24 h → 6 h → 1 h → 24 h
                            let x = p.x - (proxy.plotFrame.map { g[$0].origin.x } ?? 0)
                            withAnimation(.snappy(duration: 0.25)) {
                                center = proxy.value(atX: x, as: Date.self)
                                span = span.next
                                if span == .day { center = nil }
                            }
                        }
                }
            }
            .frame(height: 110)
            .padding(.top, 4)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(summary(dayTop))
            .accessibilityChartDescriptor(TimeSeriesDescriptor(
                title: "Пікове навантаження, \(span.label)", summary: summary(dayTop), tz: store.tz,
                series: [.init(name: "Пік", unit: "А", range: 0...yMax, points: bs.map { ($0.t, $0.amps) })]))
            Text("Найбільший струм з мережі щохвилини (домашній Wi‑Fi). Пунктир: ліміт мережі в амперах при \(Int(v.rounded())) В.")
                .font(.caption2).foregroundStyle(.tertiary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .card()
    }

    /// Round clock times inside the window, not so close to the edges that a label is cut.
    func ticks(_ w: ClosedRange<Date>) -> [Date] {
        let step: TimeInterval = span == .day ? 6 * 3600 : span == .six ? 3600 : 900
        let len = w.upperBound.timeIntervalSince(w.lowerBound)
        let off = TimeInterval(store.tz.secondsFromGMT(for: w.lowerBound))
        var t = ((w.lowerBound.timeIntervalSince1970 + off) / step).rounded(.up) * step - off
        var out: [Date] = []
        while t < w.upperBound.timeIntervalSince1970 {
            let d = Date(timeIntervalSince1970: t)
            if d.timeIntervalSince(w.lowerBound) > len * 0.04, w.upperBound.timeIntervalSince(d) > len * 0.08 { out.append(d) }
            t += step
        }
        return out
    }

    /// " ≈ 2.7 кВт" when the estimate exists (peaks.json 6th value), else "".
    func kwText(_ kw: Double?, _ lead: String) -> String {
        guard let kw else { return "" }
        return "\(lead)≈ \(String(format: "%.1f", kw)) кВт"
    }

    /// Tooltip: the estimate against the limits in kW, e.g. " ≈ 5.8 кВт · 92% з 6.3 · 83% з 7".
    func vsLimits(_ kw: Double?) -> String {
        guard let kw else { return "" }
        let parts = limitsKW().map { l in "\(Int((kw / l * 100).rounded()))% з \(String(format: l.truncatingRemainder(dividingBy: 1) == 0 ? "%.0f" : "%.1f", l))" }
        return kwText(kw, " · ") + " · " + parts.joined(separator: " · ")
    }

    var barWidth: CGFloat { span == .day ? 2 : span == .six ? 1.5 : 3 }

    func summary(_ t: PeakData.Row?) -> String {
        guard let t else { return "Пікове навантаження: немає даних" }
        return "Пік за добу \(Int(t.amps.rounded())) ампер о \(Fmt.time(t.at, tz: store.tz))"
    }
}
