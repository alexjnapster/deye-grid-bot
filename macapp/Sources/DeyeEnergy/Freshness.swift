import SwiftUI

/// One freshness treatment everywhere: "дані щойно" / "дані N хв тому", grey under 10 min,
/// amber from 10, red from 30. And a plain "no connection to the server since …" when the cloud mirror is down.
enum Freshness {
    static func text(_ age: TimeInterval) -> String {
        let m = Int(max(0, age) / 60)
        if m < 1 { return "дані щойно" }
        if m < 60 { return "дані \(m) хв тому" }
        let h = m / 60
        if h < 48 { return "дані \(h) год \(m % 60 == 0 ? "" : "\(m % 60) хв ")тому".replacingOccurrences(of: "  ", with: " ") }
        return "дані \(h / 24) дн тому"
    }

    static func color(_ age: TimeInterval) -> Color {
        age >= 30 * 60 ? Palette.red : age >= 10 * 60 ? Palette.orange : .secondary
    }

    /// Over this, numbers are never shown as if live: dimmed, motion stopped.
    static let oldAfter: TimeInterval = 30 * 60
    static func isOld(_ age: TimeInterval?) -> Bool { (age ?? 0) >= oldAfter }

    static func spoken(_ age: TimeInterval) -> String {
        let m = Int(max(0, age) / 60)
        return m < 1 ? "Дані щойно оновлені" : "Дані оновлено \(m) хвилин тому"
    }
}

extension Store {
    /// When the numbers on screen were measured.
    var dataTime: Date? {
        source == .direct ? (live.collectedAt ?? live.written) : (live.collectedAt ?? live.written)
    }
    var dataAge: TimeInterval? { dataTime.map { max(0, now.timeIntervalSince($0)) } }
    /// Over 30 min old: cards dim their numbers; the freshness label itself stays at full strength.
    var dataIsOld: Bool { Freshness.isOld(dataAge) }

    /// Cloud setup only: the last moment we heard from the server, when that was over 10 minutes ago
    /// (cloud-health.json not refreshed by the mirror and live.json not rewritten).
    var serverSilentSince: Date? {
        guard let c = cloud else { return nil }
        // the mirror's health file is the heartbeat; live.json counts only while it is the bot's own (not a direct read)
        let heard = [c.checked, source == .bot ? live.written : nil].compactMap { $0 }.max()
        guard let h = heard else { return nil }
        return now.timeIntervalSince(h) > 600 ? h : nil
    }
}

/// "дані 12 хв тому" in the shared colours; hidden while fresh unless `always`.
struct FreshnessLabel: View {
    @EnvironmentObject var store: Store
    var always = false

    var body: some View {
        if let age = store.dataAge, always || age >= 120 {
            Text(Freshness.text(age))
                .font(.caption2.weight(age >= 600 ? .semibold : .regular)).monospacedDigit()
                .foregroundStyle(Freshness.color(age))
                .accessibilityLabel(Freshness.spoken(age))
        }
    }
}

/// The plain server-down line for the hero: "Немає зв'язку з сервером з 14:02".
struct ServerSilentLine: View {
    @EnvironmentObject var store: Store

    var body: some View {
        if let since = store.serverSilentSince {
            let age = store.now.timeIntervalSince(since)
            let direct = store.source == .direct && store.live.error == nil && store.live.hasNumbers
            Label {
                Text("Немає зв'язку з сервером з \(Fmt.clock(since, tz: store.tz, now: store.now))"
                     + (direct ? " · показую напряму з Deye" : ""))
                    .fixedSize(horizontal: false, vertical: true)
            } icon: {
                Image(systemName: "icloud.slash")
            }
            .font(.caption.weight(.semibold))
            .foregroundStyle(direct ? Palette.orange : Freshness.color(max(age, 600)))
        }
    }
}

/// VoiceOver chart summaries (Audio Graphs): time on X, one or two number series on Y.
struct TimeSeriesDescriptor: AXChartDescriptorRepresentable {
    struct Series { let name: String; let unit: String; let range: ClosedRange<Double>; let points: [(Date, Double)] }
    let title: String
    let summary: String
    let tz: TimeZone
    let series: [Series]

    func makeChartDescriptor() -> AXChartDescriptor {
        let all = series.flatMap { $0.points.map(\.0) }
        let lo = all.min() ?? Date(), hi = max(all.max() ?? Date(), lo.addingTimeInterval(60))
        let x = AXNumericDataAxisDescriptor(title: "Час", range: lo.timeIntervalSince1970...hi.timeIntervalSince1970,
                                            gridlinePositions: []) { Fmt.time(Date(timeIntervalSince1970: $0), tz: tz) }
        let first = series.first
        let y = AXNumericDataAxisDescriptor(title: first.map { "\($0.name), \($0.unit)" } ?? "",
                                            range: first?.range ?? 0...100, gridlinePositions: []) { v in
            "\(Int(v.rounded())) \(first?.unit ?? "")"
        }
        let data = series.map { s in
            AXDataSeriesDescriptor(name: s.name, isContinuous: true,
                                   dataPoints: s.points.map { AXDataPoint(x: $0.0.timeIntervalSince1970, y: $0.1) })
        }
        return AXChartDescriptor(title: title, summary: summary, xAxis: x, yAxis: y, additionalAxes: [], series: data)
    }
}

/// Right-click «Скопіювати»: puts the text on the clipboard with a calm "Скопійовано" toast.
struct Copyable: ViewModifier {
    @EnvironmentObject var store: Store
    let text: String
    var title = "Скопіювати"
    func body(content: Content) -> some View {
        content.contextMenu {
            Button(title) {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(text, forType: .string)
                store.show("Скопійовано", ok: true)
            }
        }
    }
}

extension View {
    func copyable(_ text: String, title: String = "Скопіювати") -> some View { modifier(Copyable(text: text, title: title)) }
}

extension Fmt {
    /// Minutes after midnight → "15:00" (1440 → "24:00").
    static func hm(_ m: Int) -> String { String(format: "%02d:%02d", m / 60, m % 60) }
}

extension AirAlert {
    /// «Дані тривог застарілі · 7 хв» when the last check is older than 3 min, else nil.
    var staleNote: String? {
        guard let c = checked else { return "Дані тривог ще не отримано" }
        let age = Date().timeIntervalSince(c)
        return age > 180 ? "Дані тривог застарілі · \(max(1, Int(age / 60))) хв" : nil
    }

    /// One copyable line: "Повітряна тривога · Дніпропетровська область · з 12:20 · ударні дрони".
    var spokenSummary: String {
        var p = [kindText]
        if !place.isEmpty { p.append(place) }
        if let s = since {
            let f = DateFormatter(); f.dateFormat = "HH:mm"; f.timeZone = TimeZone(identifier: "Europe/Kyiv")
            p.append("з " + f.string(from: s))
        }
        if !threats.isEmpty { p.append(threats.joined(separator: ", ")) }
        return p.joined(separator: " · ")
    }
}
