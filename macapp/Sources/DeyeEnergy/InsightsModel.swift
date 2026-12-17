import Foundation

// Optional extras the bot adds to live.json. Every field may be missing (older bot): each parser
// returns nil / empty then, and the views hide themselves. Numbers go through num() like everything else.

private func str(_ any: Any?) -> String? {
    guard let s = any as? String else { return nil }
    let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
    return t.isEmpty ? nil : t
}

private func date(_ any: Any?) -> Date? {
    num(any).flatMap { $0 > 0 ? Date(timeIntervalSince1970: $0) : nil }
}

/// Live part of live.json "charge": what the ramp sees and why it did what it did.
struct ChargeExtras: Equatable, Sendable {
    struct Point: Equatable, Sendable, Identifiable {
        let t: Date
        let volts: Double?
        let amps: Double?
        let batteryW: Double?
        var limitKW: Double? = nil   // 5th value, grid-limit modes only (older rows have 4)
        var id: Double { t.timeIntervalSince1970 }
    }

    var voltage: Double?
    var chargeKW: Double?
    var dataAt: Date?
    var series: [Point] = []
    var nextVoltage: Double?
    var nextAmps: Double?
    var reasonText: String?
    var reasonAt: Date?
    var statusText: String?
    var suggested: BandSuggestion?
    var suggestedSettings: SettingsSuggestion?   // kind "settings": weekly grid-limit tuning
    var plan: ChargePlan?
    var check: ChargingCheck?    // grid on but the battery isn't charging: why (weak grid, over limit, BMS...)

    init() {}
    init(_ d: [String: Any]) {
        voltage = num(d["voltage"])
        chargeKW = num(d["charge_kw"])
        dataAt = date(d["data_at"])
        if let rows = d["series_1h"] as? [Any] {
            series = rows.suffix(400).compactMap { r in
                guard let a = r as? [Any], a.count >= 2, let t = date(a[0]) else { return nil }
                return Point(t: t, volts: num(a[1]), amps: a.count > 2 ? num(a[2]) : nil, batteryW: a.count > 3 ? num(a[3]) : nil,
                             limitKW: a.count > 4 ? num(a[4]).flatMap { $0 >= 0 && $0 < 100 ? $0 : nil } : nil)
            }
            .sorted { $0.t < $1.t }
        }
        if let n = d["next"] as? [String: Any] {
            nextVoltage = num(n["voltage"])
            nextAmps = num(n["amps"])
        }
        reasonText = str(d["reason_text"])
        reasonAt = date(d["reason_at"])
        statusText = str(d["status_text"])
        suggested = BandSuggestion(d["suggested"])
        suggestedSettings = SettingsSuggestion(d["suggested"])
        plan = ChargePlan(d["plan"])
        check = ChargingCheck(d["charging_check"])
    }
}

/// live.json charge.charging_check: the bot's verdict while the grid is on. Only the failing case is kept
/// ({ok: false, reason, text, soc}); a healthy charge ({ok: true, watts}) needs no card.
struct ChargingCheck: Equatable, Sendable {
    var reason: String      // weak_grid / over_limit / bms_limit / relay / frequency / not_charging
    var text: String
    var soc: Double?

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], (d["ok"] as? Bool) == false, let t = str(d["text"]) else { return nil }
        reason = str(d["reason"]) ?? "not_charging"
        text = t
        soc = num(d["soc"])
    }

    /// The BMS resting near full is normal: shown quietly, not as a warning.
    var isCalm: Bool { reason == "bms_limit" && (soc ?? 0) >= 90 }
}

/// What the bot is charging for: be full by `until` (from the schedule or learned outages).
struct ChargePlan: Equatable, Sendable {
    var until: Date?
    var source: String?
    var needKWh: Double?
    var needAmps: Double?
    var urgent = false
    var text: String

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], let t = str(d["text"]) else { return nil }
        text = t
        until = date(d["until"])
        source = str(d["source"])
        needKWh = num(d["need_kwh"])
        needAmps = num(d["need_amps"])
        urgent = (d["urgent"] as? Bool) ?? false
    }
}

/// The bot's proposal for new charge steps. Applied only after the user confirms.
struct BandSuggestion: Equatable, Sendable {
    var bands: String
    var holdMinutes: Double?
    var current: String?
    var currentHold: Double?
    var why: String?
    var createdAt: Date?
    var kind: String?           // "wartime" for the wartime preset
    var gapSeconds: Double?
    var isWartime: Bool { kind == "wartime" }

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], let b = d["bands"] as? String,
              !b.trimmingCharacters(in: .whitespaces).isEmpty else { return nil }
        bands = b   // kept exactly as sent: this is what goes into charge_bands.request
        holdMinutes = num(d["hold_minutes"])
        current = str(d["current"])
        currentHold = num(d["current_hold"])
        why = str(d["why"])
        createdAt = date(d["created_at"])
        kind = str(d["kind"])
        gapSeconds = num(d["gap_seconds"])
    }

    /// "154:20,159:35" -> [(154, 20), (159, 35)]
    static func parse(_ s: String?) -> [(volts: Int, amps: Int)] {
        (s ?? "").split(separator: ",").compactMap { part in
            let p = part.split(separator: ":")
            guard p.count == 2, let v = num(String(p[0]).trimmingCharacters(in: .whitespaces)),
                  let a = num(String(p[1]).trimmingCharacters(in: .whitespaces)) else { return nil }
            return (Int(v), Int(a))
        }
    }
}

struct Readiness: Equatable, Sendable {
    var hours: Double?
    var text: String
    var level: String       // good / ok / low
    var soc: Double?
    var usableKWh: Double?
    var stations: Int?
    var stationsKWh: Double?
    var basis: String?
    var houseOffSince: Date?    // the house is switched off on battery: only the inverter's idle draw
    var idleW: Double?
    var ifOnHours: Double?      // how long it would last with the house switched back on
    var houseOff: Bool { houseOffSince != nil }

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], let t = str(d["text"]) else { return nil }
        text = t
        basis = str(d["basis"])
        if let h = d["house_off"] as? [String: Any] {
            houseOffSince = date(h["since"])
            idleW = num(h["idle_w"])
        }
        ifOnHours = num(d["if_on_hours"])
        hours = num(d["hours"])
        level = (d["level"] as? String) ?? "ok"
        soc = num(d["soc"])
        usableKWh = num(d["usable_kwh"])
        stations = num(d["stations"]).map { Int($0) }
        stationsKWh = num(d["stations_kwh"])
    }
}

struct BatteryHealth: Equatable, Sendable {
    var status: String      // ok / watch / low
    var text: String?
    var capacityKWh: Double?
    var pctOfRated: Double?
    var trendPct: Double?
    var efficiencyPct: Double?
    var runs: Int?
    var ready: Bool
    var ratedKWh: Double?
    var fadePctYear: Double?
    var checked: Date?

    init?(_ any: Any?) {
        guard let d = any as? [String: Any] else { return nil }
        status = (d["status"] as? String) ?? "ok"
        text = str(d["text"])
        capacityKWh = num(d["capacity_kwh"])
        pctOfRated = num(d["pct_of_rated"])
        trendPct = num(d["trend_pct"])
        efficiencyPct = num(d["efficiency_pct"])
        runs = num(d["runs"]).map { Int($0) }
        ratedKWh = num(d["rated_kwh"])
        fadePctYear = num(d["fade_pct_year"])
        checked = date(d["checked"])
        ready = (d["ready"] as? Bool) ?? (capacityKWh != nil)
        if text == nil && capacityKWh == nil { return nil }
    }
}

struct ApplianceHint: Equatable, Sendable {
    var kind: String        // go / wait / neutral
    var text: String
    init?(_ any: Any?) {
        guard let d = any as? [String: Any], let t = str(d["text"]) else { return nil }
        text = t
        kind = (d["kind"] as? String) ?? "neutral"
    }
}

struct ScheduleAccuracy: Equatable, Sendable {
    var matchPct: Double?
    var startDelayMin: Double?
    var extraH: Double?
    var text: String?
    init?(_ any: Any?) {
        guard let d = any as? [String: Any] else { return nil }
        matchPct = num(d["match_pct"])
        startDelayMin = num(d["start_delay_min"])
        extraH = num(d["extra_h"])
        text = str(d["text"])
        if text == nil && matchPct == nil { return nil }
    }
}

struct MorningBrief: Equatable, Sendable {
    var title: String
    var lines: [String]
    var at: Date?
    init?(_ any: Any?) {
        guard let d = any as? [String: Any] else { return nil }
        lines = ((d["lines"] as? [Any]) ?? []).compactMap(str).prefix(8).map { $0 }
        title = str(d["title"]) ?? "Доброго ранку"
        at = date(d["at"])
        if lines.isEmpty { return nil }
    }
}

/// Time to 100 % while charging. From the bot (eta_full) when it sends one; otherwise a rough
/// estimate here from SOC, capacity and charging power (estimated = true, shown with "≈").
struct ChargeETA: Equatable, Sendable {
    var seconds: Double
    var at: Date
    var watts: Double?
    var short: String?
    var fastSeconds: Double?
    var fastAmps: Int?
    var estimated = false

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], let s = num(d["seconds"]), s > 0, s < 7 * 86400 else { return nil }
        seconds = s
        at = num(d["at"]).map { Date(timeIntervalSince1970: $0) } ?? Date().addingTimeInterval(s)
        watts = num(d["watts"])
        short = str(d["short"])
        fastSeconds = num(d["fast_seconds"]).flatMap { $0 > 0 && $0 < s ? $0 : nil }
        fastAmps = num(d["fast_amps"]).map { Int($0) }
    }

    /// Same model as the bot: full speed to 95 %, the last 5 % at about half.
    init?(soc: Double, kwh: Double, watts: Double, now: Date = Date()) {
        guard soc < 99, kwh > 0.5, watts > 30 else { return nil }
        let bulk = kwh * max(0, 95 - soc) / 100, tail = kwh * (100 - max(soc, 95)) / 100
        let s = (bulk + tail / 0.5) * 1000 / watts * 3600
        guard s > 0, s < 7 * 86400 else { return nil }
        seconds = s
        at = now.addingTimeInterval(s)
        self.watts = watts
        estimated = true
    }

    var duration: String { short ?? Fmt.duration(seconds) }
}

/// Top-level extras of live.json, grouped so Live stays small.
struct Insights: Equatable, Sendable {
    var readiness: Readiness?
    var health: BatteryHealth?
    var hint: ApplianceHint?
    var accuracy: ScheduleAccuracy?
    var brief: MorningBrief?

    init() {}
    init(_ d: [String: Any]) {
        readiness = Readiness(d["readiness"])
        health = BatteryHealth(d["battery_health"])
        hint = ApplianceHint(d["appliance_hint"])
        accuracy = ScheduleAccuracy(d["schedule_accuracy"])
        brief = MorningBrief(d["morning_brief"])
    }
}

/// The bot runs on a server; cloud/mirror.py (launchd com.deye-cloud-mirror) keeps live.json etc. in sync
/// and writes cloud-health.json every ~2 min.
struct CloudStatus: Equatable, Sendable {
    static let mirrorLabel = "com.deye-cloud-mirror"

    /// Cloud setup: the mirror agent is installed and the local bot agent is not.
    static var isCloudSetup: Bool {
        let la = NSHomeDirectory() + "/Library/LaunchAgents/"
        let fm = FileManager.default
        return fm.fileExists(atPath: la + mirrorLabel + ".plist") && !fm.fileExists(atPath: la + "com.deye-grid-bot.plist")
    }

    var checked: Date?
    var service: String?
    var ok: Bool?
    var problems: [String] = []
    var lastRestart: Date?
    var readable = false

    /// Server bot looks healthy and the report is recent (health runs every 2 min; allow a few misses).
    var botOK: Bool? {
        guard readable, let checked else { return nil }
        if Date().timeIntervalSince(checked) > 15 * 60 { return nil }   // no news: unknown, not "stopped"
        return service == "active" && ok != false
    }

    static func read(_ url: URL) -> CloudStatus {
        var c = CloudStatus()
        guard let data = try? Data(contentsOf: url, options: .mappedIfSafe), data.count < 1_000_000,
              let d = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return c }
        c.readable = true
        c.checked = num(d["checked"]).map { Date(timeIntervalSince1970: $0) }
        c.service = d["service"] as? String
        c.ok = d["ok"] as? Bool
        c.problems = ((d["problems"] as? [Any]) ?? []).compactMap { $0 as? String }.prefix(3).map { $0 }
        c.lastRestart = num(d["last_restart"]).map { Date(timeIntervalSince1970: $0) }
        return c
    }
}

/// live.json soc_forecast: {"min","empty_at","full_at","assumed_off","points":[[ts, soc %, grid on 1/0]]} —
/// the same 24 h forecast the Mini App draws. The widget never computes its own.
struct SocForecast: Equatable, Sendable {
    struct Point: Equatable, Sendable { let t: Date; let soc: Double; let gridOn: Bool }
    var points: [Point]
    var min: Double?
    var emptyAt: Date?
    var fullAt: Date?
    var assumedOff: Bool

    init?(_ any: Any?) {
        guard let d = any as? [String: Any] else { return nil }
        points = ((d["points"] as? [Any]) ?? []).compactMap { x in
            guard let r = x as? [Any], r.count >= 2, let t = num(r[0]), let s = num(r[1]) else { return nil }
            return Point(t: Date(timeIntervalSince1970: t), soc: Swift.max(0, Swift.min(100, s)),
                         gridOn: r.count < 3 || (num(r[2]) ?? 1) != 0)
        }.sorted { $0.t < $1.t }
        guard points.count >= 2 else { return nil }
        min = num(d["min"])
        emptyAt = date(d["empty_at"])
        fullAt = date(d["full_at"])
        assumedOff = (d["assumed_off"] as? Bool) ?? false
    }

    /// Forecast SOC at a moment (linear between points), nil outside the window.
    func soc(at t: Date) -> Double? {
        guard let a = points.last(where: { $0.t <= t }), let b = points.first(where: { $0.t >= t }) else { return nil }
        let span = b.t.timeIntervalSince(a.t)
        return span <= 0 ? a.soc : a.soc + (b.soc - a.soc) * t.timeIntervalSince(a.t) / span
    }
}

/// live.json battery_week: {at, verdict "ok"|"watch", tips [deep|cold|hot|capacity], text, health {...},
/// week {...}, prev {...}}. Any field may be null: the view hides what is missing.
struct BatteryWeekReport: Equatable, Sendable {
    struct Stats: Equatable, Sendable {
        var outKWh, inKWh, cycles, minSoc, lowHours, fullHours, deep, tempMin, tempMax: Double?
        var minSocAt: Date?
        init?(_ any: Any?) {
            guard let d = any as? [String: Any] else { return nil }
            outKWh = num(d["out_kwh"]); inKWh = num(d["in_kwh"]); cycles = num(d["cycles"])
            minSoc = num(d["min_soc"]); minSocAt = date(d["min_soc_at"])
            lowHours = num(d["low_hours"]); fullHours = num(d["full_hours"]); deep = num(d["deep"])
            tempMin = num(d["temp_min"]); tempMax = num(d["temp_max"])
        }
    }
    var at: Date?
    var verdict: String?
    var tips: [String]
    var text: String?
    var health: BatteryHealth?
    var week: Stats?
    var prev: Stats?

    init?(_ any: Any?) {
        guard let d = any as? [String: Any] else { return nil }
        at = date(d["at"])
        verdict = str(d["verdict"])
        tips = ((d["tips"] as? [Any]) ?? []).compactMap(str).prefix(6).map { $0 }
        text = str(d["text"])
        health = BatteryHealth(d["health"])
        week = Stats(d["week"])
        prev = Stats(d["prev"])
        if text == nil && week == nil && health == nil { return nil }
    }
}
