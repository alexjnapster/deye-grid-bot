import SwiftUI

// Charging safeguards (owner 2026-12-17): live.json "safety". The bot raises the charge current by 5 A at most,
// only after a stable hold (no reading under HOLD_MIN_VOLTS, relay closed); every off-grid event goes back to 5 A;
// grid peak shaving only in the owner's safe mode after a watched test. This file only shows it and sends requests.

/// live.json "safety": {steps, step_wait, standby, near_shutdown, outside_change, drift, restore_climb, peak_safe, rules}.
struct SafetyState: Equatable, Sendable {
    var amps: Int?
    var holdS: Int = 0
    var minVolts: Double = 158
    var nextStepIn: Int?
    var stableS: Int?
    var lastProblem: String?
    var waitWhy: String?
    var standbyV: Double?
    var standbySince: Date?
    var nearShutdownSoc: Double?
    var nearShutdownMin: Int?
    var nearShutdownLoadW: Double?
    var outsideChanges: [String] = []
    var outsideAt: Date?
    var driftCount: Int = 0
    var climbTargets: [String: Int] = [:]
    var peakEnabled = false
    var peakOn = false
    var peakTested = false
    var peakWhyNot: String?
    var downA: Int = 10

    init?(_ any: Any?) {
        guard let d = any as? [String: Any] else { return nil }
        let s = d["steps"] as? [String: Any] ?? [:]
        amps = num(s["amps"]).map { Int($0) }
        holdS = Int(num(s["hold_s"]) ?? 0)
        minVolts = num(s["min_volts"]) ?? 158
        nextStepIn = num(s["next_step_in_s"]).map { Int($0) }
        stableS = num(s["stable_s"]).map { Int($0) }
        lastProblem = s["last_problem"] as? String
        waitWhy = (d["step_wait"] as? [String: Any])?["why"] as? String
        if let sb = d["standby"] as? [String: Any] {
            standbyV = num(sb["v"])
            standbySince = num(sb["since"]).map { Date(timeIntervalSince1970: $0) }
        }
        if let ns = d["near_shutdown"] as? [String: Any] {
            nearShutdownSoc = num(ns["soc"])
            nearShutdownMin = num(ns["minutes"]).map { Int($0) }
            nearShutdownLoadW = num(ns["load_w"])
        }
        if let oc = d["outside_change"] as? [String: Any] {
            outsideAt = num(oc["at"]).map { Date(timeIntervalSince1970: $0) }
            outsideChanges = ((oc["changes"] as? [[String: Any]]) ?? []).prefix(6).map {
                "\($0["key"] as? String ?? "?"): \($0["old"].map { "\($0)" } ?? "?") → \($0["new"].map { "\($0)" } ?? "?")"
            }
        }
        driftCount = ((d["drift"] as? [String: Any])?["drift"] as? [Any])?.count ?? 0
        if let c = d["restore_climb"] as? [String: Any], let t = c["targets"] as? [String: Any] {
            climbTargets = t.compactMapValues { num($0).map { Int($0) } }
        }
        if let p = d["peak_safe"] as? [String: Any] {
            peakEnabled = (p["enabled"] as? Bool) ?? false
            peakOn = (p["on"] as? Bool) ?? false
            peakTested = (p["tested"] as? Bool) ?? false
            peakWhyNot = p["why_not"] as? String
        }
        downA = Int(num((d["rules"] as? [String: Any])?["down_a"]) ?? 10)
    }
}

extension Req {
    static let peakTest = "peak_test.request"
}

extension Store {
    /// Safe peak shaving: start the one watched test (the bot turns it on only while the conditions hold).
    func startPeakTest() {
        guard busy == nil, !requestPending(Req.peakTest) else { return }
        if sendRequest(Req.peakTest, json: ["source": "widget", "requested_at": Date().timeIntervalSince1970]) {
            syncRequests()
            show("Запит надіслано: тест безпечного peak shaving під наглядом бота", ok: true)
        }
    }
}

/// Alerts first (standby with the grid present, near shutdown, outside change), then the step line.
struct SafetyBanner: View {
    @EnvironmentObject var store: Store

    var body: some View {
        if let s = store.live.ext.safety {
            VStack(alignment: .leading, spacing: Space.s) {
                if let v = s.standbyV {
                    row("pause.circle.fill", Palette.orange,
                        "Інвертор в очікуванні, хоча мережа є: \(Int(v)) В"
                        + (s.standbySince.map { " · з \($0.formatted(date: .omitted, time: .shortened))" } ?? ""),
                        "Реле мережі розімкнене, з мережі 0 Вт. Причину інвертор не повідомляє")
                }
                if let soc = s.nearShutdownSoc {
                    row("battery.25", Palette.red,
                        "Батарея майже на межі: \(Int(soc))%" + (s.nearShutdownMin.map { " · ≈ \($0) хв" } ?? ""),
                        s.nearShutdownLoadW.map { String(format: "Споживання %.2f кВт. Вимкніть зайве", $0 / 1000) } ?? "")
                }
                if !s.outsideChanges.isEmpty {
                    row("exclamationmark.triangle.fill", Palette.orange,
                        "Налаштування змінили не через бота", s.outsideChanges.joined(separator: "\n"))
                }
                if !s.climbTargets.isEmpty {
                    row("arrow.up.forward.circle", Palette.blue,
                        "Повернення налаштувань кроками по 5 А", s.climbTargets.map { "\($0.key) → \($0.value) А" }
                            .sorted().joined(separator: ", "))
                }
                HStack(spacing: Space.s) {
                    Image(systemName: "stairs").foregroundStyle(.secondary).accessibilityHidden(true)
                    Text(stepLine(s)).font(.caption).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if s.peakEnabled && !s.peakTested {
                    Button { store.startPeakTest() } label: {
                        Label("Тест безпечного peak shaving", systemImage: "gauge.with.dots.needle.33percent")
                    }
                    .buttonStyle(.bordered).controlSize(.small).disabled(store.busy != nil)
                }
            }
        }
    }

    private func stepLine(_ s: SafetyState) -> String {
        var t = "Кроки +5 А після стабільних \(max(1, s.holdS / 60)) хв (не нижче \(Int(s.minVolts)) В); нижче — −\(s.downA) А"
        if let a = s.amps { t += " · зараз \(a) А" }
        if let n = s.nextStepIn, n > 0 { t += " · наступний крок через \(n / 60):\(String(format: "%02d", n % 60))" }
        if let p = s.lastProblem { t += " · остання проблема: \(p)" }
        return t
    }

    @ViewBuilder private func row(_ icon: String, _ tint: Color, _ title: String, _ sub: String) -> some View {
        HStack(alignment: .top, spacing: Space.s) {
            Image(systemName: icon).foregroundStyle(tint).accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.callout.weight(.medium)).fixedSize(horizontal: false, vertical: true)
                if !sub.isEmpty {
                    Text(sub).font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer(minLength: 0)
        }
        .padding(Space.m)
        .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(tint.opacity(0.12)))
        .accessibilityElement(children: .combine)
    }
}
