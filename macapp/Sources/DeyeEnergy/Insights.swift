import Charts
import SwiftUI

// Views for the optional live.json extras (InsightsModel.swift). Each hides itself when its data is missing.

// MARK: - Time to 100 %

enum ETAFormat {
    static func full(_ e: ChargeETA, tz: TimeZone, now: Date) -> String {
        "До 100% ≈ \(e.duration) · \(Fmt.clock(e.at, tz: tz, now: now))"
    }
    static func fast(_ e: ChargeETA) -> String? {
        guard let f = e.fastSeconds else { return nil }
        return "на макс. швидкості" + (e.fastAmps.map { " (\($0) А)" } ?? "") + " ≈ \(Fmt.duration(f))"
    }
}

/// "До 100% ≈ 1 год 22 хв · 02:05" (+ the faster figure), for cards.
struct ETALine: View {
    @EnvironmentObject var store: Store
    let eta: ChargeETA

    var body: some View {
        VStack(alignment: .leading, spacing: 1) {
            Label {
                Text(ETAFormat.full(eta, tz: store.tz, now: store.now)).monospacedDigit()
            } icon: {
                Image(systemName: "battery.100percent.bolt").symbolRenderingMode(.hierarchical)
            }
            .font(.caption.weight(.semibold))
            .foregroundStyle(Palette.battery)
            if let f = ETAFormat.fast(eta) {
                Text(f).font(.caption2).foregroundStyle(.secondary).monospacedDigit()
                    .padding(.leading, 22)
            }
        }
        .help(eta.estimated ? "Оцінка застосунку за поточною потужністю заряду" : "Оцінка бота за поточною швидкістю заряду")
        .accessibilityElement(children: .combine)
    }
}

// MARK: - Charge card: live header, status, 1-hour chart, reason

/// "Мережа 168 В · заряд 2.9 кВт" on the left, the current step on the right.
struct ChargeLiveHeader: View {
    @EnvironmentObject var store: Store

    var body: some View {
        let l = store.live, c = l.charge, x = c.extra
        VStack(alignment: .leading, spacing: Space.s) {
            HStack(alignment: .firstTextBaseline, spacing: Space.s) {
                if l.grid == "on", let v = x.voltage ?? l.voltage {
                    Image(systemName: "bolt.fill").font(.caption).foregroundStyle(Palette.voltage)
                    Text("\(Int(v.rounded())) В").font(Typo.number(17)).monospacedDigit().lineLimit(1).minimumScaleFactor(0.7)
                        .contentTransition(.numericText(value: v))
                    if let kw = x.chargeKW {
                        Text("·").foregroundStyle(.tertiary)
                        Text("заряд").font(.callout).foregroundStyle(.secondary)
                        Text(String(format: "%.1f кВт", kw)).font(Typo.number(17)).monospacedDigit().lineLimit(1).minimumScaleFactor(0.7)
                            .foregroundStyle(kw > 0.05 ? Palette.battery : .secondary)
                            .contentTransition(.numericText(value: kw))
                    }
                } else {
                    Image(systemName: "bolt.slash.fill").font(.caption).foregroundStyle(Palette.off)
                    Text("Світла немає").font(.callout).foregroundStyle(.secondary)
                }
                Spacer(minLength: Space.s)
                if let g = c.gridMode {
                    GridModeHero(g: g)
                } else if let level = c.level, let n = c.levels {
                    if let amps = c.amps, amps > 0 {
                        Text("\(amps) А").font(Typo.number(17)).monospacedDigit().lineLimit(1).minimumScaleFactor(0.7)
                            .contentTransition(.numericText(value: Double(amps)))
                        Text("рівень \(level) з \(n)").font(.caption).foregroundStyle(.secondary).monospacedDigit()
                    } else {
                        Text("заряд від мережі вимк.").font(.caption).foregroundStyle(.secondary)
                    }
                }
            }
            .lineLimit(1).minimumScaleFactor(0.8)
            .animation(.smooth, value: c.amps)
            .animation(.smooth, value: x.chargeKW)
            .animation(.smooth, value: (x.voltage ?? l.voltage).map { Int($0.rounded()) })
            if c.gridMode?.boost == true { BoostChip().transition(.opacity) }
            if let e = l.eta { ETALine(eta: e).transition(.opacity) }
            if l.gridUnusable {
                Label("Мережа непридатна (\(l.unusableText)): заряд від мережі зараз не йде", systemImage: "exclamationmark.triangle.fill")
                    .font(.caption).foregroundStyle(Palette.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

/// "План": what the bot is charging for, and by when.
struct ChargePlanRow: View {
    @EnvironmentObject var store: Store

    var body: some View {
        if let p = store.live.charge.extra.plan, !(p.needKWh.map { $0 < 0.05 } ?? false) {   // nothing left to charge: no plan line
            HStack(alignment: .firstTextBaseline, spacing: Space.s) {
                Image(systemName: "calendar.badge.clock")
                    .font(.caption).foregroundStyle(p.urgent ? Palette.orange : Palette.blue)
                    .symbolRenderingMode(.hierarchical)
                VStack(alignment: .leading, spacing: 2) {
                    (Text("План: ").foregroundStyle(.secondary) + Text(p.text))
                        .font(.caption)
                        .lineLimit(2).fixedSize(horizontal: false, vertical: true)
                    if p.urgent || detail(p) != nil {
                        HStack(spacing: 6) {
                            if p.urgent {   // in the detail line, so the text keeps the full width
                                Text("поспішаю")
                                    .font(.caption2.weight(.semibold))
                                    .foregroundStyle(Palette.orange)
                                    .padding(.horizontal, 7).padding(.vertical, 2)
                                    .background(Capsule().fill(Palette.orange.opacity(0.15)))
                                    .fixedSize()
                            }
                            if let detail = detail(p) {
                                Text(detail).font(.caption2).foregroundStyle(.tertiary).monospacedDigit().lineLimit(1)
                            }
                        }
                    }
                }
                Spacer(minLength: 0)
            }
            .accessibilityElement(children: .combine)
        }
    }

    func detail(_ p: ChargePlan) -> String? {
        var parts: [String] = []
        if let k = p.needKWh, k > 0.05 { parts.append(String(format: "ще %.1f кВт·год", k)) }
        if let a = p.needAmps, a > 0 { parts.append("≈ \(Int(a.rounded())) А") }
        if let u = p.until { parts.append("до \(Fmt.clock(u, tz: store.tz, now: store.now))") }
        if p.source == "learned" { parts.append("за звичкою мережі") }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }
}

/// "Чекаю: …" from the bot (or the hold-window estimate), with the next step as a chip.
struct ChargeStatusRow: View {
    @EnvironmentObject var store: Store

    var body: some View {
        let l = store.live, c = l.charge, x = c.extra
        // the bot may already start its text with "Чекаю:"
        // "Чекаю:" only when it is a wait; the bot's own "Чекаю: …" is not doubled
        let raw = x.statusText ?? fallback(l, c).map { "Чекаю: " + $0 }
        let isWait = raw?.lowercased().hasPrefix("чекаю") ?? false
        let waiting = raw.map { t in
            isWait ? String(t.drop(while: { $0 != ":" }).dropFirst()).trimmingCharacters(in: .whitespaces) : t
        }.flatMap { $0.isEmpty ? nil : $0 }
        // grid-limit mode: "Сталий ліміт мережі X кВт · до 95 А" repeats the header; show only real waits
        if c.gridMode != nil && !isWait {
            EmptyView()
        } else if waiting != nil || x.nextAmps != nil {
            HStack(alignment: .center, spacing: Space.s) {
                if let w = waiting {
                    Label {
                        isWait ? Text("Чекаю: ").foregroundStyle(.secondary) + Text(w) : Text(w)
                    } icon: {
                        Image(systemName: isWait ? "hourglass" : "checkmark.circle").foregroundStyle(.secondary)
                    }
                    .font(.caption)
                    .fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: Space.s)
                if let a = x.nextAmps, c.gridMode == nil {   // grid-limit mode: the current is fixed, no amp steps
                    HStack(spacing: 4) {
                        Image(systemName: "arrow.up.right").font(.system(size: 9, weight: .bold))
                        Text("\(Int(a)) А" + (x.nextVoltage.map { " від \(Int($0)) В" } ?? ""))
                    }
                    .font(.caption.weight(.semibold)).monospacedDigit()
                    .foregroundStyle(Palette.battery)
                    .padding(.horizontal, 9).padding(.vertical, 4)
                    .background(Capsule().fill(Palette.battery.opacity(0.14)))
                    .fixedSize()
                    .accessibilityLabel("Наступний крок: \(Int(a)) ампер")
                }
            }
        }
    }

    /// Older bot: estimate from the hold window.
    func fallback(_ l: Live, _ c: ChargeStatus) -> String? {
        guard l.grid == "on", c.mode == "on" || c.mode == "test", !c.paused,
              let level = c.level, let n = c.levels, level < n else { return nil }
        if let start = [c.changedAt, l.since].compactMap({ $0 }).max() {
            let next = start.addingTimeInterval(c.holdMinutes * 60)
            if next > store.now { return "наступний крок не раніше \(Fmt.time(next, tz: store.tz))" }
        }
        return "\(Int(c.holdMinutes)) хв стабільної напруги для кроку вгору"
    }
}

/// Last step explanation from the bot, with its time.
struct ChargeReasonLine: View {
    @EnvironmentObject var store: Store

    var body: some View {
        let x = store.live.charge.extra
        if let r = x.reasonText {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Image(systemName: "text.bubble.fill").font(.caption2).foregroundStyle(.tertiary)
                (x.reasonAt.map { Text(Fmt.clock($0, tz: store.tz, now: store.now) + " · ").foregroundStyle(.secondary).monospacedDigit() } ?? Text(""))
                    + Text(r)
            }
            .font(.caption)
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

/// Last hour: grid voltage (left scale) and charge current as a step line (right scale), with hover.
struct ChargeHourChart: View {
    @EnvironmentObject var store: Store
    @State private var hover: Date?

    /// Dashed voltage lines: the rule's thresholds, or the old bands when there is no rule.
    var chartLines: [Double] {
        if let r = store.live.charge.rules { return [r.hard, r.floor, r.up].filter { $0 > 0 } }
        return store.live.charge.bandList.map { Double($0.volts) }
    }

    var body: some View {
        let pts = store.live.charge.extra.series
        if pts.count >= 2 {
            let vs = pts.compactMap(\.volts).filter { $0 > 50 }
            let lo = max(0, ((vs.min() ?? 150) - 10).rounded(.down))
            let hi = max(lo + 20, ((vs.max() ?? 230) + 10).rounded(.up))
            let maxA = max(Double(store.live.charge.maxAmps), pts.compactMap(\.amps).max() ?? 0, 10)
            let y = { (a: Double) in lo + a / maxA * (hi - lo) }
            let hasAmps = pts.contains { $0.amps != nil }
            // grid-limit modes: the limit in kW as a step line; it takes the right-hand axis (the current is fixed there)
            let limits = pts.compactMap(\.limitKW)
            let hasLimit = !limits.isEmpty
            let maxKW = max(((limits.max() ?? 0) * 1.25).rounded(.up), 1)   // whole kW: calm axis ticks
            let yk = { (k: Double) in lo + k / maxKW * (hi - lo) }
            let lastLimit = pts.last { $0.limitKW != nil }
            VStack(alignment: .leading, spacing: 4) {
                Chart {
                    ForEach(pts) { p in
                        if let v = p.volts, v > 50 {
                            LineMark(x: .value("t", p.t), y: .value("В", v), series: .value("s", "v"))
                                .foregroundStyle(Palette.voltage)
                                .lineStyle(StrokeStyle(lineWidth: 1.8, lineCap: .round, lineJoin: .round))
                                .interpolationMethod(.monotone)
                        }
                    }
                    ForEach(pts) { p in
                        if let a = p.amps {
                            LineMark(x: .value("t", p.t), y: .value("В", y(a)), series: .value("s", "a"))
                                .foregroundStyle(Palette.battery)
                                .lineStyle(StrokeStyle(lineWidth: 1.8, lineCap: .round, lineJoin: .round))
                                .interpolationMethod(.stepEnd)
                        }
                    }
                    if hasLimit {
                        ForEach(pts) { p in
                            if let k = p.limitKW {
                                LineMark(x: .value("t", p.t), y: .value("В", yk(k)), series: .value("s", "k"))
                                    .foregroundStyle(Palette.limit)
                                    .lineStyle(StrokeStyle(lineWidth: 1.6, lineCap: .round, lineJoin: .round, dash: [4, 2]))
                                    .interpolationMethod(.stepEnd)
                            }
                        }
                        if let p = lastLimit, let k = p.limitKW {
                            PointMark(x: .value("t", p.t), y: .value("В", yk(k)))
                                .foregroundStyle(Palette.limit).symbolSize(16)
                                .annotation(position: .bottom, alignment: .trailing, spacing: 3) {
                                    Text(String(format: "%.1f кВт", k)).font(.system(size: 9, weight: .semibold)).monospacedDigit()
                                        .foregroundStyle(Palette.limit)
                                        .padding(.horizontal, 4).padding(.vertical, 1)
                                        .background(Capsule().fill(Palette.card2.opacity(0.9)))
                                }
                        }
                    }
                    if hasLimit, let top = store.live.charge.gridMode?.topKW, top < maxKW, top < (limits.max() ?? 0) + 3 {
                        RuleMark(y: .value("В", yk(top)))
                            .foregroundStyle(Palette.limit.opacity(0.35))
                            .lineStyle(StrokeStyle(lineWidth: 1, dash: [1, 3]))
                            .annotation(position: .top, alignment: .leading, spacing: 1) {
                                Text(String(format: "стеля %.1f", top)).font(.system(size: 8)).foregroundStyle(Palette.limit.opacity(0.7))
                            }
                    }
                    ForEach(trips(in: pts)) { t in
                        PointMark(x: .value("t", t.at), y: .value("В", lo + (hi - lo) * 0.06))
                            .symbol { Image(systemName: "bolt.slash.fill").font(.system(size: 8)).foregroundStyle(Palette.orange) }
                    }
                    ForEach(chartLines.filter { $0 > lo && $0 < hi }, id: \.self) { v in
                        RuleMark(y: .value("В", v))
                            .foregroundStyle(Palette.track)
                            .lineStyle(StrokeStyle(lineWidth: 0.8, dash: [2, 4]))
                    }
                    if let h = hover, let p = pts.min(by: { abs($0.t.timeIntervalSince(h)) < abs($1.t.timeIntervalSince(h)) }) {
                        RuleMark(x: .value("t", p.t))
                            .foregroundStyle(Color.secondary.opacity(0.45))
                            .annotation(position: .top, spacing: 0, overflowResolution: .init(x: .fit(to: .chart), y: .fit(to: .chart))) {
                                tooltip(p)
                            }
                        if let v = p.volts, v > 50 {
                            PointMark(x: .value("t", p.t), y: .value("В", v)).foregroundStyle(Palette.voltage).symbolSize(30)
                        }
                        if let a = p.amps {
                            PointMark(x: .value("t", p.t), y: .value("В", y(a))).foregroundStyle(Palette.battery).symbolSize(30)
                        }
                        if let k = p.limitKW {
                            PointMark(x: .value("t", p.t), y: .value("В", yk(k))).foregroundStyle(Palette.limit).symbolSize(30)
                        }
                    }
                }
                .chartOverlay { proxy in
                    GeometryReader { geo in
                        Rectangle().fill(.clear).contentShape(Rectangle())
                            .onContinuousHover { phase in
                                switch phase {
                                case .active(let at):
                                    guard let frame = proxy.plotFrame else { return }
                                    hover = proxy.value(atX: at.x - geo[frame].origin.x, as: Date.self)
                                case .ended:
                                    hover = nil
                                }
                            }
                    }
                }
                .chartXScale(domain: pts[0].t...max(pts[pts.count - 1].t, pts[0].t.addingTimeInterval(60)),
                             range: .plotDimension(startPadding: 2, endPadding: 4))
                .chartYScale(domain: lo...hi)
                .chartLegend(.hidden)
                .chartYAxis {
                    AxisMarks(position: .leading, values: [lo, (lo + hi) / 2, hi]) { v in
                        AxisGridLine(stroke: StrokeStyle(lineWidth: 0.5)).foregroundStyle(.quaternary)
                        AxisValueLabel { if let d = v.as(Double.self) { Text("\(Int(d))") } }
                    }
                    AxisMarks(position: .trailing, values: hasAmps || hasLimit ? [lo, (lo + hi) / 2, hi] : []) { v in
                        AxisValueLabel {
                            if let d = v.as(Double.self) {
                                if hasLimit {
                                    Text(String(format: "%.1f", (d - lo) / (hi - lo) * maxKW)).foregroundStyle(Palette.limit.opacity(0.9))
                                } else {
                                    Text("\(Int(((d - lo) / (hi - lo) * maxA).rounded())) А").foregroundStyle(Palette.battery.opacity(0.85))
                                }
                            }
                        }
                    }
                }
                .chartXAxis {
                    AxisMarks(values: .automatic(desiredCount: 4)) { v in
                        AxisValueLabel(collisionResolution: .greedy) {
                            if let d = v.as(Date.self) { Text(Fmt.time(d, tz: store.tz)) }
                        }
                    }
                }
                .environment(\.timeZone, store.tz)
                .font(.system(size: 9).monospacedDigit())
                .frame(height: 92)
                .accessibilityLabel(hasLimit ? "Напруга, струм заряду і ліміт мережі за останню годину" : "Напруга і струм заряду за останню годину")
                HStack(spacing: Space.m) {
                    legend(Palette.voltage, "Напруга, В")
                    if hasAmps { legend(Palette.battery, hasLimit ? "Струм, А" : "Струм заряду, А") }
                    if hasLimit { legend(Palette.limit, "Ліміт, кВт") }
                    Spacer()
                    Text("1 год").foregroundStyle(.tertiary)
                }
                .font(Typo.micro).foregroundStyle(.secondary)
            }
            .padding(Space.m)
            .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(Palette.card2))
        }
    }

    /// Grid drop-offs inside the chart's hour.
    func trips(in pts: [ChargeExtras.Point]) -> [GridMode.Trip] {
        guard let g = store.live.charge.gridMode, let a = pts.first?.t, let b = pts.last?.t else { return [] }
        return g.trips.filter { $0.at >= a && $0.at <= b }
    }

    func tooltip(_ p: ChargeExtras.Point) -> some View {
        HStack(spacing: Space.s) {
            Text(Fmt.time(p.t, tz: store.tz)).foregroundStyle(.secondary)
            if let v = p.volts, v > 50 { Text("\(Int(v.rounded())) В").foregroundStyle(Palette.voltage) } else { Text("без світла").foregroundStyle(Palette.red) }
            if let a = p.amps { Text("\(Int(a.rounded())) А").foregroundStyle(Palette.green) }
            if let w = p.batteryW { Text(String(format: "%@%.1f кВт", w < 0 ? "+" : "−", abs(w) / 1000)).foregroundStyle(.secondary) }
            if let k = p.limitKW { Text(String(format: "ліміт %.1f кВт", k)).foregroundStyle(Palette.limit) }
        }
        .font(.system(size: 10, weight: .semibold)).monospacedDigit()
        .padding(.horizontal, Space.s).padding(.vertical, 4)
        .background(Capsule().fill(Palette.card).shadow(color: .black.opacity(0.15), radius: 4, y: 1))
        .overlay(Capsule().strokeBorder(Color.primary.opacity(0.08), lineWidth: 0.5))
    }

    func legend(_ c: Color, _ s: String) -> some View {
        HStack(spacing: 5) { Capsule().fill(c).frame(width: 12, height: 2.5); Text(s) }
    }
}

// MARK: - Suggested charge steps

/// The bot's proposal for new steps. Nothing changes until the user confirms in a dialog.
struct BandSuggestionCard: View {
    @EnvironmentObject var store: Store
    let s: BandSuggestion
    @State private var editing = ProcessInfo.processInfo.environment["DEYE_SNAPSHOT_EDITBANDS"] == "1"   // renders only

    var body: some View {
        let c = store.live.charge
        let old = BandSuggestion.parse(s.current ?? c.bands)
        let new = BandSuggestion.parse(s.bands)
        let oldHold = s.currentHold ?? c.holdMinutes
        VStack(alignment: .leading, spacing: Space.m) {
            HStack {
                SectionTitle(text: s.isWartime ? "Режим воєнного часу" : "Пропозиція: кроки зарядки",
                             symbol: s.isWartime ? "shield.lefthalf.filled" : "wand.and.stars")
                Spacer()
                if let at = s.createdAt {
                    Text(Fmt.clock(at, tz: store.tz, now: store.now)).font(.caption2).foregroundStyle(.tertiary).monospacedDigit()
                }
            }
            if let why = s.why {
                Text(why).font(.callout).fixedSize(horizontal: false, vertical: true)
            }
            if c.gridMode != nil || c.rules != nil {
                // the bands only drive charging in the voltage-steps mode
                Label(c.gridMode != nil ? "Діє в режимі «За напругою» — зараз працює ліміт мережі"
                                        : "Діє в режимі кроків — зараз працюють пороги напруги",
                      systemImage: "info.circle")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if editing {
                BandEditor(s: s, close: { editing = false })
            } else {
                BeforeAfter(old: old, new: new)
                if let h = s.holdMinutes {
                    Label(Int(h) == Int(oldHold) ? "Крок вгору кожні \(Int(h)) хв (як зараз)"
                                                 : "Крок вгору кожні \(Int(h)) хв замість \(Int(oldHold))",
                          systemImage: "timer")
                        .font(.caption).foregroundStyle(.secondary)
                }
                if let g = s.gapSeconds {
                    Label("Пауза між змінами \(Int(g)) с", systemImage: "pause.circle")
                        .font(.caption).foregroundStyle(.secondary)
                }
                if store.bandsPending || store.bandsDismissed {
                    HStack(spacing: Space.s) {
                        ProgressView().controlSize(.small)
                        let name = store.bandsDismissed ? Req.dismiss : Req.bands
                        Text(store.requestLate(name) ? "Запит ще не дійшов до бота…"
                             : store.bandsDismissed ? "Бот ховає пропозицію…" : "Бот застосовує кроки…")
                            .font(.callout).foregroundStyle(store.requestLate(name) ? Palette.orange : .secondary)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                } else {
                    HStack(spacing: Space.s) {
                        Button("Відхилити") { store.dismissSuggestedBands() }
                            .buttonStyle(TintedButtonStyle(color: .gray))
                        Button("Змінити…") { withAnimation(.easeInOut(duration: 0.2)) { editing = true } }
                            .buttonStyle(TintedButtonStyle(color: Palette.blue))
                        Button { store.applySuggestedBands() } label: {
                            Text("Застосувати…").fontWeight(.semibold)
                        }
                        .buttonStyle(TintedButtonStyle(color: Palette.green))
                    }
                    .lineLimit(1).minimumScaleFactor(0.85)
                    .disabled(store.busy != nil)
                }
            }
        }
        .card(tint: s.isWartime ? Palette.orange : nil)
        .copyable(s.bands, title: "Скопіювати кроки")
        .animation(.easeInOut(duration: 0.2), value: store.bandsPending)
        .animation(.easeInOut(duration: 0.2), value: editing)
    }
}

/// Current → suggested, one row per step: "від 154 В   20 А → 25 А".
private struct BeforeAfter: View {
    let old: [(volts: Int, amps: Int)]
    let new: [(volts: Int, amps: Int)]

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text("Напруга").frame(maxWidth: .infinity, alignment: .leading)
                Text("Зараз").frame(width: 70, alignment: .trailing)
                Text("Буде").frame(width: 70, alignment: .trailing)
            }
            .font(Typo.micro).foregroundStyle(.tertiary).padding(.horizontal, Space.s).padding(.bottom, 4)
            ForEach(Array(new.enumerated()), id: \.offset) { i, b in
                let was = i < old.count ? old[i] : nil
                let changed = was.map { $0.volts != b.volts || $0.amps != b.amps } ?? true
                HStack {
                    HStack(spacing: 4) {
                        Text("від \(b.volts) В")
                        if let w = was, w.volts != b.volts {
                            Text("\(w.volts)").strikethrough().foregroundStyle(.tertiary)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    Text(was.map { "\($0.amps) А" } ?? "—").foregroundStyle(.secondary).frame(width: 70, alignment: .trailing)
                    Text("\(b.amps) А").fontWeight(.semibold).foregroundStyle(changed ? Palette.battery : .primary)
                        .frame(width: 70, alignment: .trailing)
                }
                .font(.callout).monospacedDigit()
                .padding(.horizontal, Space.s).padding(.vertical, 5)
                .background(RoundedRectangle(cornerRadius: 6, style: .continuous).fill(changed ? Palette.battery.opacity(0.10) : .clear))
                .accessibilityElement(children: .combine)
            }
            if old.count > new.count {
                Text("Кроків стане \(new.count) замість \(old.count)").font(.caption).foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .leading).padding(.top, 4)
            }
        }
        .padding(Space.s)
        .background(RoundedRectangle(cornerRadius: Radius.chip, style: .continuous).fill(Palette.card2))
    }
}

/// «Змінити…»: the suggestion as editable rows (voltage → amps), add / remove, checked before sending.
private struct BandEditor: View {
    @EnvironmentObject var store: Store
    let s: BandSuggestion
    let close: () -> Void
    struct Row: Identifiable, Equatable { let id = UUID(); var volts: Int; var amps: Int }
    @State private var rows: [Row] = []
    @State private var hold: Int = 5

    var maxAmps: Int { max(5, store.live.charge.maxAmps) }

    var problems: [String] {
        var p: [String] = []
        // the bot's own rules, so it never refuses: 100–260 В rising, 5…max А not decreasing, 1–120 хв
        if rows.isEmpty { p.append("Потрібен хоча б один крок") }
        if let r = rows.first(where: { !(100...260).contains($0.volts) }) { p.append("\(r.volts) В поза межами 100–260 В") }
        for i in rows.indices.dropFirst() where rows[i].volts <= rows[i - 1].volts {
            p.append("Напруга має зростати: \(rows[i - 1].volts) В → \(rows[i].volts) В"); break
        }
        if let r = rows.first(where: { $0.amps < 5 || $0.amps > maxAmps }) { p.append("\(r.amps) А поза межами 5–\(maxAmps) А") }
        for i in rows.indices.dropFirst() where rows[i].amps < rows[i - 1].amps {
            p.append("Струм не може зменшуватись: \(rows[i - 1].amps) А → \(rows[i].amps) А"); break
        }
        if !(1...120).contains(hold) { p.append("Крок вгору: 1–120 хв") }
        return p
    }

    var bands: String { rows.map { "\($0.volts):\($0.amps)" }.joined(separator: ",") }

    var body: some View {
        VStack(alignment: .leading, spacing: Space.s) {
            ForEach($rows) { $r in
                HStack(spacing: Space.s) {
                    Text("від").foregroundStyle(.secondary)
                    let i = rows.firstIndex(of: r) ?? 0
                    let badV = !(100...260).contains(r.volts) || (i > 0 && r.volts <= rows[i - 1].volts)
                    let badA = r.amps < 5 || r.amps > maxAmps || (i > 0 && r.amps < rows[i - 1].amps)
                    Stepper(value: $r.volts, in: 100...260, step: 1) {
                        Text("\(r.volts) В").monospacedDigit().frame(width: 52, alignment: .trailing)
                            .foregroundStyle(badV ? Palette.red : .primary)
                    }
                    Image(systemName: "arrow.right").font(.caption).foregroundStyle(.tertiary)
                    Stepper(value: $r.amps, in: 5...maxAmps, step: 5) {
                        Text("\(r.amps) А").monospacedDigit().frame(width: 44, alignment: .trailing)
                            .foregroundStyle(badA ? Palette.red : .primary)
                    }
                    Spacer(minLength: 0)
                    Button { rows.removeAll { $0.id == r.id } } label: { Image(systemName: "minus.circle.fill") }
                        .buttonStyle(.plain).foregroundStyle(.secondary).disabled(rows.count <= 1)
                        .help("Прибрати крок").accessibilityLabel("Прибрати крок \(r.volts) В")
                }
                .font(.callout)
            }
            HStack {
                Button {
                    let last = rows.last
                    rows.append(Row(volts: min(260, (last?.volts ?? 150) + 5), amps: min(maxAmps, max(5, (last?.amps ?? 0) + 15))))
                } label: { Label("Додати крок", systemImage: "plus.circle.fill") }
                    .buttonStyle(.plain).foregroundStyle(Palette.blue).disabled(rows.count >= 12)
                Spacer()
                Stepper(value: $hold, in: 1...120) {
                    Text("крок вгору кожні \(hold) хв").font(.caption).foregroundStyle(.secondary).monospacedDigit()
                }
            }
            .font(.callout)
            ForEach(problems, id: \.self) { p in
                Label(p, systemImage: "exclamationmark.triangle.fill").font(.caption).foregroundStyle(Palette.red)
            }
            HStack(spacing: Space.s) {
                Button("Скасувати") { close() }.buttonStyle(TintedButtonStyle(color: .gray))
                Button {
                    if store.applyEditedBands(bands, hold: Double(hold), suggestion: s) { close() }
                } label: { Label("Застосувати…", systemImage: "checkmark.circle.fill") }
                    .buttonStyle(TintedButtonStyle(color: Palette.green))
                    .disabled(!problems.isEmpty || store.busy != nil || store.bandsPending)
            }
        }
        .onAppear {
            rows = BandSuggestion.parse(s.bands).map { Row(volts: $0.volts, amps: min(max($0.amps, 5), maxAmps)) }
            hold = min(120, max(1, Int((s.holdMinutes ?? store.live.charge.holdMinutes).rounded())))
        }
    }
}

// MARK: - Main page extras

/// Compact "how ready are we for the next outage" row, plus the appliance hint.
struct ReadinessCard: View {
    @EnvironmentObject var store: Store

    var body: some View {
        let i = store.live.insights
        if i.readiness != nil || i.hint != nil {
            VStack(alignment: .leading, spacing: Space.s) {
                if let r = i.readiness {
                    let c = r.houseOff ? Palette.teal : r.level == "good" ? Palette.green : r.level == "low" ? Palette.red : Palette.yellow
                    HStack(alignment: .center, spacing: Space.m) {
                        Image(systemName: r.houseOff ? "moon.zzz.fill" : r.level == "good" ? "checkmark.shield.fill" : r.level == "low" ? "exclamationmark.shield.fill" : "shield.lefthalf.filled")
                            .font(.system(size: 15, weight: .semibold))
                            .foregroundStyle(c)
                            .frame(width: 30, height: 30)
                            .background(Circle().fill(c.opacity(0.16)))
                        VStack(alignment: .leading, spacing: 1) {
                            Text(r.text).font(.callout.weight(.medium)).fixedSize(horizontal: false, vertical: true)
                            if let detail = detail(r) {
                                Text(detail).font(.caption).foregroundStyle(.secondary).monospacedDigit()
                            }
                        }
                        Spacer(minLength: 0)
                        if let h = r.hours, !r.text.contains("год"), !r.text.contains("хв") {   // no repeat of the text
                            Text(h >= 48 ? "\(Int((h / 24).rounded())) доби" : h >= 10 ? "\(Int(h)) год" : String(format: "%.1f год", h))
                                .font(Typo.number(17)).monospacedDigit().lineLimit(1).minimumScaleFactor(0.7).foregroundStyle(c)
                        }
                    }
                    .accessibilityElement(children: .combine)
                }
                if let e = store.live.eta { ETALine(eta: e) }
                if let h = i.hint, store.applianceHintsOn { HintChip(hint: h) }
            }
            .card(padding: Space.m)
        }
    }

    func detail(_ r: Readiness) -> String? {
        var p: [String] = []
        if r.houseOff, let w = r.idleW { p.append("інвертор ~\(Int(w)) Вт") }
        if let k = r.usableKWh { p.append(String(format: "Батарея %.1f кВт·год", k)) }
        if let n = r.stations, n > 0 {
            p.append(r.stationsKWh.map { String(format: "станції %.1f", $0) } ?? "станцій: \(n)")
        }
        return p.isEmpty ? nil : p.joined(separator: " · ")
    }
}

/// Grid on, battery not charging: the bot's reason in one calm card (weak grid, over the grid limit, BMS, relay).
/// Waits 5 minutes after the grid returns, like the bot's own warning, so a normal ramp-up never flashes it.
struct ChargingCheckCard: View {
    @EnvironmentObject var store: Store
    let check: ChargingCheck

    var style: (title: String, symbol: String, color: Color) {
        switch check.reason {
        case "weak_grid": return ("Мережа не тягне будинок", "bolt.trianglebadge.exclamationmark.fill", Palette.orange)
        case "over_limit": return ("Будинок бере більше за ліміт", "gauge.with.dots.needle.100percent", Palette.red)
        case "bms_limit": return (check.isCalm ? "Батарея відпочиває біля повного" : "BMS не дозволяє заряд",
                                  "battery.100percent", check.isCalm ? Color.secondary : Palette.orange)
        case "relay": return ("Інвертор не під'єднався до мережі", "powerplug", Palette.orange)
        case "frequency": return ("Неправильна частота мережі", "waveform.path.ecg", Palette.orange)
        default: return ("Батарея не заряджається", "battery.0percent", Palette.orange)
        }
    }

    var body: some View {
        let s = style
        HStack(alignment: .top, spacing: Space.m) {
            Image(systemName: s.symbol)
                .symbolRenderingMode(.hierarchical)
                .font(.system(size: 15, weight: .semibold))
                .foregroundStyle(s.color)
                .frame(width: 30, height: 30)
                .background(Circle().fill(s.color.opacity(0.16)))
            VStack(alignment: .leading, spacing: 2) {
                Text(s.title).font(.callout.weight(.semibold))
                Text(check.text).font(.caption).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 0)
        }
        .card(padding: Space.m, tint: check.isCalm ? nil : s.color)
        .accessibilityElement(children: .combine)
        .copyable(check.text, title: "Скопіювати пояснення")
    }

    /// Shown only after the grid has been on for 5 minutes (the ramp needs a moment) and only with fresh data.
    static func visible(_ store: Store) -> ChargingCheck? {
        let l = store.live
        guard l.grid == "on", let c = l.charge.extra.check else { return nil }
        if let s = l.since, store.now.timeIntervalSince(s) < 300 { return nil }
        if let age = store.dataAge, age > 900 { return nil }
        return c
    }
}

struct HintChip: View {
    let hint: ApplianceHint

    var body: some View {
        let (c, sym): (Color, String) = hint.kind == "go" ? (Palette.green, "washer.fill")
            : hint.kind == "wait" ? (Palette.orange, "hourglass") : (.secondary, "lightbulb.fill")
        HStack(alignment: .firstTextBaseline, spacing: 6) {
            Image(systemName: sym).font(.caption2)
            Text(hint.text).fixedSize(horizontal: false, vertical: true)
        }
        .font(.caption.weight(.medium))
        .foregroundStyle(c)
        .padding(.horizontal, 10).padding(.vertical, 6)
        .background(RoundedRectangle(cornerRadius: Radius.chip + 3, style: .continuous).fill(c.opacity(0.13)))
        .accessibilityElement(children: .combine)
    }
}

/// "Графік збігся на 92% · світло дають у середньому на 7 хв пізніше"
struct AccuracyLine: View {
    @EnvironmentObject var store: Store

    var body: some View {
        if let a = store.live.insights.accuracy {
            Label {
                Text(a.text ?? defaultText(a)).fixedSize(horizontal: false, vertical: true)
            } icon: {
                Image(systemName: "scope")
            }
            .font(.caption).foregroundStyle(.secondary)
        }
    }

    func defaultText(_ a: ScheduleAccuracy) -> String {
        var p: [String] = []
        if let m = a.matchPct { p.append("Графік збігається на \(Int(m.rounded()))%") }
        if let d = a.startDelayMin, abs(d) >= 1 { p.append("відключають на \(Int(abs(d))) хв \(d > 0 ? "пізніше" : "раніше")") }
        if let e = a.extraH, e > 0.05 { p.append(String(format: "+%.1f год понад графік", e)) }
        return p.joined(separator: " · ")
    }
}

/// Battery health section of the stats tab.
struct BatteryHealthSection: View {
    @EnvironmentObject var store: Store

    var body: some View {
        if let r = store.live.batteryWeek {
            BatteryWeekView(r: r)
        } else if let h = store.live.insights.health {
            let c = h.status == "low" ? Palette.red : h.status == "watch" ? Palette.orange
                : h.status == "unknown" || !h.ready ? Color.secondary : Palette.green
            VStack(alignment: .leading, spacing: Space.s) {
                SectionTitle(text: "Здоров'я батареї", symbol: "heart.text.square")
                HStack(alignment: .center, spacing: Space.m) {
                    Image(systemName: h.status == "low" ? "battery.25percent" : h.status == "watch" ? "battery.75percent" : "battery.100percent")
                        .font(.system(size: 18, weight: .medium))
                        .foregroundStyle(c)
                        .frame(width: 30)
                    VStack(alignment: .leading, spacing: 1) {
                        if let t = h.text { Text(t).font(.callout).fixedSize(horizontal: false, vertical: true) }
                        if !h.ready {
                            Text("Ще збираю дані" + (h.runs.map { ": \($0) " + ($0 % 10 == 1 && $0 % 100 != 11 ? "розряд" : (2...4).contains($0 % 10) && !(12...14).contains($0 % 100) ? "розряди" : "розрядів") } ?? ""))
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                    Spacer(minLength: 0)
                }
                if h.ready {
                    HStack(spacing: Space.s) {
                        if let k = h.capacityKWh {
                            tile(String(format: "%.1f", k), "кВт·год" + (h.pctOfRated.map { " · \(Int($0.rounded()))%" } ?? ""), c)
                        }
                        if let e = h.efficiencyPct { tile("\(Int(e.rounded()))%", "ККД", .primary) }
                        if let t = h.trendPct {
                            tile(String(format: "%@%.1f%%", t > 0 ? "+" : t < 0 ? "−" : "", abs(t)), "за місяць",
                                 t < -2 ? Palette.orange : .primary)
                        }
                    }
                    if let y = h.fadePctYear {
                        Text(String(format: "Старіння: ≈%.1f%% ємності на рік", abs(y)))
                            .font(.caption).foregroundStyle(abs(y) > 5 ? Palette.orange : .secondary)
                    }
                }
                if let c = h.checked {
                    Text("Перевірено \(Fmt.clock(c, tz: store.tz, now: store.now))").font(.caption2).foregroundStyle(.tertiary)
                }
            }
        }
    }

    func tile(_ value: String, _ label: String, _ c: Color) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(value).font(Typo.number(17)).monospacedDigit().lineLimit(1).minimumScaleFactor(0.7).foregroundStyle(c)
            Text(label).font(.caption2).foregroundStyle(.secondary).lineLimit(1).minimumScaleFactor(0.8)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(Space.m)
        .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(Palette.card2))
        .accessibilityElement(children: .combine)
    }
}

/// Morning brief: shown before noon on the day it was written, until closed for that day.
struct MorningBriefCard: View {
    @EnvironmentObject var store: Store
    @AppStorage("briefClosedDay") private var closedDay = ""

    var body: some View {
        if let b = store.live.insights.brief, visible(b) {
            VStack(alignment: .leading, spacing: Space.s) {
                HStack(alignment: .firstTextBaseline) {
                    Label(b.title, systemImage: "sun.horizon.fill")
                        .font(.headline)
                        .symbolRenderingMode(.multicolor)
                    Spacer()
                    Button { withAnimation(.snappy) { closedDay = dayKey(store.now) } } label: {
                        Image(systemName: "xmark")
                    }
                    .buttonStyle(IconButtonStyle())
                    .help("Сховати до завтра")
                    .accessibilityLabel("Сховати ранковий підсумок")
                }
                VStack(alignment: .leading, spacing: 5) {
                    ForEach(Array(b.lines.enumerated()), id: \.offset) { _, line in
                        HStack(alignment: .firstTextBaseline, spacing: 7) {
                            Circle().fill(Palette.orange).frame(width: 4, height: 4).offset(y: -2)
                            Text(line).font(.callout).fixedSize(horizontal: false, vertical: true)
                        }
                    }
                }
            }
            .card(tint: Palette.orange)
            .transition(.move(edge: .top).combined(with: .opacity))
        }
    }

    func visible(_ b: MorningBrief) -> Bool {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = store.tz
        let today = dayKey(store.now)
        if ProcessInfo.processInfo.environment["DEYE_SNAPSHOT_BRIEF"] == "1" { return true }   // design renders only
        guard closedDay != today, cal.component(.hour, from: store.now) < 12 else { return false }
        if let at = b.at { return dayKey(at) == today }
        return true
    }

    func dayKey(_ d: Date) -> String { Fmt.formatter("yyyy-MM-dd", tz: store.tz).string(from: d) }
}
