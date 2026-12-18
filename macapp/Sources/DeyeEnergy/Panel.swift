import AppKit
import Charts
import SwiftUI

// MARK: - Look

/// 8-pt rhythm (4 for hairline steps), one radius family, one type scale.
enum Space {
    static let xs: CGFloat = 4, s: CGFloat = 8, m: CGFloat = 12, l: CGFloat = 16
}

enum Radius {
    static let card: CGFloat = 22, inner: CGFloat = 14, chip: CGFloat = 9
}

enum Typo {
    static func number(_ size: CGFloat, _ weight: Font.Weight = .semibold) -> Font { .system(size: size, weight: weight, design: .rounded) }
    static let hero = number(48)
    static let heroUnit = number(22, .medium)
    static let tile = number(24)
    static let micro = Font.system(size: 10, weight: .medium)
}

extension View {
    /// A soft rounded module, like Control Center: a quiet fill on the panel's glass (no glass-on-glass).
    func card(padding: CGFloat = Space.m, tint: Color? = nil) -> some View { modifier(CardBackground(padding: padding, tint: tint)) }

    /// Liquid Glass circle for small toolbar controls on macOS 26; a quiet fill before that.
    @ViewBuilder
    func glassCircle() -> some View {
        #if compiler(>=6.2)
        if #available(macOS 26.0, *) {
            self.glassEffect(.regular.interactive(), in: Circle())
        } else {
            self.background(Circle().fill(.quaternary.opacity(0.7)))
        }
        #else
        self.background(Circle().fill(.quaternary.opacity(0.7)))
        #endif
    }

    /// Loading look: soft placeholder shapes instead of fake numbers.
    @ViewBuilder
    func placeholder(_ on: Bool) -> some View {
        if on { self.redacted(reason: .placeholder).opacity(0.55) } else { self }
    }
}

struct CardBackground: ViewModifier {
    @Environment(\.colorScheme) private var scheme
    @Environment(\.colorSchemeContrast) private var contrast
    let padding: CGFloat
    var tint: Color?

    func body(content: Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: Radius.card, style: .continuous)
        let dark = scheme == .dark
        content
            .padding(padding)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background {
                ZStack {
                    shape.fill(Palette.card)
                    if let tint {
                        // a faint ambient wash of the state colour from the top-left corner
                        shape.fill(RadialGradient(colors: [tint.opacity(dark ? 0.16 : 0.08), .clear],
                                                  center: .topLeading, startRadius: 0, endRadius: 260))
                    }
                    if contrast == .increased { shape.strokeBorder(Color.primary.opacity(0.45), lineWidth: 1) }
                    else if dark { shape.strokeBorder(Color.white.opacity(0.06), lineWidth: 0.5) }
                }
                .shadow(color: .black.opacity(dark ? 0 : 0.04), radius: 8, y: 2)
            }
    }
}

/// Toolbar circle button: Liquid Glass, brightens on hover, dips on press.
struct IconButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View { Styled(configuration: configuration) }

    struct Styled: View {
        let configuration: Configuration
        @State private var hover = false
        var body: some View {
            configuration.label
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(hover ? Color.primary : Color.primary.opacity(0.72))
                .frame(width: 28, height: 28)
                .background(Circle().fill(Color.primary.opacity(hover ? 0.07 : 0)))
                .contentShape(Circle())
                .glassCircle()
                .scaleEffect(configuration.isPressed ? 0.9 : 1)
                .onHover { hover = $0 }
                .animation(.easeOut(duration: 0.14), value: hover)
                .animation(.spring(response: 0.22, dampingFraction: 0.7), value: configuration.isPressed)
        }
    }
}

/// Full-width tinted action (restore, restart): stronger fill on hover, a press dip, a dim disabled state.
struct TintedButtonStyle: ButtonStyle {
    let color: Color
    func makeBody(configuration: Configuration) -> some View { Styled(configuration: configuration, color: color) }

    struct Styled: View {
        let configuration: Configuration
        let color: Color
        @State private var hover = false
        @Environment(\.isEnabled) private var enabled
        @Environment(\.colorScheme) private var scheme
        @Environment(\.colorSchemeContrast) private var contrast
        /// In dark mode the tint alone is too dim on its own fill: lift it towards white.
        var label: Color {
            guard scheme == .dark else { return color }
            if #available(macOS 15.0, *) { return color.mix(with: .white, by: 0.45) }
            return .white
        }

        var body: some View {
            let shape = RoundedRectangle(cornerRadius: Radius.inner, style: .continuous)
            configuration.label
                .font(.callout.weight(.semibold))
                .foregroundStyle(enabled ? label : Color.secondary)
                .padding(.horizontal, Space.m).padding(.vertical, Space.s)
                .frame(maxWidth: .infinity)
                .background(shape.fill((enabled ? color : Color.gray).opacity(hover && enabled ? 0.24 : scheme == .dark ? 0.18 : 0.12)))
                .overlay(shape.strokeBorder((enabled ? color : Color.gray).opacity(contrast == .increased ? 0.8 : 0.22),
                                            lineWidth: contrast == .increased ? 1 : 0.5))
                .contentShape(shape)
                .scaleEffect(configuration.isPressed ? 0.98 : 1)
                .onHover { hover = $0 }
                .animation(.easeOut(duration: 0.14), value: hover)
                .animation(.spring(response: 0.22, dampingFraction: 0.75), value: configuration.isPressed)
        }
    }
}

/// A segmented control with a sliding selection and hover feedback.
struct SegmentBar<T: Hashable>: View {
    let items: [T]
    let selection: T?
    let title: (T) -> String
    var symbol: ((T) -> String)? = nil
    var tint: (T) -> Color? = { _ in nil }
    var shortcuts = false          // ⌘1, ⌘2, … pick the items
    let pick: (T) -> Void
    @Namespace private var ns
    @State private var hover: T?
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        HStack(spacing: 2) {
            ForEach(items, id: \.self) { item in
                let sel = item == selection
                let c = tint(item)
                Button { pick(item) } label: {
                    HStack(spacing: 5) {
                        if let symbol { Image(systemName: symbol(item)).font(.system(size: 11, weight: .semibold)) }
                        Text(title(item)).font(.callout.weight(sel ? .semibold : .medium))
                    }
                    .foregroundStyle(sel ? (c == nil ? Color.primary : Color.white) : hover == item ? Color.primary : Color.secondary)
                    .frame(maxWidth: .infinity).frame(height: 28)
                    .background {
                        let shape = RoundedRectangle(cornerRadius: Radius.chip, style: .continuous)
                        if sel {
                            Group {
                                if let c { shape.fill(c.gradient) } else { shape.fill(scheme == .dark ? Palette.track : Palette.card) }
                            }
                            .shadow(color: .black.opacity(scheme == .dark ? 0.25 : 0.10), radius: 2, y: 1)
                            .matchedGeometryEffect(id: "sel", in: ns)
                        } else if hover == item {
                            shape.fill(Color.primary.opacity(0.05))
                        }
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .onHover { inside in if inside { hover = item } else if hover == item { hover = nil } }
                .accessibilityAddTraits(sel ? .isSelected : [])
                .modifier(Shortcut(index: shortcuts ? items.firstIndex(of: item) : nil))
            }
        }
        .padding(3)
        .background(RoundedRectangle(cornerRadius: Radius.inner - 2, style: .continuous).fill(scheme == .dark ? Palette.card : Palette.track.opacity(0.8)))
        .animation(.spring(response: 0.32, dampingFraction: 0.86), value: selection)
        .animation(.easeOut(duration: 0.12), value: hover)
        // ← → move the selection while a segment has keyboard focus
        .onMoveCommand { d in
            guard let s = selection, let i = items.firstIndex(of: s) else { return }
            switch d {
            case .left where i > 0: pick(items[i - 1])
            case .right where i + 1 < items.count: pick(items[i + 1])
            default: break
            }
        }
        .accessibilityElement(children: .contain)
    }

    private struct Shortcut: ViewModifier {
        let index: Int?
        func body(content: Content) -> some View {
            if let i = index, i < 9 {
                content.keyboardShortcut(KeyEquivalent(Character("\(i + 1)")), modifiers: .command)
            } else { content }
        }
    }
}

/// A small capsule badge (countdowns, modes).
struct Pill: View {
    let text: String
    var color: Color = .secondary
    var body: some View {
        Text(text)
            .font(.caption.weight(.semibold)).monospacedDigit()
            .foregroundStyle(color)
            .padding(.horizontal, Space.s).padding(.vertical, 3)
            .background(Capsule().fill(color.opacity(0.14)))
            .overlay(Capsule().strokeBorder(color.opacity(0.18), lineWidth: 0.5))
            .contentTransition(.numericText())
    }
}

extension Color {
    /// One colour per appearance, from hex (same values as the Telegram Mini App's CSS variables).
    static func dyn(_ light: UInt32, _ dark: UInt32) -> Color {
        func ns(_ h: UInt32) -> NSColor {
            NSColor(srgbRed: CGFloat((h >> 16) & 0xff) / 255, green: CGFloat((h >> 8) & 0xff) / 255, blue: CGFloat(h & 0xff) / 255, alpha: 1)
        }
        return Color(nsColor: NSColor(name: nil) { ap in
            ap.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua ? ns(dark) : ns(light)
        })
    }
}

/// Shared with miniapp.html: Apple system palette, 22 pt cards.
enum Palette {
    static let bg = Color.dyn(0xf2f2f7, 0x000000)
    static let card = Color.dyn(0xffffff, 0x1c1c1e)
    static let card2 = Color.dyn(0xf2f2f7, 0x2c2c2e)
    static let track = Color.dyn(0xe5e5ea, 0x3a3a3c)
    static let green = Color.dyn(0x28cd41, 0x30d158)
    static let red = Color.dyn(0xff3b30, 0xff453a)
    static let orange = Color.dyn(0xff9500, 0xff9f0a)
    static let yellow = Color.dyn(0xffcc00, 0xffd60a)
    static let blue = Color.dyn(0x007aff, 0x0a84ff)
    static let limit = Color.dyn(0x5e5ce6, 0x9d9bff)   // grid limit line: calm indigo
    static let teal = Color.dyn(0x32ade6, 0x64d2ff)

    static let grid = orange
    static let solar = yellow
    static let battery = green
    static let home = blue
    static let off = red
    static let on = green
    static let voltage = yellow

    /// Same thresholds as the Mini App's battery ring.
    static func soc(_ s: Double?) -> Color {
        guard let s else { return .secondary }
        return s >= 50 ? green : s >= 25 ? yellow : red
    }

    /// Same thresholds as the Mini App's voltage gauge.
    static func volt(_ v: Double?) -> Color {
        guard let v else { return .secondary }
        return v < 130 ? red : v < 160 ? orange : v < 200 ? yellow : green
    }
}

struct SectionTitle: View {
    let text: String
    var symbol: String? = nil
    var body: some View {
        HStack(spacing: 6) {
            if let symbol { Image(systemName: symbol).font(.system(size: 10, weight: .bold)).accessibilityHidden(true) }
            Text(text.uppercased()).font(.system(size: 10.5, weight: .semibold)).tracking(0.7)
        }
        .foregroundStyle(.secondary)
        .accessibilityAddTraits(.isHeader)
    }
}

// MARK: - Panel

struct PanelView: View {
    @EnvironmentObject var store: Store
    @State private var page: Page
    private let initialTab: MainPage.Tab

    enum Page { case main, settings, values, bot }

    init(page: Page = .main, tab: MainPage.Tab = .chart) {
        _page = State(initialValue: page)
        initialTab = tab
    }

    @State private var contentHeight: CGFloat = 0

    /// Never taller than the screen; beyond that the panel scrolls.
    private var maxHeight: CGFloat {
        if Self.uncapped { return .greatestFiniteMagnitude }   // --snapshot renders the whole panel
        return (NSScreen.main?.visibleFrame.height ?? 900) - 16
    }
    static var uncapped = false

    var body: some View {
        ZStack(alignment: .bottom) {
            // The panel sizes itself to its content on every change (tabs, banners, toasts):
            // measure the ideal height, size the frame (and the window, see WindowVisibility) to it.
            ScrollView(.vertical, showsIndicators: contentHeight > maxHeight) {
                Group {
                    switch page {
                    case .main: MainPage(page: $page, tab: initialTab)
                    case .settings: SettingsPage(page: $page)
                    case .values: ValuesPage(page: $page)
                    case .bot: BotSettingsPage(page: $page)
                    }
                }
                .fixedSize(horizontal: false, vertical: true)
                .transition(.asymmetric(insertion: .opacity.combined(with: .offset(x: 12)), removal: .opacity))
                .background(GeometryReader { g in Color.clear.preference(key: ContentHeight.self, value: g.size.height) })
            }
            .scrollDisabled(contentHeight <= maxHeight)
            .scrollBounceBehavior(.basedOnSize)
            .frame(height: contentHeight > 0 ? min(contentHeight, maxHeight) : nil)
            .onPreferenceChange(ContentHeight.self) { h in
                if abs(h - contentHeight) > 0.5 { contentHeight = h }
            }
            if page == .bot && !store.botEdits.isEmpty {
                BotEditsBar()
                    .padding(.bottom, store.toast == nil ? 0 : 56)
                    .transition(.move(edge: .bottom).combined(with: .opacity))
            }
            if let t = store.toast {
                HStack(spacing: Space.s) {
                    Image(systemName: t.ok ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                        .symbolRenderingMode(.hierarchical)
                        .foregroundStyle(t.ok ? Palette.on : .orange)
                    Text(t.text).font(.callout.weight(.medium)).lineLimit(2)
                }
                .padding(.horizontal, Space.l).padding(.vertical, 10)
                .background(.regularMaterial, in: Capsule())
                .overlay(Capsule().strokeBorder(Color.primary.opacity(0.08), lineWidth: 0.5))
                .shadow(color: .black.opacity(0.18), radius: 14, y: 6)
                .padding(.bottom, Space.l)
                .transition(.move(edge: .bottom).combined(with: .opacity).combined(with: .scale(scale: 0.96)))
                .accessibilityAddTraits(.updatesFrequently)
            }
        }
        .frame(width: 392)
        .background(Palette.bg)
        .background(WindowVisibility(height: min(contentHeight, maxHeight)) { v in store.panelVisible = v })
        .animation(.spring(response: 0.4, dampingFraction: 0.85), value: store.toast)
        .animation(.easeInOut(duration: 0.22), value: page)
        .animation(.spring(response: 0.35, dampingFraction: 0.85), value: store.botEdits.isEmpty)
    }
}

struct ContentHeight: PreferenceKey {
    static let defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = max(value, nextValue()) }
}

struct MainPage: View {
    @EnvironmentObject var store: Store
    @Binding var page: PanelView.Page
    @State private var tab: Tab

    enum Tab: String, CaseIterable {
        case chart = "Графік", stats = "Статистика", charge = "Зарядка"
        var symbol: String {
            switch self {
            case .chart: return "chart.xyaxis.line"
            case .stats: return "chart.bar.fill"
            case .charge: return "bolt.batteryblock.fill"
            }
        }
    }

    init(page: Binding<PanelView.Page>, tab: Tab = .chart) {
        _page = page
        _tab = State(initialValue: tab)
    }

    var body: some View {
        VStack(spacing: Space.m) {
            TopBar(page: $page)
            if let a = store.live.airAlert, a.isRed {
                AlertBanner(alert: a).copyable(a.spokenSummary, title: "Скопіювати тривогу")
                    .transition(.move(edge: .top).combined(with: .opacity))
            } else if let a = store.live.airAlert, a.isYellow {
                YellowBanner(alert: a).copyable(a.warnText ?? "Жовтий рівень", title: "Скопіювати")
                    .transition(.move(edge: .top).combined(with: .opacity))
            }
            MorningBriefCard()
            HeroView()
            LiveEnergyStrip(dir: store.dir)   // Live on home Wi-Fi (LiveLAN.swift); hidden without livelan
            ReadinessCard()
            if let c = ChargingCheckCard.visible(store) {
                ChargingCheckCard(check: c).transition(.opacity)
            }
            ScheduleStrip()
            if let f = store.live.forecast { ForecastCard(f: f) }
            CamerasRow(dir: store.dir)
            EnergyFlowView().frame(height: 140).card(padding: Space.m)
            if !store.live.stations.isEmpty { StationsCard() }
            if let s = store.live.charge.extra.suggested, !store.bandsDismissed {
                BandSuggestionCard(s: s).transition(.opacity)
            } else if let s = store.live.charge.extra.suggestedSettings, !store.bandsDismissed {
                SettingsSuggestionCard(s: s).transition(.opacity)
            }
            SegmentBar(items: Tab.allCases, selection: tab, title: \.rawValue, symbol: { $0.symbol }, shortcuts: true) { tab = $0 }
            Group {
                switch tab {
                case .chart: ChartCard()
                case .stats: VStack(spacing: Space.m) { StatsCard(); PeakLoadCard() }
                case .charge: ChargeCard()
                }
            }
            .frame(minHeight: 196, alignment: .top)
            .transition(.opacity)
            .animation(.snappy(duration: 0.25), value: tab)
            FooterView()
        }
        .padding(Space.l)
        .animation(.spring(response: 0.45, dampingFraction: 0.85), value: store.live.airAlert?.isRed)
        .animation(.easeInOut(duration: 0.3), value: store.live.airAlert?.isYellow)
    }
}

// MARK: - Air-raid alert

/// Red (yellow level: orange) card at the top of the panel while an alert is on.
struct AlertBanner: View {
    @EnvironmentObject var store: Store
    let alert: AirAlert

    var spoken: String {
        let credit = alert.threatCredit.map { ". \($0)" } ?? ""
        let near = alert.nearby.map { t -> String in
            let km = t.km.map { "~\(Int($0.rounded())) км" } ?? ""
            return ". \(t.text) \(km)"
        }.joined()
        return "\(alert.kindText) \(alert.place). " + alert.threats.joined(separator: ", ") + credit + near
    }

    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        let c = alert.level == "yellow" ? Palette.orange : Palette.red
        VStack(alignment: .leading, spacing: Space.m) {
            HStack(alignment: .center, spacing: Space.m) {
                ZStack {
                    if !PanelView.uncapped { PulseHalo(active: store.panelVisible && !reduceMotion) }   // ping, only while on screen
                    Circle().fill(.white.opacity(0.22))
                    Image(systemName: "light.beacon.max.fill")
                        .font(.system(size: 17, weight: .semibold))
                        .foregroundStyle(.white)
                }
                .frame(width: 38, height: 38)
                .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 2) {
                    Text(alert.place.isEmpty ? alert.kindText : "\(alert.kindText) · \(alert.place)")
                        .font(.headline).foregroundStyle(.white)
                        .lineLimit(2).fixedSize(horizontal: false, vertical: true)
                    if let since = alert.since {
                        Text("з \(Fmt.clock(since, tz: store.tz, now: store.now)) · \(Fmt.duration(store.now.timeIntervalSince(since)))")
                            .font(.caption.weight(.medium)).monospacedDigit()
                            .foregroundStyle(.white.opacity(0.85))
                            .contentTransition(.numericText())
                    }
                }
                Spacer(minLength: 0)
            }
            if !alert.threatItems.isEmpty {
                ChipFlow(spacing: 6) {
                    ForEach(alert.threatItems, id: \.self) { t in ThreatChip(item: t, onRed: true) }
                }
                if let credit = alert.threatCredit {
                    Label(credit, systemImage: "info.circle")
                        .font(.caption2.weight(.medium))
                        .foregroundStyle(.white.opacity(0.8))
                        .labelStyle(CreditLabel())
                        .fixedSize(horizontal: false, vertical: true)
                }
            } else if !alert.threats.isEmpty {
                ChipFlow(spacing: 6) {
                    ForEach(alert.threats, id: \.self) { t in
                        Text(t)
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(.white)
                            .padding(.horizontal, 10).padding(.vertical, 5)
                            .background(Capsule().fill(.white.opacity(0.2)))
                            .overlay(Capsule().strokeBorder(.white.opacity(0.25), lineWidth: 0.5))
                    }
                }
                if let credit = alert.threatCredit {
                    // unofficial reason: its source sits right under the chips, always
                    Label(credit, systemImage: "info.circle")
                        .font(.caption2.weight(.medium))
                        .foregroundStyle(.white.opacity(0.8))
                        .labelStyle(CreditLabel())
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            if alert.areas.count > 1 {
                AreaList(areas: alert.areas, onColor: .white)
            }
            if alert.isRed && !alert.nearby.isEmpty {
                VStack(spacing: 0) {
                    ForEach(Array(alert.nearby.enumerated()), id: \.offset) { i, t in
                        if i > 0 { Divider().overlay(.white.opacity(0.18)) }
                        TrackRow(track: t)
                    }
                }
                .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(.black.opacity(0.12)))
            }
            if let h = alert.historyText {
                Text(h).font(.caption2.weight(.medium)).monospacedDigit()
                    .foregroundStyle(.white.opacity(0.75))
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(Space.l)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background {
            RoundedRectangle(cornerRadius: Radius.card, style: .continuous)
                .fill(LinearGradient(colors: [c, c.opacity(0.78)], startPoint: .topLeading, endPoint: .bottomTrailing))
                .shadow(color: c.opacity(0.35), radius: 12, y: 4)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(spoken)
    }
}

private struct CreditLabel: LabelStyle {
    func makeBody(configuration: Configuration) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 4) { configuration.icon; configuration.title }
    }
}

/// One nearby track under the alert chips: what, where, which way.
struct TrackRow: View {
    let track: AirAlert.Track

    var body: some View {
        HStack(spacing: Space.s) {
            Image(systemName: track.symbol)
                .font(.system(size: 11, weight: .semibold))
                .foregroundStyle(.white)
                .frame(width: 22, height: 22)
                .background(Circle().fill(.white.opacity(0.2)))
            Text(track.text.isEmpty ? track.type : track.text)
                .font(.caption.weight(.medium)).foregroundStyle(.white)
                .lineLimit(2).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: Space.s)
            if let km = track.km {
                Text("~\(Int(km.rounded())) км")
                    .font(.caption.weight(.semibold)).monospacedDigit().foregroundStyle(.white)
            }
            if let h = track.heading {
                Image(systemName: "location.north.fill")
                    .font(.system(size: 10, weight: .bold))
                    .foregroundStyle(.white.opacity(0.9))
                    .rotationEffect(.degrees(h))
                    .frame(width: 16)
                    .help("курс \(Int(h.rounded()))°")
            } else if let h = track.headingText {
                Text(h).font(.caption2).foregroundStyle(.white.opacity(0.8)).lineLimit(1)
            }
        }
        .padding(.horizontal, Space.m).padding(.vertical, 7)
    }
}

/// Quiet line when alerts are on but nothing is happening.
struct AlertQuietRow: View {
    @EnvironmentObject var store: Store
    let alert: AirAlert

    var body: some View {
        HStack(spacing: Space.s) {
            Image(systemName: "checkmark.shield.fill").foregroundStyle(Palette.green).symbolRenderingMode(.hierarchical)
                .accessibilityHidden(true)
            Text(alert.place.isEmpty ? "Тривоги немає" : "Тривоги немає · \(alert.place)")
                .font(.caption.weight(.medium))
            Spacer(minLength: Space.s)
            if let e = alert.error {
                Text(e).font(.caption2).foregroundStyle(.secondary).lineLimit(1).truncationMode(.tail)
                    .help(e)
            } else if let c = alert.checked {
                Text("перевірено \(Fmt.time(c, tz: store.tz))").font(.caption2).foregroundStyle(.tertiary).monospacedDigit()
            }
        }
        .padding(.horizontal, Space.m).padding(.vertical, Space.s)
        .background(Capsule().fill(Palette.card))
        .help(alert.historyText ?? "")
        .accessibilityElement(children: .combine)
    }
}

/// Wraps chips onto new lines.
struct ChipFlow: Layout {
    var spacing: CGFloat = 6

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let rows = arrange(width: proposal.width ?? .infinity, subviews)
        let h = rows.reduce(0) { $0 + $1.height } + spacing * CGFloat(max(0, rows.count - 1))
        let w = rows.map(\.width).max() ?? 0
        return CGSize(width: proposal.width ?? w, height: h)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        var y = bounds.minY
        for row in arrange(width: bounds.width, subviews) {
            var x = bounds.minX
            for i in row.items {
                let s = subviews[i].sizeThatFits(.unspecified)
                subviews[i].place(at: CGPoint(x: x, y: y), proposal: ProposedViewSize(s))
                x += s.width + spacing
            }
            y += row.height + spacing
        }
    }

    private func arrange(width: CGFloat, _ subviews: Subviews) -> [(items: [Int], width: CGFloat, height: CGFloat)] {
        var rows: [(items: [Int], width: CGFloat, height: CGFloat)] = []
        var cur: [Int] = [], w: CGFloat = 0, h: CGFloat = 0
        for (i, v) in subviews.enumerated() {
            let s = v.sizeThatFits(.unspecified)
            if !cur.isEmpty && w + spacing + s.width > width {
                rows.append((cur, w, h)); cur = []; w = 0; h = 0
            }
            w += (cur.isEmpty ? 0 : spacing) + s.width
            h = max(h, s.height)
            cur.append(i)
        }
        if !cur.isEmpty { rows.append((cur, w, h)) }
        return rows
    }
}

// MARK: - Top bar

struct TopBar: View {
    @EnvironmentObject var store: Store
    @Binding var page: PanelView.Page
    @AppStorage("showSchedule") private var showSchedule = true
    @AppStorage("notifyGrid") private var notifyGrid = true
    @State private var moreHover = false

    static var version: String {
        let i = Bundle.main.infoDictionary
        let v = i?["CFBundleShortVersionString"] as? String ?? "dev"
        let b = i?["CFBundleVersion"] as? String
        return b.map { "\(v) (\($0))" } ?? v
    }

    var body: some View {
        HStack(spacing: Space.s) {
            ZStack {
                RoundedRectangle(cornerRadius: 9, style: .continuous)
                    .fill(LinearGradient(colors: [Palette.solar, Palette.grid], startPoint: .topLeading, endPoint: .bottomTrailing))
                RoundedRectangle(cornerRadius: 9, style: .continuous)
                    .strokeBorder(LinearGradient(colors: [.white.opacity(0.55), .white.opacity(0)], startPoint: .top, endPoint: .bottom), lineWidth: 0.75)
                Image(systemName: "bolt.fill").font(.system(size: 15, weight: .bold)).foregroundStyle(.white)
                    .shadow(color: .black.opacity(0.18), radius: 1, y: 0.5)
            }
            .frame(width: 32, height: 32)
            .shadow(color: Palette.grid.opacity(0.35), radius: 6, y: 3)
            .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 1) {
                Text("Deye Energy").font(.headline)
                Group {
                    if let busy = store.busy {
                        HStack(spacing: Space.xs) {
                            ProgressView().controlSize(.mini)
                            Text(busy).lineLimit(1)
                        }
                    } else {
                        Text(store.live.sn.map { "Інвертор \($0)" } ?? "Інвертор").monospacedDigit()
                    }
                }
                .font(.caption).foregroundStyle(.secondary)
                .transition(.opacity)
            }
            .animation(.easeInOut(duration: 0.2), value: store.busy)
            Spacer()
            Button { store.refresh() } label: { Image(systemName: "arrow.clockwise") }
                .buttonStyle(IconButtonStyle()).help("Оновити").accessibilityLabel("Оновити")
            Button { page = .bot } label: { Image(systemName: "gearshape.2") }
                .buttonStyle(IconButtonStyle()).help("Налаштування бота").accessibilityLabel("Налаштування бота")
            Button { page = .settings } label: { Image(systemName: "slider.horizontal.3") }
                .buttonStyle(IconButtonStyle()).help("Налаштування інвертора").accessibilityLabel("Налаштування інвертора")
            Menu {
                Button("Всі показники інвертора") { page = .values }
                Toggle("Графік відключень у рядку меню", isOn: $showSchedule)
                Toggle("Сповіщення: світло є / немає", isOn: $notifyGrid)
                Toggle("Запускати при вході", isOn: Binding(get: { LoginItem.enabled }, set: { LoginItem.set($0) }))
                Divider()
                Button("Відкрити журнал бота") { NSWorkspace.shared.open(store.dir.appendingPathComponent("bot.log")) }
                Button("Відкрити папку бота") { NSWorkspace.shared.open(store.dir) }
                Divider()
                Text("Deye Energy \(Self.version)")
                Button("Вийти з Deye Energy") { NSApp.terminate(nil) }
            } label: {
                Image(systemName: "ellipsis").font(.system(size: 13, weight: .semibold))
                    .foregroundStyle(moreHover ? Color.primary : Color.primary.opacity(0.72))
                    .frame(width: 28, height: 28)
                    .background(Circle().fill(Color.primary.opacity(moreHover ? 0.07 : 0)))
            }
            .menuStyle(.button)
            .accessibilityLabel("Більше")
            .help("Більше")
            .buttonStyle(.plain)
            .menuIndicator(.hidden)
            .fixedSize()
            .glassCircle()
            .onHover { moreHover = $0 }
            .animation(.easeOut(duration: 0.14), value: moreHover)
            .help("Ще")
            .accessibilityLabel("Ще")
        }
    }
}

// MARK: - Hero: grid state, big voltage, battery ring

struct HeroView: View {
    @EnvironmentObject var store: Store

    var body: some View {
        let l = store.live
        let on = l.grid == "on", off = l.grid == "off", bad = l.gridUnusable
        let tint: Color = bad ? Palette.orange : on ? Palette.on : off ? Palette.off : .secondary
        let loading = !store.hasData
        let old = (store.dataAge ?? 0) >= 30 * 60
        HStack(alignment: .center, spacing: Space.l) {
            VStack(alignment: .leading, spacing: Space.xs) {
                HStack(spacing: 7) {
                    ZStack {
                        Circle().fill(tint.opacity(0.22)).frame(width: 14, height: 14)
                        Circle().fill(tint).frame(width: 7, height: 7)
                    }
                    Text(loading ? "Завантаження…" : bad ? "Мережа є, але непридатна (\(l.unusableText))"
                         : on ? "Світло є" : off ? "Світла немає" : "Стан невідомий")
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(loading ? Color.secondary : tint)
                        .contentTransition(.interpolate)
                        .lineLimit(2).fixedSize(horizontal: false, vertical: true)
                    if !loading { FreshnessLabel() }
                }
                if !loading { ServerSilentLine() }
                Group {
                    if off {
                        // without power the useful number is how long it has been off
                        bigDuration(l.since.map { store.now.timeIntervalSince($0) })
                            .lineLimit(1).minimumScaleFactor(0.6)
                        Text(l.since.map { "без світла · з \(Fmt.clock($0, tz: store.tz, now: store.now))" } ?? "без світла")
                            .font(.caption).foregroundStyle(.secondary).monospacedDigit()
                    } else {
                        VoltageGauge(voltage: l.voltage)
                            .help("Напруга в мережі. Червоний < 130 В, помаранчевий < 160, жовтий < 200, зелений — норма")
                            .copyable(l.voltage.map { "\(Int($0.rounded())) В" } ?? "—")
                        HStack(spacing: 6) {
                            if let f = l.frequency, f > 1 { Text(String(format: "%.2f Гц", f)) }
                            if l.phases.count > 1 {
                                Text(l.phases.map { "\($0.0) \(Int($0.1))" }.joined(separator: " · "))
                            }
                            if let s = l.since { Text("· \(Fmt.duration(store.now.timeIntervalSince(s)))") }
                        }
                        .font(.caption).foregroundStyle(.secondary).monospacedDigit().lineLimit(1)
                    }
                }
                .placeholder(loading)
                .opacity(old ? 0.5 : 1)   // over 30 min old: never shown as if live
            }
            .accessibilityElement(children: .combine)
            Spacer(minLength: 0)
            BatteryRing(soc: l.soc, power: l.batteryPower, hoursLeft: off && l.eta == nil ? l.hoursLeft : nil, animate: store.panelVisible,
                        eta: l.eta.map { e in (e.duration, Fmt.clock(e.at, tz: store.tz, now: store.now), e.estimated) })
                .placeholder(loading)
                .help(ringHelp(l))
                .opacity(old ? 0.5 : 1)
        }
        .animation(.smooth(duration: 0.5), value: l.voltage)
        .animation(.smooth(duration: 0.4), value: l.grid)
        .card(padding: Space.l, tint: loading ? nil : tint)
    }

    func ringHelp(_ l: Live) -> String {
        var p = ["Заряд батареї"]
        if let k = l.insights.health?.capacityKWh ?? l.batteryKWh, let s = l.soc {
            p.append(String(format: "≈ %.1f з %.1f кВт·год", k * s / 100, k))
        }
        if let p0 = l.batteryPower, abs(p0) >= 30 { p.append(p0 < 0 ? "заряджається \(Fmt.power(-p0))" : "віддає \(Fmt.power(p0))") }
        return p.joined(separator: " · ")
    }

    /// "2 год 15 хв" with big numbers and small units.
    func bigDuration(_ s: TimeInterval?) -> Text {
        guard let s else { return Text("—").font(Typo.hero) }
        let m = max(0, Int(s / 60)), h = m / 60, r = m % 60
        func n(_ x: Int) -> Text { Text("\(x)").font(Typo.hero).monospacedDigit() }
        func u(_ x: String) -> Text { Text(x).font(Typo.heroUnit).foregroundColor(.secondary) }
        if h == 0 { return n(r) + u(" хв") }
        if r == 0 { return n(h) + u(" год") }
        return n(h) + u(" год ") + n(r) + u(" хв")
    }

    func voltageText(_ l: Live) -> String {
        guard let v = l.voltage else { return "—" }
        return "\(Int(v.rounded()))"
    }

    func voltageGradient(_ v: Double?) -> LinearGradient {
        let c: Color = {
            guard let v else { return .primary }
            if v < 170 { return .orange }
            if v > 250 { return .red }
            return .primary
        }()
        return LinearGradient(colors: [c, c.opacity(0.78)], startPoint: .top, endPoint: .bottom)
    }
}

struct BatteryRing: View {
    let soc: Double?
    let power: Double?
    let hoursLeft: Double?
    var animate = true
    var eta: (duration: String, at: String, estimated: Bool)? = nil   // while charging: time to 100 %

    var body: some View {
        let frac = min(1, max(0, (soc ?? 0) / 100))
        let charging = (power ?? 0) < -30, discharging = (power ?? 0) > 30
        let c = Palette.soc(soc)
        VStack(spacing: Space.xs) {
            ZStack {
                Circle().stroke(Palette.track, lineWidth: 8)
                Circle()
                    .trim(from: 0, to: frac)
                    .stroke(AngularGradient(colors: [c.opacity(0.55), c], center: .center,
                                            startAngle: .degrees(0), endAngle: .degrees(360 * frac)),
                            style: StrokeStyle(lineWidth: 8, lineCap: .round))
                    .rotationEffect(.degrees(-90))
                    .shadow(color: c.opacity(0.35), radius: 5)
                    .animation(.spring(duration: 0.8), value: frac)
                HStack(alignment: .firstTextBaseline, spacing: 1) {
                    Text(soc.map { "\(Int($0.rounded()))" } ?? "—")
                        .font(Typo.number(26)).monospacedDigit().lineLimit(1).minimumScaleFactor(0.7)
                        .contentTransition(.numericText(value: soc ?? 0))
                    Text("%").font(Typo.number(12, .medium)).foregroundStyle(.secondary)
                }
                if charging {
                    Image(systemName: "bolt.fill").font(.system(size: 9, weight: .bold))
                        .foregroundStyle(.white).padding(4)
                        .background(Circle().fill(Palette.battery.gradient))
                        .overlay(Circle().strokeBorder(.white.opacity(0.6), lineWidth: 1))
                        .offset(x: 29, y: -29)
                        .transition(.scale.combined(with: .opacity))
                }
            }
            .frame(width: 80, height: 80)
            .padding(.bottom, 2)
            Text(charging ? "Заряд \(Fmt.power(power))" : discharging ? "Розряд \(Fmt.power(power))" : "Батарея")
                .font(.caption.weight(.medium)).foregroundStyle(.secondary).monospacedDigit()
                .contentTransition(.numericText())
            if charging, let e = eta {
                VStack(spacing: 0) {
                    Text("до 100% ≈ \(e.duration)").font(.caption2.weight(.semibold)).foregroundStyle(Palette.battery)
                    Text("о \(e.at)").font(.caption2).foregroundStyle(.secondary)
                }
                .monospacedDigit().multilineTextAlignment(.center)
                .help(e.estimated ? "Оцінка за поточною потужністю заряду" : "Скільки ще заряджати до 100% з поточною швидкістю")
                .transition(.opacity)
            } else if let h = hoursLeft {
                Text("≈ \(Fmt.duration(h * 3600))").font(.caption2).foregroundStyle(.tertiary).monospacedDigit()
                    .help("Приблизно на стільки вистачить батареї")
            }
        }
        .animation(.smooth(duration: 0.4), value: soc)
        .animation(.smooth(duration: 0.3), value: charging)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Батарея \(soc.map { "\(Int($0.rounded())) відсотків" } ?? "невідомо")"
                            + (charging ? ", заряджається \(Fmt.power(power))" : discharging ? ", розряджається \(Fmt.power(power))" : "")
                            + (hoursLeft.map { ", вистачить приблизно на \(Fmt.duration($0 * 3600))" } ?? "")
                            + (charging ? (eta.map { ", до 100 відсотків приблизно \($0.duration), о \($0.at)" } ?? "") : ""))
    }
}

/// Half-ring gauge, 0–260 V, coloured like the Mini App (red < 130, orange < 160, yellow < 200, green).
struct VoltageGauge: View {
    let voltage: Double?

    var body: some View {
        let frac = min(1, max(0.005, (voltage ?? 0) / 260))
        let c = Palette.volt(voltage)
        ZStack(alignment: .bottom) {
            Arc().stroke(Palette.track, style: StrokeStyle(lineWidth: 12, lineCap: .round))
            Arc().trim(from: 0, to: frac)
                .stroke(c, style: StrokeStyle(lineWidth: 12, lineCap: .round))
                .shadow(color: c.opacity(0.35), radius: 6)
                .animation(.spring(response: 0.8, dampingFraction: 0.85), value: frac)
            VStack(spacing: -4) {
                Text(voltage.map { "\(Int($0.rounded()))" } ?? "—")
                    .font(Typo.number(40, .bold)).monospacedDigit()
                    .contentTransition(.numericText(value: voltage ?? 0))
                Text("вольт").font(.caption).foregroundStyle(.secondary)
            }
        }
        .frame(width: 168, height: 96)
        .padding(.top, Space.xs)
        .animation(.smooth(duration: 0.4), value: voltage)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Напруга \(voltage.map { "\(Int($0.rounded())) вольт" } ?? "невідома")")
    }

    struct Arc: Shape {
        func path(in r: CGRect) -> Path {
            let lw: CGFloat = 6
            let radius = min(r.width / 2, r.height) - lw
            var p = Path()
            p.addArc(center: CGPoint(x: r.midX, y: r.maxY - lw), radius: radius,
                     startAngle: .degrees(180), endAngle: .degrees(0), clockwise: false)
            return p
        }
    }
}

// MARK: - Schedule at a glance

struct ScheduleStrip: View {
    @EnvironmentObject var store: Store

    var body: some View {
        VStack(alignment: .leading, spacing: Space.m) {
            HStack {
                SectionTitle(text: "Графік · черга 1.1", symbol: "calendar")
                Spacer()
                countdown
            }
            if let e = store.emergency {
                Label(e, systemImage: "exclamationmark.octagon.fill")
                    .font(.callout.weight(.semibold)).foregroundStyle(.red)
                    .symbolRenderingMode(.hierarchical)
            }
            headline
            let days = upcomingDays
            if days.isEmpty {
                Text("Графіка ще немає").font(.caption).foregroundStyle(.secondary)
            } else {
                VStack(spacing: Space.s) {
                    ForEach(days) { d in
                        DayBar(day: d, now: store.now, tz: store.tz)
                            .help(d.ranges.isEmpty ? "Відключень за графіком немає"
                                  : "Відключення: " + d.ranges.map { "\(Fmt.hm($0.lowerBound))–\(Fmt.hm($0.upperBound))" }.joined(separator: ", "))
                    }
                }
            }
            AccuracyLine()
        }
        .card()
    }

    @ViewBuilder var countdown: some View {
        if let o = store.currentOutage {
            Pill(text: "ще \(Fmt.shortDuration(o.end.timeIntervalSince(store.now)))", color: Palette.off)
        } else if let o = store.nextOutage {
            Pill(text: "через \(Fmt.shortDuration(o.start.timeIntervalSince(store.now)))", color: .orange)
        }
    }

    @ViewBuilder var headline: some View {
        if let o = store.currentOutage {
            Text("Світло за графіком о **\(Fmt.time(o.end, tz: store.tz))**")
                .font(.callout).monospacedDigit()
            forecast(until: o.end)
        } else if let o = store.nextOutage {
            Text("Наступне відключення **\(Fmt.time(o.start, tz: store.tz))–\(Fmt.time(o.end, tz: store.tz))**")
                .font(.callout).monospacedDigit()
        } else if !store.scheduleDays.isEmpty {
            Label("Відключень не заплановано", systemImage: "checkmark.seal.fill")
                .font(.callout).foregroundStyle(Palette.on).symbolRenderingMode(.hierarchical)
        }
    }

    /// During an outage: will the battery last until the power is due back?
    @ViewBuilder func forecast(until back: Date) -> some View {
        if store.live.grid == "off", let h = store.live.hoursLeft, h > 0 {
            let end = store.now.addingTimeInterval(h * 3600)
            let ok = end >= back
            Label {
                Text(ok ? "Батареї вистачить до \(Fmt.clock(end, tz: store.tz, now: store.now)), із запасом \(Fmt.duration(end.timeIntervalSince(back)))"
                        : "Батареї вистачить лише до \(Fmt.clock(end, tz: store.tz, now: store.now)): на \(Fmt.duration(back.timeIntervalSince(end))) менше, ніж треба")
                    .monospacedDigit()
            } icon: {
                Image(systemName: ok ? "checkmark.circle.fill" : "exclamationmark.triangle.fill").symbolRenderingMode(.hierarchical)
            }
            .font(.caption.weight(.medium))
            .foregroundStyle(ok ? Palette.green : Palette.orange)
            .fixedSize(horizontal: false, vertical: true)
        }
    }

    var upcomingDays: [ScheduleDay] {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = store.tz
        let today = cal.startOfDay(for: store.now)
        return Array(store.scheduleDays.filter { $0.day >= today }.prefix(2))
    }
}

struct DayBar: View {
    let day: ScheduleDay
    let now: Date
    let tz: TimeZone

    /// The day split into on/off pieces (minutes), so colours never overlap and blend.
    var pieces: [(range: Range<Int>, off: Bool)] {
        var out: [(Range<Int>, Bool)] = []
        var cur = 0
        for r in day.ranges {
            let a = max(cur, min(1440, r.lowerBound)), b = max(a, min(1440, r.upperBound))
            if a > cur { out.append((cur..<a, false)) }
            if b > a { out.append((a..<b, true)) }
            cur = max(cur, b)
        }
        if cur < 1440 { out.append((cur..<1440, false)) }
        return out
    }

    var body: some View {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = tz
        let isToday = cal.isDate(day.day, inSameDayAs: now)
        let nowMin = now.timeIntervalSince(day.day) / 60
        let hm: (Int) -> String = { String(format: "%02d:%02d", $0 / 60, $0 % 60) }
        return HStack(alignment: .top, spacing: Space.m) {
            Text(isToday ? "Сьогодні" : "Завтра")
                .font(.caption.weight(.medium)).foregroundStyle(isToday ? .primary : .secondary)
                .frame(width: 56, height: 16, alignment: .leading)
            VStack(spacing: Space.xs) {
                GeometryReader { geo in
                    let w = geo.size.width
                    ZStack(alignment: .leading) {
                        ForEach(Array(pieces.enumerated()), id: \.offset) { _, p in
                            let x = w * CGFloat(p.range.lowerBound) / 1440
                            let pw = w * CGFloat(p.range.count) / 1440
                            // the part of the day already gone is quieter
                            let past = isToday && Double(p.range.upperBound) <= nowMin
                            Group {
                                if p.off {
                                    Capsule().fill(Palette.track)
                                        .overlay(Capsule().strokeBorder(Palette.card, lineWidth: 2))
                                } else {
                                    Rectangle().fill(Palette.on)
                                }
                            }
                            .opacity(past ? 0.45 : 1)
                            .frame(width: max(2, pw))
                            .offset(x: x)
                        }
                    }
                    .frame(width: w, height: geo.size.height, alignment: .leading)
                    .clipShape(Capsule())
                    .overlay(alignment: .leading) {
                        if isToday && nowMin >= 0 && nowMin <= 1440 {
                            Capsule().fill(Color.primary)
                                .frame(width: 3, height: 20)
                                .shadow(color: .black.opacity(0.25), radius: 1.5)
                                .offset(x: w * CGFloat(nowMin) / 1440 - 1.5)
                        }
                    }
                }
                .frame(height: 16)
                GeometryReader { geo in
                    ForEach([0, 6, 12, 18, 24], id: \.self) { h in
                        Text("\(h)").font(.system(size: 9, weight: .medium)).foregroundStyle(.tertiary).monospacedDigit()
                            .fixedSize()
                            .position(x: min(max(geo.size.width * CGFloat(h) / 24, 4), geo.size.width - 5), y: 5)
                    }
                }
                .frame(height: 10)
                .accessibilityHidden(true)
            }
        }
        .help(day.ranges.map { "\(hm($0.lowerBound))–\(hm($0.upperBound))" }.joined(separator: ", "))
        .accessibilityElement(children: .ignore)
        .accessibilityLabel((isToday ? "Сьогодні" : "Завтра") + ": "
                            + (day.ranges.isEmpty ? "без відключень" : "відключення " + day.ranges.map { "\(hm($0.lowerBound))–\(hm($0.upperBound))" }.joined(separator: ", ")))
    }
}

// MARK: - Animated energy flow

struct EnergyFlowView: View {
    @EnvironmentObject var store: Store
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.colorScheme) private var scheme

    enum LabelSide { case below, trailing }

    struct Node {
        let symbol: String
        let title: String
        let value: String
        let color: Color
        let active: Bool
    }

    static let r: CGFloat = 19   // node radius

    var body: some View {
        let l = store.live
        let gridW = l.gridIn
        let solarW = l.solar ?? 0
        let battW = l.batteryPower ?? 0   // + discharging
        let loadW = l.load ?? 0
        let hasSolar = l.solar != nil
        let off = l.grid == "off"
        // dots move only while the panel is on screen (and never with Reduce Motion): ~0% CPU when closed
        let paused = !store.panelVisible || reduceMotion
        GeometryReader { geo in
            let w = geo.size.width, h = geo.size.height
            let midY: CGFloat = hasSolar ? 64 : 46
            let hub = CGPoint(x: w * 0.5, y: midY)
            let gridP = CGPoint(x: Self.r + 24, y: midY)
            let homeP = CGPoint(x: w - Self.r - 24, y: midY)
            let battP = CGPoint(x: w * 0.5, y: h - Self.r - 2)
            let solarP = CGPoint(x: w * 0.5, y: Self.r + 2)
            ZStack {
                // lines and hub: drawn once per data change; the moving dots: Core Animation (FlowDots).
                // Snapshots can't capture a layer view, so they draw the dots here, frozen.
                let lines = flowLines(gridP: gridP, solarP: solarP, battP: battP, homeP: homeP, hub: hub,
                                      gridW: gridW, solarW: solarW, battW: battW, loadW: loadW, hasSolar: hasSolar, off: off)
                ZStack {
                Canvas { g, _ in
                    for l in lines.all { base(&g, l) }
                    if PanelView.uncapped { for l in lines.active { dots(&g, l, t: 0.4) } }
                    let hr: CGFloat = 4
                    g.fill(Path(ellipseIn: CGRect(x: hub.x - hr - 2, y: hub.y - hr - 2, width: (hr + 2) * 2, height: (hr + 2) * 2)),
                           with: .color(.secondary.opacity(0.12)))
                    g.fill(Path(ellipseIn: CGRect(x: hub.x - hr, y: hub.y - hr, width: hr * 2, height: hr * 2)),
                           with: .color(.secondary.opacity(0.55)))
                }
                if !PanelView.uncapped {
                    FlowDots(lines: lines.active, paused: paused).allowsHitTesting(false)
                }
                }
                .accessibilityHidden(true)
                node(Node(symbol: off ? "bolt.slash.fill" : "bolt.fill", title: "Мережа",
                          value: off ? "немає" : Fmt.power(gridW), color: off ? Palette.off : Palette.grid,
                          active: gridW > 10 || off), at: gridP, side: .below)
                node(Node(symbol: "house.fill", title: "Будинок", value: Fmt.power(l.load), color: Palette.home, active: loadW > 10),
                     at: homeP, side: .below)
                node(Node(symbol: batterySymbol(l.soc), title: battW < -30 ? "Заряд батареї" : battW > 30 ? "Розряд батареї" : "Батарея",
                          value: abs(battW) >= 30 ? Fmt.power(battW) : "0 Вт", color: Palette.battery, active: abs(battW) > 30),
                     at: battP, side: .trailing)
                if hasSolar {
                    node(Node(symbol: solarW > 10 ? "sun.max.fill" : "sun.max", title: "Сонце", value: Fmt.power(solarW),
                              color: Palette.solar, active: solarW > 10), at: solarP, side: .trailing)
                }
            }
        }
        .placeholder(!store.hasData)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Потоки енергії")
        .accessibilityValue(spokenFlow(l, gridW: gridW, solarW: solarW, battW: battW, off: off, hasSolar: hasSolar))
        .animation(.smooth(duration: 0.45), value: l.load)
        .animation(.smooth(duration: 0.45), value: l.batteryPower)
        .animation(.smooth(duration: 0.45), value: l.grid)
    }

    func spokenFlow(_ l: Live, gridW: Double, solarW: Double, battW: Double, off: Bool, hasSolar: Bool) -> String {
        var p: [String] = [off ? "Мережі немає" : "З мережі \(Fmt.power(gridW))", "Будинок споживає \(Fmt.power(l.load))"]
        if battW < -30 { p.append("батарея заряджається \(Fmt.power(-battW))") }
        else if battW > 30 { p.append("батарея віддає \(Fmt.power(battW))") }
        else { p.append("батарея в спокої") }
        if hasSolar { p.append("сонце \(Fmt.power(solarW))") }
        return p.joined(separator: ", ")
    }

    func batterySymbol(_ soc: Double?) -> String {
        guard let s = soc else { return "battery.0percent" }
        return s > 87 ? "battery.100percent" : s > 62 ? "battery.75percent" : s > 37 ? "battery.50percent" : s > 12 ? "battery.25percent" : "battery.0percent"
    }

    @ViewBuilder
    func node(_ n: Node, at p: CGPoint, side: LabelSide) -> some View {
        let r = Self.r
        let dark = scheme == .dark
        Group {
            ZStack {
                Circle().fill(n.active ? AnyShapeStyle(LinearGradient(colors: [n.color.opacity(dark ? 0.32 : 0.22), n.color.opacity(dark ? 0.16 : 0.10)],
                                                                      startPoint: .top, endPoint: .bottom))
                                       : AnyShapeStyle(Color.secondary.opacity(0.10)))
                Circle().strokeBorder(n.active ? n.color.opacity(0.5) : Color.secondary.opacity(0.18), lineWidth: 1)
                Image(systemName: n.symbol).font(.system(size: 15, weight: .semibold))
                    .foregroundStyle(n.active ? n.color : Color.secondary)
                    .symbolRenderingMode(.hierarchical)
                    .contentTransition(.symbolEffect(.replace))
            }
            .frame(width: r * 2, height: r * 2)
            .shadow(color: n.active ? n.color.opacity(0.35) : .clear, radius: 8)
            .position(p)
            let labels = VStack(alignment: side == .below ? .center : .leading, spacing: 1) {
                Text(n.value).font(.caption.weight(.semibold)).monospacedDigit()
                    .foregroundStyle(n.active ? .primary : .secondary)
                    .contentTransition(.numericText())
                Text(n.title).font(Typo.micro).foregroundStyle(.secondary)
            }
            .fixedSize()
            switch side {
            case .below:
                labels.frame(width: 110).position(x: p.x, y: p.y + r + 17)
            case .trailing:
                labels.frame(width: 120, alignment: .leading).position(x: p.x + r + 10 + 60, y: p.y)
            }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(n.title): \(n.value)")
    }

    /// The four (or five) lines: all of them for the faint base, the ones carrying power for the dots.
    func flowLines(gridP: CGPoint, solarP: CGPoint, battP: CGPoint, homeP: CGPoint, hub: CGPoint,
                   gridW: Double, solarW: Double, battW: Double, loadW: Double, hasSolar: Bool, off: Bool)
        -> (all: [(FlowLine, Bool)], active: [FlowLine]) {
        var all: [(FlowLine, Bool)] = []
        func add(_ a0: CGPoint, _ b0: CGPoint, _ watts: Double, _ color: Color, fromHub: Bool = false) {
            let dx = b0.x - a0.x, dy = b0.y - a0.y, full = hypot(dx, dy)
            guard full > 1 else { return }
            let ux = dx / full, uy = dy / full
            let ia = fromHub ? 8 : Self.r + 3, ib = fromHub ? Self.r + 3 : 8   // keep lines out of the node circles
            let a = CGPoint(x: a0.x + ux * ia, y: a0.y + uy * ia), b = CGPoint(x: b0.x - ux * ib, y: b0.y - uy * ib)
            // more power: faster and denser dots (speed in steps, so small changes don't restart the motion)
            let speed = ((16 + min(watts, 7000) / 7000 * 60) / 4).rounded() * 4
            let gap: Double = watts > 3000 ? 14 : watts > 1000 ? 18 : 24
            all.append((FlowLine(a: a, b: b, speed: speed, gap: gap, color: color), watts > 10))
        }
        add(gridP, hub, gridW, off ? Palette.off : Palette.grid)
        if hasSolar { add(solarP, hub, solarW, Palette.solar) }
        if battW > 0 { add(battP, hub, battW, Palette.battery) } else { add(hub, battP, -battW, Palette.battery, fromHub: true) }
        add(hub, homeP, loadW, Palette.home, fromHub: true)
        return (all, all.filter { $0.1 }.map { $0.0 })
    }

    func base(_ g: inout GraphicsContext, _ x: (FlowLine, Bool)) {
        var path = Path()
        path.move(to: x.0.a)
        path.addLine(to: x.0.b)
        g.stroke(path, with: .color(x.0.color.opacity(x.1 ? 0.26 : 0.09)), style: StrokeStyle(lineWidth: 2, lineCap: .round))
    }

    /// Frozen dots, for snapshots only.
    func dots(_ g: inout GraphicsContext, _ l: FlowLine, t: Double) {
        let len = hypot(l.b.x - l.a.x, l.b.y - l.a.y)
        guard len > 1 else { return }
        var d = (t * l.speed).truncatingRemainder(dividingBy: l.gap)
        while d < len {
            let f = d / len
            let p = CGPoint(x: l.a.x + (l.b.x - l.a.x) * f, y: l.a.y + (l.b.y - l.a.y) * f)
            let fade = min(1, min(d, len - d) / 10)
            let glow: CGFloat = 5, r: CGFloat = 2.3
            g.fill(Path(ellipseIn: CGRect(x: p.x - glow, y: p.y - glow, width: glow * 2, height: glow * 2)),
                   with: .color(l.color.opacity(0.18 * fade)))
            g.fill(Path(ellipseIn: CGRect(x: p.x - r, y: p.y - r, width: r * 2, height: r * 2)),
                   with: .color(l.color.opacity(fade)))
            d += l.gap
        }
    }
}

// MARK: - Chart

struct ChartCard: View {
    @EnvironmentObject var store: Store
    @State private var hover: Date?

    /// A sample to draw: voltage only while the grid is on, and a segment number so outages break the line.
    struct Point: Identifiable {
        let t: Date
        let v: Double?
        let soc: Double?
        let seg: Int
        var id: Double { t.timeIntervalSince1970 }
    }

    var points: [Point] {
        var seg = 0, wasOn = true
        return store.samples.map { s in
            let on = s.grid != "off" && (s.voltage ?? 0) > 50
            if on && !wasOn { seg += 1 }
            wasOn = on
            return Point(t: s.t, v: on ? s.voltage : nil, soc: s.soc, seg: seg)
        }
    }

    /// Spoken: lowest / highest voltage and the battery range over the window.
    var chartSummary: String {
        let v = store.samples.compactMap(\.voltage), b = store.samples.compactMap(\.soc)
        var p: [String] = []
        if let lo = v.min(), let hi = v.max() { p.append("напруга від \(Int(lo)) до \(Int(hi)) вольт") }
        if let lo = b.min(), let hi = b.max() { p.append("батарея від \(Int(lo)) до \(Int(hi)) відсотків") }
        let off = store.samples.filter { $0.grid == "off" }.count
        if off > 0 { p.append("були відключення") }
        return p.joined(separator: ", ")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: Space.s) {
            HStack {
                SectionTitle(text: "Напруга і батарея", symbol: "chart.xyaxis.line")
                Spacer()
                Picker("", selection: $store.chartHours) {
                    Text("6 год").tag(6)
                    Text("24 год").tag(24)
                    Text("3 дні").tag(72)
                }
                .pickerStyle(.menu)
                .labelsHidden()
                .fixedSize()
                .controlSize(.small)
                .onChange(of: store.chartHours) { Task { await store.loadHistory() } }
            }
            if store.samples.count < 2 {
                VStack(spacing: Space.s) {
                    if store.historyLoaded {
                        Image(systemName: "chart.line.uptrend.xyaxis").font(.title2).foregroundStyle(.tertiary)
                        Text("Ще мало даних для графіка").font(.caption).foregroundStyle(.secondary)
                    } else {
                        ProgressView().controlSize(.small)
                        Text("Завантажую історію…").font(.caption).foregroundStyle(.secondary)
                    }
                }
                .frame(maxWidth: .infinity, minHeight: 156)
                .transition(.opacity)
            } else {
                let pts = points
                // show the window that has data (history may be shorter than the chosen period)
                let first = store.samples.first?.t ?? store.now
                let start = max(store.now.addingTimeInterval(-Double(store.chartHours) * 3600),
                                min(first, store.now.addingTimeInterval(-1200)))
                Chart {
                    ForEach(store.outageSpans) { o in
                        RectangleMark(xStart: .value("t", max(o.start, start)), xEnd: .value("t", o.end))
                            .foregroundStyle(Palette.off.opacity(0.16))
                    }
                    ForEach(pts) { p in
                        if let v = p.v {
                            AreaMark(x: .value("t", p.t), yStart: .value("В", 0), yEnd: .value("В", v), series: .value("s", "a\(p.seg)"))
                                .foregroundStyle(LinearGradient(colors: [Palette.voltage.opacity(0.45), Palette.voltage.opacity(0.0)],
                                                                startPoint: .top, endPoint: .bottom))
                                .interpolationMethod(.monotone)
                            LineMark(x: .value("t", p.t), y: .value("В", v), series: .value("s", "v\(p.seg)"))
                                .foregroundStyle(Palette.voltage)
                                .lineStyle(StrokeStyle(lineWidth: 2, lineCap: .round, lineJoin: .round))
                                .interpolationMethod(.monotone)
                        }
                    }
                    ForEach(pts) { p in
                        if let soc = p.soc {
                            LineMark(x: .value("t", p.t), y: .value("В", soc * 2.6), series: .value("s", "soc"))
                                .foregroundStyle(Palette.battery)
                                .lineStyle(StrokeStyle(lineWidth: 2, lineCap: .round, lineJoin: .round))
                                .interpolationMethod(.monotone)
                        }
                    }
                    if let h = hover, let p = pts.min(by: { abs($0.t.timeIntervalSince(h)) < abs($1.t.timeIntervalSince(h)) }) {
                        RuleMark(x: .value("t", p.t))
                            .foregroundStyle(Color.secondary.opacity(0.45))
                            .lineStyle(StrokeStyle(lineWidth: 1))
                            .annotation(position: .top, spacing: 0, overflowResolution: .init(x: .fit(to: .chart), y: .fit(to: .chart))) {
                                tooltip(p)
                            }
                        if let v = p.v {
                            PointMark(x: .value("t", p.t), y: .value("В", v)).foregroundStyle(Palette.voltage).symbolSize(36)
                        }
                        if let soc = p.soc {
                            PointMark(x: .value("t", p.t), y: .value("В", soc * 2.6)).foregroundStyle(Palette.battery).symbolSize(36)
                        }
                    }
                    ForEach([130, 230], id: \.self) { g in
                        RuleMark(y: .value("В", g))
                            .foregroundStyle(Palette.track)
                            .lineStyle(StrokeStyle(lineWidth: 1, dash: [3, 4]))
                            // label at the leading edge, on a card-coloured capsule, so no line runs through it
                            .annotation(position: .overlay, alignment: .leading) {
                                Text("\(g) В").font(.system(size: 8.5, weight: .semibold)).foregroundStyle(.secondary)
                                    .padding(.horizontal, 4).padding(.vertical, 1)
                                    .background(Capsule().fill(Palette.card))
                                    .padding(.leading, 2)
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
                .chartXScale(domain: start...store.now, range: .plotDimension(startPadding: 2, endPadding: 6))
                .chartYScale(domain: 0...260)
                .chartLegend(.hidden)
                .chartYAxis {
                    AxisMarks(position: .leading, values: [0, 100, 200]) { v in
                        AxisGridLine(stroke: StrokeStyle(lineWidth: 0.5)).foregroundStyle(.quaternary)
                        AxisValueLabel { if let d = v.as(Double.self) { Text("\(Int(d))") } }
                    }
                    AxisMarks(position: .trailing, values: [0, 130, 260]) { v in
                        AxisValueLabel { if let d = v.as(Double.self) { Text("\(Int(d / 2.6))%").foregroundStyle(Palette.battery.opacity(0.85)) } }
                    }
                }
                .chartXAxis {
                    AxisMarks(values: .automatic(desiredCount: 4)) { _ in
                        AxisGridLine(stroke: StrokeStyle(lineWidth: 0.5)).foregroundStyle(.quaternary)
                    }
                    AxisMarks(values: .automatic(desiredCount: 4)) { v in
                        AxisValueLabel(collisionResolution: .greedy) {
                            if let d = v.as(Date.self) { Text(Fmt.time(d, tz: store.tz)) }
                        }
                    }
                }
                .environment(\.locale, Locale(identifier: "uk_UA"))
                .environment(\.timeZone, store.tz)
                .font(.system(size: 9.5).monospacedDigit())
                .frame(height: 136)
                .accessibilityLabel("Графік напруги і заряду батареї за \(store.chartHours) год")
                .copyable("Останні \(store.chartHours) год: " + chartSummary, title: "Скопіювати підсумок")
                .accessibilityChartDescriptor(TimeSeriesDescriptor(
                    title: "Напруга і батарея за \(store.chartHours) год",
                    summary: chartSummary, tz: store.tz,
                    series: [.init(name: "Напруга", unit: "В", range: 0...260,
                                   points: store.samples.compactMap { s in s.voltage.map { (s.t, $0) } }),
                             .init(name: "Батарея", unit: "%", range: 0...100,
                                   points: store.samples.compactMap { s in s.soc.map { (s.t, $0) } })]))
                HStack(spacing: Space.l) {
                    legend(Palette.voltage, "Напруга, В", block: true)
                    legend(Palette.battery, "Батарея, %", block: true)
                    legend(Palette.off.opacity(0.35), "Без світла", block: true)
                }
                .font(Typo.micro).foregroundStyle(.secondary)
            }
        }
        .animation(.easeInOut(duration: 0.25), value: store.samples.count < 2)
        .card()
    }

    func tooltip(_ p: Point) -> some View {
        HStack(spacing: Space.s) {
            Text(Fmt.clock(p.t, tz: store.tz, now: store.now)).foregroundStyle(.secondary)
            if let v = p.v {
                Text("\(Int(v.rounded())) В").foregroundStyle(Palette.voltage)
            } else {
                Text("без світла").foregroundStyle(Palette.red)
            }
            if let soc = p.soc { Text("\(Int(soc.rounded()))%").foregroundStyle(Palette.green) }
        }
        .font(.system(size: 10, weight: .semibold)).monospacedDigit()
        .padding(.horizontal, Space.s).padding(.vertical, 4)
        .background(Capsule().fill(Palette.card).shadow(color: .black.opacity(0.15), radius: 4, y: 1))
        .overlay(Capsule().strokeBorder(Color.primary.opacity(0.08), lineWidth: 0.5))
    }

    func legend(_ c: Color, _ s: String, dashed: Bool = false, block: Bool = false) -> some View {
        HStack(spacing: 5) {
            if block {
                RoundedRectangle(cornerRadius: 3).fill(c).frame(width: 10, height: 10)
            } else if dashed {
                HStack(spacing: 2) { ForEach(0..<3, id: \.self) { _ in Capsule().fill(c).frame(width: 3, height: 2) } }
            } else {
                Capsule().fill(c).frame(width: 12, height: 2.5)
            }
            Text(s)
        }
    }
}

// MARK: - Stats

struct StatsCard: View {
    @EnvironmentObject var store: Store

    var body: some View {
        VStack(alignment: .leading, spacing: Space.m) {
            let d = store.live.daily
            if !d.isEmpty {
                SectionTitle(text: "Енергія сьогодні, кВт·год", symbol: "bolt.circle")
                HStack(spacing: Space.s) {
                    energy("Спожито", d["DailyConsumption"], Palette.blue, "house.fill")
                    energy("З мережі", d["DailyEnergyPurchased"], Palette.orange, "powerplug.fill")
                    energy("У батарею", d["DailyChargingEnergy"], Palette.green, "arrow.down.circle.fill")
                    energy("З батареї", d["DailyDischargingEnergy"], Palette.teal, "arrow.up.circle.fill")
                }
                if let pv = d["PVDailyPowerGenerationActive"] ?? d["DailyActiveProduction"], pv > 0.05 {
                    Label("Сонце сьогодні \(String(format: "%.1f", pv)) кВт·год", systemImage: "sun.max.fill")
                        .font(.caption).foregroundStyle(.secondary).symbolRenderingMode(.multicolor)
                }
            }
            SectionTitle(text: "Без світла", symbol: "chart.bar.fill")
            HStack(alignment: .top, spacing: Space.s) {
                if store.stats.isEmpty {
                    // loading: three quiet placeholder tiles
                    ForEach(["today", "yesterday", "week"], id: \.self) { k in
                        tile(PeriodStat(key: k, covered: 1, off: 3600, outages: 1, longest: 3600, vmin: 220, vavg: 225, vmax: 230))
                            .placeholder(true)
                    }
                } else {
                    ForEach(store.stats) { s in tile(s) }
                }
            }
            .fixedSize(horizontal: false, vertical: true)
            if let week = store.stats.first(where: { $0.key == "week" }), week.covered > 0 {
                let share = min(1, week.off / week.covered)
                VStack(alignment: .leading, spacing: 6) {
                    HStack {
                        Text("Світло було \(Int(((1 - share) * 100).rounded()))% часу за 7 днів")
                        Spacer()
                        if week.covered < 6 * 86400 {
                            Text("дані за \(Fmt.duration(week.covered))").foregroundStyle(.tertiary)
                        }
                    }
                    .font(.caption).foregroundStyle(.secondary)
                    GeometryReader { g in
                        ZStack(alignment: .leading) {
                            Capsule().fill(Palette.track)
                            Capsule().fill(Palette.on)
                                .frame(width: max(6, g.size.width * (1 - share)))
                        }
                    }
                    .frame(height: 6)
                }
                .padding(.top, 2)
            }
            BatteryHealthSection().padding(.top, Space.xs)
        }
        .card()
    }

    static let explain: [String: String] = [
        "Спожито": "Усе, що спожив будинок сьогодні (з мережі, батареї і сонця)",
        "З мережі": "Куплено з мережі сьогодні, разом із зарядом батареї",
        "У батарею": "Скільки енергії батарея прийняла сьогодні",
        "З батареї": "Скільки енергії батарея віддала будинку сьогодні",
    ]

    func energy(_ title: String, _ v: Double?, _ c: Color, _ symbol: String) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Image(systemName: symbol).font(.system(size: 11, weight: .semibold)).foregroundStyle(c)
                .help(Self.explain[title] ?? "")
                .accessibilityHidden(true)
            Text(v.map { String(format: $0 >= 100 ? "%.0f" : "%.1f", $0) } ?? "—")
                .font(Typo.number(17)).monospacedDigit().lineLimit(1).minimumScaleFactor(0.7)
                .contentTransition(.numericText(value: v ?? 0))
                .lineLimit(1).minimumScaleFactor(0.7)
            Text(title).font(Typo.micro).foregroundStyle(.secondary).lineLimit(1).minimumScaleFactor(0.8)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 10).padding(.vertical, Space.s)
        .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(Palette.card2))
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(title): \(v.map { String(format: "%.1f", $0) } ?? "невідомо") кіловат-годин")
    }

    func outagesWord(_ n: Int) -> String {
        let m10 = n % 10, m100 = n % 100
        if m10 == 1 && m100 != 11 { return "відключення" }
        if (2...4).contains(m10) && !(12...14).contains(m100) { return "відключення" }
        return "відключень"
    }

    func tile(_ s: PeriodStat) -> some View {
        let name = s.key == "today" ? "Сьогодні" : s.key == "yesterday" ? "Вчора" : "7 днів"
        return VStack(alignment: .leading, spacing: 3) {
            Text(name).font(.caption.weight(.semibold)).foregroundStyle(.secondary)
            if s.covered <= 0 {
                Text("—").font(Typo.tile).foregroundStyle(.tertiary)
                Text("немає даних").font(.caption2).foregroundStyle(.tertiary)
            } else {
                Text(s.off < 60 ? "0" : Fmt.shortDuration(s.off))
                    .font(Typo.tile).monospacedDigit()
                    .foregroundStyle(s.off < 60 ? Palette.on : Color.primary)
                    .contentTransition(.numericText())
                    .lineLimit(1).minimumScaleFactor(0.7)
                Group {
                    if s.outages > 0 {
                        Text("\(s.outages) \(outagesWord(s.outages))")
                        Text("найдовше \(Fmt.shortDuration(s.longest))")
                    } else {
                        Text("без відключень")
                    }
                    if let a = s.vavg {
                        Text("\(Int(s.vmin ?? a))–\(Int(s.vmax ?? a)) В")
                    }
                }
                .font(.caption2).foregroundStyle(.secondary).monospacedDigit().lineLimit(1)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .padding(Space.m)
        .background(RoundedRectangle(cornerRadius: Radius.inner + 2, style: .continuous).fill(Palette.card2))
        .accessibilityElement(children: .combine)
    }
}

// MARK: - Charge control

struct ChargeCard: View {
    @EnvironmentObject var store: Store

    var body: some View {
        let c = store.live.charge
        let modeColor: Color = c.paused ? .orange : c.mode == "on" ? .green : c.mode == "test" ? .orange : .secondary
        VStack(alignment: .leading, spacing: Space.m) {
            HStack {
                SectionTitle(text: "Керування зарядкою", symbol: "bolt.badge.automatic")
                Spacer()
                if c.paused { Pill(text: "ПАУЗА", color: modeColor) }
            }
            // mode switch: every change asks for confirmation first (Store.setChargeMode)
            SegmentBar(items: ["test", "on", "off"], selection: c.mode, title: Labels.chargeMode,
                       tint: { $0 == "on" ? Palette.on : $0 == "test" ? .orange : .gray }) { store.setChargeMode($0) }
                .disabled(store.busy != nil)
            if c.mode == "test" {
                Label("Бот вирішує, але нічого не змінює на інверторі", systemImage: "info.circle")
                    .font(.caption).foregroundStyle(.secondary)
            }
            ChargeLiveHeader()
            ChargePlanRow()
            HoldBanner()                                                       // F56 hold (ChargeNow.swift)
            SafetyBanner()                                                     // safeguards 2026-12-17 (Safety.swift)
            if store.live.charge.live { ChargeNowCard(); GridPresetChips() }   // ⚡ ChargeNow.swift
            if store.live.charge.live { PresetsCard() }                        // 🎛 Presets.swift
            // bands: voltage thresholds and the current each one allows; the band the grid voltage is in now is outlined
            let here = voltageBand(c)
            if let g = c.gridMode {
                GridModeRules(g: g)
            } else if let r = c.rules {
                ChargeRulesView(rules: r)
            } else {
            HStack(spacing: Space.xs) {
                ForEach(Array(c.bandList.enumerated()), id: \.offset) { i, b in
                    let lit = (c.amps ?? 0) >= b.amps   // the bot may use finer steps than bands: compare currents
                    let now = here == i
                    VStack(spacing: 2) {
                        Text("\(b.amps) А").font(.caption.weight(.semibold)).monospacedDigit()
                            .foregroundStyle(lit ? Palette.battery : .primary)
                        Text("від \(b.volts) В").font(Typo.micro).foregroundStyle(now ? Palette.voltage : .secondary).monospacedDigit()
                    }
                    .frame(maxWidth: .infinity).padding(.vertical, Space.s)
                    .background(RoundedRectangle(cornerRadius: Radius.chip, style: .continuous)
                        .fill(lit ? Palette.battery.opacity(0.18) : Palette.card2))
                    .overlay(RoundedRectangle(cornerRadius: Radius.chip, style: .continuous)
                        .strokeBorder(now ? Palette.voltage : lit ? Palette.battery.opacity(0.45) : Color.primary.opacity(0.05),
                                      lineWidth: now ? 1.5 : lit ? 1 : 0.5))
                    .overlay(alignment: .top) {
                        if now {
                            Image(systemName: "arrowtriangle.down.fill").font(.system(size: 7)).foregroundStyle(Palette.voltage)
                                .offset(y: -6).transition(.opacity)
                        }
                    }
                    .accessibilityElement(children: .combine)
                    .accessibilityAddTraits(lit || now ? .isSelected : [])
                }
            }
            .animation(.smooth(duration: 0.35), value: here)
            .animation(.smooth(duration: 0.35), value: c.level)
            }
            ChargeStatusRow()
            ChargeHourChart()
            ChargeReasonLine()
            ChargeLiveCaption()
            if c.paused {
                PausedLine(manualMode: c.mode == "test")
            }
            if c.mode == "on" && !c.paused || store.requestPending(Req.pause) {
                Button { store.pauseControl() } label: {
                    HStack(spacing: Space.s) {
                        if store.requestPending(Req.pause) { ProgressView().controlSize(.small) } else { Image(systemName: "pause.circle.fill") }
                        Text(store.requestPending(Req.pause) ? (store.requestLate(Req.pause) ? "Запит ще не дійшов до бота…" : "Бот стає на паузу…") : "Пауза")
                    }
                }
                .buttonStyle(TintedButtonStyle(color: .gray))
                .disabled(store.requestPending(Req.pause) || store.busy != nil)
                .help("Бот перестане керувати зарядкою і нічого не запише на інвертор")
            }
            if (c.mode == "on" || c.mode == "test") && !c.paused || store.rampResetPending {
                Button { store.resetRamp() } label: {
                    HStack(spacing: Space.s) {
                        if store.rampResetPending { ProgressView().controlSize(.small) } else { Image(systemName: "arrow.counterclockwise.circle.fill") }
                        Text(store.rampResetPending ? rampPendingText : "Почати зарядку з 5 А")
                    }
                }
                .buttonStyle(TintedButtonStyle(color: Palette.blue))
                .disabled(store.rampResetPending || store.busy != nil)
                .help("Бот скине поточний рівень і почне підйом заново з 5 А")
            }
            if c.mode == "on" || c.paused || c.backupAt != nil || store.restorePending {
                Button { store.restoreOriginals() } label: {
                    HStack(spacing: Space.s) {
                        if store.restorePending { ProgressView().controlSize(.small) } else { Image(systemName: "arrow.uturn.backward.circle.fill") }
                        Text(store.restorePending ? (store.requestLate(Req.restore) ? "Запит ще не дійшов до бота…" : "Бот записує ваші налаштування…")
                                                  : "Повернути мої налаштування")
                    }
                }
                .buttonStyle(.link)                       // quiet: rarely needed, it pauses auto charging
                .font(.caption)
                .padding(.top, Space.m)
                .disabled(store.restorePending || store.busy != nil)
                .help("Рідко потрібне: зупиняє авто-зарядку і записує на інвертор налаштування, збережені до реального режиму")
                if let at = c.backupAt {
                    Text("Початкові налаштування збережено \(Fmt.clock(at, tz: store.tz, now: store.now))"
                         + (c.backupAmps.map { " · \($0) А" } ?? "")
                         + (c.backupGridCharge.map { $0 ? " · заряд від мережі увімк." : " · заряд від мережі вимк." } ?? ""))
                        .font(.caption2).foregroundStyle(.secondary)
                }
            }
            HStack {
                if c.gridLimitKW > 0 {
                    Label("Ліміт з мережі \(Int(c.gridLimitKW)) кВт", systemImage: "gauge.with.dots.needle.67percent")
                }
                Spacer()
                if let a = c.lastAmps, let at = c.lastAt {
                    Text("Останнє: \(a) А о \(Fmt.clock(at, tz: store.tz, now: store.now))\(c.lastMode == "on" ? "" : " (тест)")")
                }
            }
            .font(.caption).foregroundStyle(.secondary).lineLimit(1)
        }
        .card()
    }
}

extension ChargeCard {
    /// Pending reset: say so plainly if the request has not reached the bot after a while.
    var rampPendingText: String {
        if store.requestLate(Req.rampReset) { return "Запит ще не дійшов до бота…" }
        return "Бот починає з 5 А…"
    }

    /// Index of the band the live grid voltage falls into; nil when the grid is off or below the first band.
    func voltageBand(_ c: ChargeStatus) -> Int? {
        guard store.live.grid == "on", let v = store.live.voltage else { return nil }
        let i = c.bandList.lastIndex { Double($0.volts) <= v }
        return i
    }
}

/// "оновлено 20:52:01 · 12 с тому", ticking every second while the panel is on screen.
struct ChargeLiveCaption: View {
    @EnvironmentObject var store: Store

    var body: some View {
        if let at = store.live.charge.extra.dataAt ?? store.live.written ?? store.live.collectedAt {
            Group {
                if store.panelVisible {
                    TimelineView(.periodic(from: .now, by: 1)) { ctx in line(at, ctx.date) }
                } else {
                    line(at, store.now)
                }
            }
            .font(.caption2).foregroundStyle(.tertiary).monospacedDigit()
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    func line(_ at: Date, _ now: Date) -> some View {
        let age = max(0, now.timeIntervalSince(at))
        let ago = age < 60 ? "\(Int(age)) с тому" : Fmt.duration(age) + " тому"
        return HStack(spacing: 4) {
            Circle().fill(age < 180 ? Palette.on : Palette.orange).frame(width: 5, height: 5)
            Text("оновлено \(Fmt.seconds(at, tz: store.tz)) · \(ago)"
                 + (store.live.charge.extra.dataAt == nil ? (store.live.collectedAt.map { " · заміри Deye \(Fmt.time($0, tz: store.tz))" } ?? "") : ""))
        }
    }
}

// MARK: - Footer

struct FooterView: View {
    @EnvironmentObject var store: Store

    var body: some View {
        VStack(spacing: Space.s) {
            if let w = warning {
                HStack(alignment: .center, spacing: Space.s) {
                    Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(Palette.orange).symbolRenderingMode(.hierarchical)
                    Text(w).font(.caption).lineLimit(3).fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 0)
                }
                .padding(Space.m)
                .background(RoundedRectangle(cornerRadius: Radius.inner + 2, style: .continuous).fill(Palette.orange.opacity(0.14)))
                .transition(.move(edge: .bottom).combined(with: .opacity))
            }
            if let a = store.live.airAlert, !a.isRed, !a.isYellow {
                AlertQuietRow(alert: a)
            }
            BotRow()
        }
        .animation(.easeInOut(duration: 0.25), value: warning)
    }

    var warning: String? {
        let l = store.live
        var parts: [String] = []
        if let p = store.setupProblem { return p }
        if store.cloud != nil {
            if store.botRunning == false { parts.append("Бот на сервері не працює" + (store.cloud?.problems.first.map { ": \($0)" } ?? "")) }
            if store.source == .direct, store.serverSilentSince == nil { parts.append("Немає свіжих даних із сервера: беру напряму з Deye") }
        } else if store.botRunning == false { parts.append("Бот не працює: дані беру напряму з Deye") }
        else if store.source == .direct { parts.append("Бот не оновлює дані: беру напряму з Deye") }
        if !l.online { parts.append("Інвертор не на зв'язку") }

        if let e = l.error, !e.isEmpty { parts.append("Deye: \(e)") }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }
}

/// Bot status, always visible: state and uptime, data age, and a restart button that works in any state.
struct BotRow: View {
    @EnvironmentObject var store: Store
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        let stopped = store.botRunning == false
        let dot: Color = stopped ? Palette.red : store.source == .bot && store.botRunning != nil ? Palette.green : Palette.orange
        HStack(spacing: Space.s) {
            ZStack {
                Circle().fill(dot.opacity(0.22)).frame(width: 14, height: 14)
                Circle().fill(dot).frame(width: 7, height: 7)
            }
            .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 1) {
                Text(status).font(.caption.weight(.semibold))
                    .foregroundStyle(stopped ? Palette.red : Color.primary)
                    .contentTransition(.interpolate)
                if let t = store.dataTime {
                    let ago = store.now.timeIntervalSince(t)
                    Text(Freshness.text(ago) + " · \(Fmt.time(t, tz: store.tz))")
                        .font(.caption2).foregroundStyle(Freshness.color(ago))
                        .accessibilityLabel(Freshness.spoken(ago))
                }
            }
            .monospacedDigit()
            Spacer(minLength: Space.s)
            Button { store.restartBot() } label: {
                Image(systemName: "arrow.clockwise.circle")
                    .rotationEffect(.degrees(store.restarting && !reduceMotion ? 360 : 0))
                    .animation(store.restarting && !reduceMotion ? .linear(duration: 0.9).repeatForever(autoreverses: false) : .default,
                               value: store.restarting)
            }
            .buttonStyle(IconButtonStyle())
            .disabled(store.restarting || store.busy != nil)
            .help(store.cloud != nil ? "Перезапустити синхронізацію з сервером" : "Перезапустити бота")
            .accessibilityLabel(store.restarting ? "Перезапуск…" : store.cloud != nil ? "Перезапустити синхронізацію" : "Перезапустити бота")
        }
        .padding(.leading, Space.m).padding(.trailing, Space.s).padding(.vertical, Space.s)
        .background(Capsule().fill(Palette.card))
        .animation(.easeInOut(duration: 0.25), value: store.botRunning)
        .accessibilityElement(children: .contain)
    }

    var status: String {
        if store.cloud != nil {
            if store.restarting { return "Перезапускаю синхронізацію…" }
            switch store.botRunning {
            case true?: return store.source == .bot ? "Бот на сервері працює" : "Бот на сервері: немає свіжих даних"
            case false?: return "Бот на сервері не працює"
            case nil: return "Бот на сервері · немає звісток"
            }
        }
        if store.restarting { return "Бот перезапускається…" }
        if store.botRunning == false { return "Бот зупинено" }
        var s = store.source == .bot ? "Бот працює" : "Бот не оновлює дані"
        if let since = store.botSince, store.botRunning == true {
            s += " · з \(Fmt.clock(since, tz: store.tz, now: store.now))"
        }
        return s
    }
}

// MARK: - Inverter settings page

struct SettingsPage: View {
    @EnvironmentObject var store: Store
    @Binding var page: PanelView.Page

    var body: some View {
        let s = store.settings
        VStack(alignment: .leading, spacing: Space.m) {
            ZStack {
                Text("Інвертор").font(.headline)
                    .onAppear { store.settingsPageOpened() }
                HStack {
                    BackButton(page: $page)
                    Spacer()
                    Button { Task { await store.readSettings(user: true) } } label: {
                        if store.settingsLoading { ProgressView().controlSize(.small) } else { Image(systemName: "arrow.clockwise") }
                    }
                    .buttonStyle(IconButtonStyle()).help("Прочитати з інвертора").accessibilityLabel("Прочитати з інвертора")
                    .disabled(store.settingsLoading)
                }
            }
            HStack(alignment: .top, spacing: Space.s) {
                Image(systemName: "lock.shield.fill").foregroundStyle(Palette.on).font(.callout).symbolRenderingMode(.hierarchical)
                Text("Кожна зміна спершу показує старе і нове значення і чекає на ваше підтвердження.")
                    .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            .padding(.horizontal, 4)
            VStack(spacing: 0) {
                menuRow("Режим", value: Labels.workMode(s.workMode), symbol: "gearshape.2.fill", tint: .gray) {
                    ForEach(Labels.workModes, id: \.self) { m in
                        Button(Labels.workMode(m)) {
                            guard m != s.workMode else { return }
                            store.change("Режим роботи", old: Labels.workMode(s.workMode), new: Labels.workMode(m), action: "work_mode", value: m)
                        }
                    }
                }
                RowDivider()
                menuRow("Пріоритет", value: Labels.pattern(s.energyPattern), symbol: "arrow.triangle.branch", tint: .indigo) {
                    ForEach(Labels.patterns, id: \.self) { p in
                        Button(Labels.pattern(p)) {
                            guard p != s.energyPattern else { return }
                            store.change("Пріоритет енергії", old: Labels.pattern(s.energyPattern), new: Labels.pattern(p), action: "energy_pattern", value: p)
                        }
                    }
                }
                RowDivider()
                numberRow("Макс. струм заряду", current: s.maxCharge, unit: "А", range: 0...240, action: "max_charge", symbol: "battery.100percent.bolt", tint: .green)
                RowDivider()
                numberRow("Макс. струм розряду", current: s.maxDischarge, unit: "А", range: 0...240, action: "max_discharge", symbol: "battery.25percent", tint: .teal)
                RowDivider()
                numberRow("Мін. заряд батареї", current: s.battLow, unit: "%", range: 5...60, action: "batt_low", symbol: "battery.0percent", tint: .red)
            }
            .card(padding: Space.xs)
            VStack(spacing: 0) {
                switchRow("Заряд від мережі", symbol: "powerplug.fill", action: "grid_charge", ramp: true, tint: .orange)
                RowDivider()
                numberRow("Струм заряду від мережі", current: nil, unit: "А", range: 0...240, action: "grid_charge_amps", symbol: "bolt.batteryblock.fill", ramp: true, tint: .orange)
                RowDivider()
                numberRow("Ліміт з мережі", current: nil, unit: "кВт", range: 0...20, action: "peak_kw", symbol: "gauge.with.dots.needle.67percent", note: "0 = вимкнути", tint: .blue)
                RowDivider()
                switchRow("Продаж сонячної енергії", symbol: "sun.max.fill", action: "solar_sell", tint: .yellow)
                RowDivider()
                switchRow("Розклад Time of Use", symbol: "calendar", action: "tou", tint: .pink, state: s.tou)
            }
            .card(padding: Space.xs)
            HStack {
                if let r = s.readAt {
                    Text("Прочитано з інвертора о \(Fmt.clock(r, tz: store.tz, now: store.now))")
                }
                if !s.errors.isEmpty {
                    Text("· не все прочитано: \(s.errors.first!)").lineLimit(1)
                }
            }
            .font(.caption2).foregroundStyle(.secondary)
            .padding(.horizontal, Space.xs)
        }
        .padding(Space.l)
    }

    func label(_ title: String, symbol: String, tint: Color) -> some View {
        HStack(spacing: 10) {
            ZStack {
                RoundedRectangle(cornerRadius: 6, style: .continuous).fill(tint.gradient)
                RoundedRectangle(cornerRadius: 6, style: .continuous)
                    .strokeBorder(LinearGradient(colors: [.white.opacity(0.4), .white.opacity(0)], startPoint: .top, endPoint: .bottom), lineWidth: 0.5)
                Image(systemName: symbol).font(.system(size: 11, weight: .semibold)).foregroundStyle(.white)
            }
            .frame(width: 22, height: 22)
            .accessibilityHidden(true)
            Text(title).lineLimit(1).fixedSize()
        }
    }

    func menuRow<Content: View>(_ title: String, value: String, symbol: String, tint: Color, @ViewBuilder content: () -> Content) -> some View {
        HStack(spacing: 8) {
            label(title, symbol: symbol, tint: tint)
            Spacer(minLength: 8)
            Menu { content() } label: { Text(value).lineLimit(1).truncationMode(.middle) }
                .menuStyle(.borderlessButton)
                .foregroundStyle(.secondary)
                .fixedSize()
        }
        .padding(.horizontal, Space.m).padding(.vertical, Space.s)
    }

    func numberRow(_ title: String, current: Int?, unit: String, range: ClosedRange<Double>, action: String, symbol: String,
                   ramp: Bool = false, note: String? = nil, tint: Color) -> some View {
        HStack(spacing: 8) {
            label(title, symbol: symbol, tint: tint)
            Spacer(minLength: 8)
            if let current { Text("\(current) \(unit)").foregroundStyle(.secondary).monospacedDigit() }
            Button("Змінити…") {
                let msg = "Нове значення, \(unit) (\(Int(range.lowerBound))–\(Int(range.upperBound)))" + (note.map { ". \($0)" } ?? "")
                guard let v = Dialogs.number(title: title, message: msg, current: current, range: range) else { return }
                let text = unit == "кВт" ? (v == 0 ? "вимкнено" : String(format: "%g кВт", v)) : "\(Int(v)) \(unit)"
                store.change(title, old: current.map { "\($0) \(unit)" } ?? "невідомо", new: text, action: action,
                             value: unit == "кВт" ? String(format: "%g", v) : "\(Int(v))", rampWarning: ramp)
            }
            .controlSize(.small)
        }
        .padding(.horizontal, Space.m).padding(.vertical, Space.s)
    }

    func switchRow(_ title: String, symbol: String, action: String, ramp: Bool = false, tint: Color, state: String? = nil) -> some View {
        HStack(spacing: 8) {
            label(title, symbol: symbol, tint: tint)
            Spacer(minLength: 8)
            if let state {
                Text(state == "on" ? "увімк." : state == "off" ? "вимк." : state).foregroundStyle(.secondary)
            }
            // one "Змінити" like the number rows; each choice still asks to confirm (Store.change)
            Menu("Змінити") {
                Button("Увімкнути…") { store.change(title, old: state ?? "невідомо", new: "увімкнено", action: action, value: "on", rampWarning: ramp) }
                Button("Вимкнути…") { store.change(title, old: state ?? "невідомо", new: "вимкнено", action: action, value: "off", rampWarning: ramp) }
            }
            .menuStyle(.button)
            .controlSize(.small)
            .fixedSize()
        }
        .padding(.horizontal, Space.m).padding(.vertical, Space.s)
    }
}

struct RowDivider: View {
    var body: some View { Divider().padding(.leading, 44) }
}

struct BackButton: View {
    @Binding var page: PanelView.Page
    var body: some View {
        Button { page = .main } label: { Image(systemName: "chevron.left") }
        .buttonStyle(IconButtonStyle())
        .help("Назад")
        .accessibilityLabel("Назад")
    }
}

// MARK: - All values page

struct ValuesPage: View {
    @EnvironmentObject var store: Store
    @Binding var page: PanelView.Page
    @State private var filter = ""

    var body: some View {
        VStack(alignment: .leading, spacing: Space.m) {
            ZStack {
                Text("Всі показники").font(.headline)
                HStack { BackButton(page: $page); Spacer() }
            }
            let shown = store.live.values.filter { filter.isEmpty || $0.key.localizedCaseInsensitiveContains(filter)
                || $0.value.localizedCaseInsensitiveContains(filter) }
            HStack(spacing: Space.s) {
                TextField("Пошук: назва або значення", text: $filter).textFieldStyle(.roundedBorder)
                Button("Скопіювати") {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(shown.map { "\($0.key): \($0.value)" }.joined(separator: "\n"), forType: .string)
                    store.show("Скопійовано: \(shown.count)", ok: true)
                }
                .controlSize(.small).disabled(shown.isEmpty)
                .help("Скопіювати показані показники")
            }
            if shown.isEmpty {
                Text(store.live.values.isEmpty ? "Показників ще немає: бот їх ще не прочитав" : "Нічого не знайдено")
                    .font(.callout).foregroundStyle(.secondary).frame(maxWidth: .infinity).padding(.vertical, Space.l)
            }
            ScrollView {
                LazyVStack(spacing: 0) {
                    ForEach(shown, id: \.key) { v in
                        HStack {
                            Text(v.key).font(.caption)
                            Spacer()
                            Text(v.value).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                                .textSelection(.enabled)
                        }
                        .padding(.vertical, Space.xs)
                        .contentShape(Rectangle())
                        .copyable("\(v.key): \(v.value)")
                        Divider()
                    }
                }
            }
            .frame(height: 520)
        }
        .padding(Space.l)
    }
}

// MARK: - Login item (launchd agent, same as the bot)

enum LoginItem {
    static let label = "com.deye-energy"
    static var plist: URL { URL(fileURLWithPath: NSHomeDirectory() + "/Library/LaunchAgents/\(label).plist") }
    static var enabled: Bool { FileManager.default.fileExists(atPath: plist.path) }

    static func set(_ on: Bool) {
        if on {
            guard let exe = Bundle.main.executablePath else { return }
            let dir = UserDefaults.standard.string(forKey: "botDir") ?? (NSHomeDirectory() + "/Developer/deye-grid-bot")
            let log = dir + "/deye-energy.log"
            let xml = """
            <?xml version="1.0" encoding="UTF-8"?>
            <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
            <plist version="1.0"><dict>
              <key>Label</key><string>\(label)</string>
              <key>ProgramArguments</key><array><string>\(exe)</string></array>
              <key>RunAtLoad</key><true/>
              <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
              <key>ThrottleInterval</key><integer>10</integer>
              <key>LimitLoadToSessionType</key><string>Aqua</string>
              <key>ProcessType</key><string>Interactive</string>
              <key>StandardOutPath</key><string>\(log)</string>
              <key>StandardErrorPath</key><string>\(log)</string>
            </dict></plist>
            """
            try? xml.write(to: plist, atomically: true, encoding: .utf8)
        } else {
            try? FileManager.default.removeItem(at: plist)
        }
    }
}

