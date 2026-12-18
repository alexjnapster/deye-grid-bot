import SwiftUI

// The main page's order (design 2026-12-18, patches/design-20261218/widget-plan.md):
//   hero (battery %, light state + how long, the ETA, the voltage as a slim bar) → attention, only when something needs you
//   → charging in one line → outlook (schedule + forecast) → live flow + cameras → details, collapsed → quiet footer.
// Battery %, the ETA and the voltage each show once on the open page; the details repeat them only when unfolded.

// MARK: - Hero

struct HeroCard: View {
    @EnvironmentObject var store: Store

    var body: some View {
        let l = store.live
        let on = l.grid == "on", off = l.grid == "off", bad = l.gridUnusable
        let tint: Color = bad ? Palette.orange : on ? Palette.on : off ? Palette.off : .secondary
        let loading = !store.hasData
        let old = store.dataIsOld
        let dim = old ? 0.5 : 1.0   // over 30 min old: never shown as if live (the freshness lines stay full strength)
        HStack(alignment: .center, spacing: Space.l) {
            BatteryRing(soc: l.soc, power: l.batteryPower, hoursLeft: nil, animate: store.panelVisible, size: 104, caption: false)
                .placeholder(loading)
                .opacity(dim)
                .help(ringHelp(l))
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 7) {
                    ZStack {
                        Circle().fill(tint.opacity(0.22)).frame(width: 14, height: 14)
                        Circle().fill(tint).frame(width: 7, height: 7)
                    }
                    Text(loading ? "Завантаження…" : bad ? "Мережа є, але непридатна" : on ? "Світло є" : off ? "Світла немає" : "Стан невідомий")
                        .font(.headline).foregroundStyle(loading ? Color.secondary : tint)
                        .fixedSize(horizontal: false, vertical: true)
                        .opacity(dim)
                    Spacer(minLength: 0)
                    if !loading { FreshnessLabel() }
                }
                if bad, !loading {
                    Text(l.unusableText).font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                        .opacity(dim)
                }
                if let s = l.since, !loading {
                    duration(store.now.timeIntervalSince(s))
                        .help("з \(Fmt.clock(s, tz: store.tz, now: store.now))")
                        .opacity(dim)
                }
                timeLine(l, off: off).opacity(dim)
                if !off && !loading { VoltageBar(voltage: l.voltage, frequency: l.frequency).opacity(dim) }
                if !loading { ServerSilentLine() }
            }
            .placeholder(loading)
        }
        .animation(.smooth(duration: 0.4), value: l.grid)
        .card(padding: Space.l, tint: loading ? nil : tint)
        .accessibilityElement(children: .combine)
    }

    /// "2 год 11 хв" with big numbers and small units.
    func duration(_ s: TimeInterval) -> Text {
        let m = max(0, Int(s / 60)), h = m / 60, r = m % 60
        func n(_ x: Int) -> Text { Text("\(x)").font(Typo.number(30)).monospacedDigit() }
        func u(_ x: String) -> Text { Text(x).font(Typo.number(15, .medium)).foregroundColor(.secondary) }
        if h == 0 { return n(r) + u(" хв") }
        if h >= 48 { return n(h / 24) + u(" д ") + n(h % 24) + u(" год") }
        return n(h) + u(" год ") + n(r) + u(" хв")
    }

    /// The one time line: while charging, the bot's own ETA (live.json charge.eta); on battery, how long it lasts.
    @ViewBuilder
    func timeLine(_ l: Live, off: Bool) -> some View {
        if let e = store.live.ext.etaGoal, (l.batteryPower ?? 0) < -30 {
            VStack(alignment: .leading, spacing: 0) {
                Label("до \(e.target)\u{00A0}% о \(Fmt.clock(e.at, tz: store.tz, now: store.now))", systemImage: "battery.100percent.bolt")
                    .font(.callout.weight(.semibold)).foregroundStyle(Palette.battery).symbolRenderingMode(.hierarchical)
                if let m = e.minutes {
                    Text("ще ≈\u{00A0}\(Fmt.duration(Double(m) * 60)) при цьому темпі").font(.caption).foregroundStyle(.secondary)
                }
            }
            .monospacedDigit().fixedSize(horizontal: false, vertical: true)
            .help(store.live.ext.eta ?? "Оцінка бота за поточним темпом заряду")
        } else if off, let h = l.hoursLeft {
            Label("вистачить ≈\u{00A0}\(Fmt.duration(h * 3600))", systemImage: "hourglass")
                .font(.callout.weight(.semibold)).foregroundStyle(Palette.soc(l.soc)).monospacedDigit()
                .help("Приблизно на стільки вистачить батареї при поточному споживанні")
        } else if let p = l.batteryPower, abs(p) >= 30 {
            Text(p < 0 ? "заряджається \(Fmt.power(-p))" : "віддає \(Fmt.power(p))")
                .font(.callout).foregroundStyle(.secondary).monospacedDigit()
        }
    }

    func ringHelp(_ l: Live) -> String {
        var p = ["Заряд батареї"]
        if let k = l.insights.health?.capacityKWh ?? l.batteryKWh, let s = l.soc {
            p.append("≈ \(Fmt.dec(k * s / 100)) з \(Fmt.dec(k)) кВт·год")
        }
        if let p0 = l.batteryPower, abs(p0) >= 30 { p.append(p0 < 0 ? "заряджається \(Fmt.power(-p0))" : "віддає \(Fmt.power(p0))") }
        return p.joined(separator: " · ")
    }
}

/// The grid voltage as one slim bar (0–260 V, the bot's 158 V hold and 180 V fast-climb marks), value on the right.
struct VoltageBar: View {
    let voltage: Double?
    var frequency: Double? = nil

    var body: some View {
        let c = Palette.volt(voltage)
        HStack(spacing: Space.s) {
            GeometryReader { g in
                let w = g.size.width
                ZStack(alignment: .leading) {
                    Capsule().fill(Palette.track)
                    Capsule().fill(c.gradient)
                        .frame(width: max(6, w * min(1, max(0, (voltage ?? 0) / 260))))
                        .animation(.spring(response: 0.7, dampingFraction: 0.85), value: voltage)
                    ForEach([158.0, 180.0], id: \.self) { m in
                        Rectangle().fill(Color.primary.opacity(0.35)).frame(width: 1, height: 10).offset(x: w * m / 260)
                    }
                }
            }
            .frame(height: 6)
            Text(voltage.map { "\(Int($0.rounded()))\u{00A0}В" } ?? "—")
                .font(Typo.number(15)).monospacedDigit().foregroundStyle(c == .secondary ? .secondary : .primary)
                .contentTransition(.numericText(value: voltage ?? 0))
                .fixedSize()
        }
        .help("Напруга мережі" + (frequency.flatMap { $0 > 1 ? " · \(Fmt.dec($0, 2))\u{00A0}Гц" : nil } ?? "")
              + ". Позначки: 158 В — нижче бот знижує струм, 180 В — швидкий підйом")
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Напруга \(voltage.map { "\(Int($0.rounded())) вольт" } ?? "невідома")")
        .copyable(voltage.map { "\(Int($0.rounded())) В" } ?? "—")
    }
}

// MARK: - Attention (only when something needs you)

struct AttentionStrip: View {
    @EnvironmentObject var store: Store
    @State private var system = SystemSnapshot()

    var body: some View {
        let l = store.live
        VStack(spacing: Space.s) {
            if let a = l.airAlert, a.isRed {
                AlertBanner(alert: a).copyable(a.spokenSummary, title: "Скопіювати тривогу")
            } else if let a = l.airAlert, a.isYellow {
                YellowBanner(alert: a).copyable(a.warnText ?? "Жовтий рівень", title: "Скопіювати")
            }
            if l.charge.paused || l.ext.pause != nil { PauseStrip() }
            HoldBanner()
            if let w = FooterView.warning(store) {
                row("exclamationmark.triangle.fill", Palette.orange, w)
            }
            ForEach(system.parts.filter { $0.state == .down }) { p in
                row("xmark.octagon.fill", Palette.red, p.line)
            }
        }
        .animation(.spring(response: 0.45, dampingFraction: 0.85), value: l.airAlert?.isRed)
        .task(id: store.dir) {
            while !Task.isCancelled {
                system = SystemStatusRow.load(store.dir, now: Date())
                try? await Task.sleep(nanoseconds: 30_000_000_000)
            }
        }
    }

    func row(_ symbol: String, _ c: Color, _ text: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: Space.s) {
            Image(systemName: symbol).foregroundStyle(c).symbolRenderingMode(.hierarchical)
            Text(text).font(.callout).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
        }
        .padding(Space.m)
        .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(c.opacity(0.13)))
        .accessibilityElement(children: .combine)
    }
}

/// «⏸ Авто-зарядка на паузі з 03:49» with the one primary action, ▶.
struct PauseStrip: View {
    @EnvironmentObject var store: Store

    var body: some View {
        let pz = store.live.ext.pause
        HStack(spacing: Space.m) {
            Image(systemName: "pause.circle.fill").font(.system(size: 22)).foregroundStyle(Palette.orange)
            VStack(alignment: .leading, spacing: 1) {
                Text("Авто-зарядка на паузі").font(.callout.weight(.semibold))
                Text(detail(pz)).font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 0)
            Button { store.resumeAuto() } label: {
                Label("Відновити", systemImage: "play.fill").font(.callout.weight(.semibold))
                    .padding(.horizontal, Space.m).padding(.vertical, 6)
                    .background(Capsule().fill(Palette.blue))
                    .foregroundStyle(.white)
            }
            .buttonStyle(.plain)
            .disabled(store.busy != nil || store.requestPending(Req.settings))
            .help("Бот почне з 5 А і підніматиме струм кроками після стабільної паузи")
        }
        .padding(Space.m)
        .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(Palette.orange.opacity(0.13)))
        .accessibilityElement(children: .combine)
    }

    func detail(_ pz: PauseState?) -> String {
        var p: [String] = []
        if let s = pz?.since { p.append("з \(Fmt.clock(s, tz: store.tz, now: store.now))") }
        switch pz?.why {
        case "restore": p.append("після «Повернути мої налаштування»")
        case "manual": p.append("ви змінили струм вручну")
        default: break
        }
        p.append("бот нічого не змінює")
        return p.joined(separator: " · ")
    }
}

// MARK: - Charging in one card

/// One headline and one detail line; taps open the full charging tab in the details.
struct ChargingSummary: View {
    @EnvironmentObject var store: Store
    var open: () -> Void

    var body: some View {
        let c = store.live.charge, l = store.live
        if l.grid == "on", c.mode == "on" || c.mode == "test", !c.paused {
            Button(action: open) {
                HStack(alignment: .center, spacing: Space.m) {
                    Image(systemName: "bolt.batteryblock.fill").font(.system(size: 15, weight: .semibold))
                        .foregroundStyle(Palette.battery).frame(width: 30, height: 30)
                        .background(Circle().fill(Palette.battery.opacity(0.16)))
                    VStack(alignment: .leading, spacing: 2) {
                        Text(headline(c, l)).font(.callout.weight(.semibold)).monospacedDigit()
                            .fixedSize(horizontal: false, vertical: true)
                        if let d = detail(c) {
                            Text(d).font(.caption).foregroundStyle(.secondary).monospacedDigit()
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    Spacer(minLength: 0)
                    Image(systemName: "chevron.right").font(.caption.weight(.semibold)).foregroundStyle(.tertiary)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .opacity(store.dataIsOld ? 0.5 : 1)
            .card(padding: Space.m)
            .help(store.dataIsOld ? "Дані застарілі: \(Freshness.text(store.dataAge ?? 0))" : "Відкрити керування зарядкою")
        }
    }

    func headline(_ c: ChargeStatus, _ l: Live) -> String {
        let a = c.amps.map { "\($0)\u{00A0}А" }
        if let cn = l.ext.chargeNow, cn.active { return "Зарядити зараз" + (a.map { " · \($0)" } ?? "") }
        if c.mode == "test" { return "Тестовий режим" + (a.map { " · бот радив би \($0)" } ?? "") }
        return "Заряджаю" + (a.map { " \($0)" } ?? "") + (c.levels.map { lv in c.level.map { " · крок \($0 + 1) з \(lv)" } ?? "" } ?? "")
    }

    /// The bot's own «what next» («Чекаю: напруга ≥ 165 В ще 1 хв → 60 А»), shortened to one line's worth.
    func detail(_ c: ChargeStatus) -> String? {
        guard var s = c.extra.statusText, !s.isEmpty else { return nil }
        s = s.replacingOccurrences(of: "Чекаю: ", with: "Далі: ")
        return s
    }
}

// MARK: - Details

/// «Подробиці»: everything that repeats the hero or is read rarely, folded by default (remembered).
struct DetailsHeader: View {
    @Binding var open: Bool

    var body: some View {
        Button { withAnimation(.snappy(duration: 0.3)) { open.toggle() } } label: {
            HStack {
                SectionTitle(text: open ? "Подробиці" : "Подробиці: наживо, графіки, зарядка", symbol: "square.stack.3d.up")
                Spacer()
                Image(systemName: "chevron.down").font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                    .rotationEffect(.degrees(open ? 180 : 0))
            }
            .padding(.horizontal, Space.m).padding(.vertical, Space.s)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(open ? "Сховати подробиці" : "Показати подробиці")
    }
}
