import SwiftUI

/// Yellow level: a possible threat, not a declared alert. Really yellow (#FFD60A) with dark text in both
/// appearances, 🟡 instead of the siren, no pulse, no sound, and never the word «тривога» in its title.
struct YellowBanner: View {
    @EnvironmentObject var store: Store
    let alert: AirAlert
    static let fill = Color(red: 1.0, green: 0.839, blue: 0.039)   // systemYellow, dark appearance (#FFD60A)
    static let ink = Color.black.opacity(0.85)

    var title: String { Self.title(warnText: alert.warnText, place: alert.warn?.place ?? "") }

    static let defaultTitle = "Жовтий рівень: можлива загроза"

    /// The bot's warn_text without the 🟡 and without its second line (the threats, shown as chips);
    /// falls back to the plain title if the text would ever say «тривога».
    static func title(warnText: String?, place: String) -> String {
        var t = (warnText ?? "").split(separator: "\n", omittingEmptySubsequences: true).first.map(String.init) ?? ""
        if t.hasPrefix("🟡") { t = String(t.dropFirst()) }
        t = t.trimmingCharacters(in: .whitespaces)
        if t.isEmpty || t.lowercased().contains("тривог") {
            t = defaultTitle + (place.isEmpty ? "" : " · \(place)")
        }
        return t
    }

    var chips: [AirAlert.ThreatItem] {
        if !alert.threatItems.isEmpty { return alert.threatItems }
        return (alert.warn?.threats ?? []).map { AirAlert.ThreatItem(text: $0, level: "yellow") }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: Space.s) {
            HStack(alignment: .firstTextBaseline, spacing: Space.s) {
                Text("🟡").font(.system(size: 15)).accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 2) {
                    Text(title).font(.callout.weight(.semibold))
                        .fixedSize(horizontal: false, vertical: true)
                    if let s = alert.warn?.since {
                        Text("з \(Fmt.clock(s, tz: store.tz, now: store.now)) · \(Fmt.duration(store.now.timeIntervalSince(s)))")
                            .font(.caption.weight(.medium)).monospacedDigit().opacity(0.75)
                    }
                }
                Spacer(minLength: 0)
            }
            if !chips.isEmpty {
                ChipFlow(spacing: 6) {
                    ForEach(chips, id: \.self) { t in ThreatChip(item: t, onRed: false) }
                }
            }
            if alert.areas.count > 1 { AreaList(areas: alert.areas, onColor: Self.ink) }
            if let h = alert.historyText {
                Text(h).font(.caption2.weight(.medium)).monospacedDigit().opacity(0.7)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .foregroundStyle(Self.ink)
        .padding(Space.m)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: Radius.card, style: .continuous).fill(Self.fill))
        .accessibilityElement(children: .combine)
        .accessibilityLabel("Жовтий рівень, можлива загроза. " + title)
    }
}

extension AirAlert.ThreatItem {
    init(text: String, level: String?) {
        self.text = text; self.level = level; self.type = ""; self.since = nil
    }
}

/// A threat chip: red-level ones red, yellow-level ones yellow; readable on the red banner, the yellow one, or a card.
struct ThreatChip: View {
    let item: AirAlert.ThreatItem
    let onRed: Bool

    var body: some View {
        let red = item.level == "red"
        HStack(spacing: 5) {
            Circle().fill(red ? Palette.red : YellowBanner.fill)
                .overlay(Circle().strokeBorder(onRed ? Color.white.opacity(0.9) : Color.black.opacity(0.25), lineWidth: 1))
                .frame(width: 8, height: 8)
            Text(item.text).font(.caption.weight(.semibold))
        }
        .foregroundStyle(onRed ? Color.white : YellowBanner.ink)
        .padding(.horizontal, 9).padding(.vertical, 4)
        .background(Capsule().fill(onRed ? Color.white.opacity(red ? 0.22 : 0.12)
                                         : (red ? Palette.red.opacity(0.2) : Color.black.opacity(0.07))))
        .accessibilityLabel(item.text + (red ? ", червоний рівень" : ", жовтий рівень"))
    }
}

/// The alert's areas, one line each: "🔴 Дніпропетровська область · з 12:20".
struct AreaList: View {
    @EnvironmentObject var store: Store
    let areas: [AirAlert.Area]
    let onColor: Color

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            ForEach(areas, id: \.self) { a in
                HStack(spacing: 6) {
                    Circle().fill(a.level == "red" ? Palette.red : a.level == "yellow" ? YellowBanner.fill : Color.gray)
                        .overlay(Circle().strokeBorder(onColor.opacity(0.5), lineWidth: 0.5))
                        .frame(width: 7, height: 7)
                    Text(a.title).lineLimit(1)
                    if let s = a.since {
                        Text("з \(Fmt.time(s, tz: store.tz))").monospacedDigit().opacity(0.7)
                    }
                    Spacer(minLength: 0)
                }
                .font(.caption)
                .foregroundStyle(onColor)
            }
        }
    }
}
