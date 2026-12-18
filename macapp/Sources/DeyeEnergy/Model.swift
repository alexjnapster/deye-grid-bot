import AppKit
import Foundation
import OSLog
import UserNotifications
import SwiftUI

// MARK: - Values from the bot's files

/// Every number read from the bot's files goes through here. NaN, infinity and absurd values are
/// dropped or clamped, so no later Int(...) conversion can trap on bad data.
func num(_ any: Any?) -> Double? {
    let d: Double?
    switch any {
    case let n as NSNumber: d = n.doubleValue
    case let s as String: d = Double(s.trimmingCharacters(in: .whitespaces))
    default: d = nil
    }
    guard let d, d.isFinite else { return nil }
    return min(max(d, -1e12), 1e12)
}

struct ChargeStatus: Sendable {
    var mode = "off"
    var level: Int?
    var levels: Int?
    var amps: Int?
    var bands = ""
    var maxAmps = 0
    var rules: ChargeRules?     // the rule in force (bands are not used while it is set)
    var gridMode: GridMode?     // CHARGE_STRATEGY grid_limit / grid_dry: only the grid limit moves
    var gridLimitKW = 0.0
    var holdMinutes = 10.0
    var lastAmps: Int?
    var lastVoltage: Double?
    var lastAt: Date?
    var lastMode: String?
    var changedAt: Date?        // when the bot last moved a level
    var extra = ChargeExtras()  // live view of the ramp (optional fields)
    var live = false
    var paused = false
    var confirmed = false
    var backupAt: Date?
    var backupGridCharge: Bool?
    var backupAmps: Int?

    init() {}
    init(_ d: [String: Any]) {
        mode = d["mode"] as? String ?? "off"
        level = num(d["level"]).map { Int($0) }
        levels = num(d["levels"]).map { Int($0) }
        amps = num(d["amps"]).map { Int($0) }
        bands = d["bands"] as? String ?? ""
        maxAmps = Int(num(d["max_amps"]) ?? 0)
        gridLimitKW = num(d["grid_limit_kw"]) ?? 0
        holdMinutes = num(d["hold_minutes"]) ?? 10
        extra = ChargeExtras(d)
        rules = ChargeRules(d["rules"])
        gridMode = GridMode(d["grid_mode"])
        changedAt = num(d["changed_at"]).flatMap { $0 > 0 ? Date(timeIntervalSince1970: $0) : nil }
        live = d["live"] as? Bool ?? false
        paused = d["paused"] as? Bool ?? false
        confirmed = d["confirmed"] as? Bool ?? false
        if let b = d["backup"] as? [String: Any] {
            backupAt = num(b["saved_at"]).map { Date(timeIntervalSince1970: $0) }
            backupGridCharge = b["grid_charge_on"] as? Bool
            backupAmps = num(b["grid_charge_amps"]).map { Int($0) }
        }
        if let last = d["last"] as? [String: Any] {
            lastAmps = num(last["amps"]).map { Int($0) }
            lastVoltage = num(last["voltage"])
            lastAt = num(last["at"]).map { Date(timeIntervalSince1970: $0) }
            lastMode = last["mode"] as? String
        }
    }

    /// "145:20,160:40" -> [(145, 20), (160, 40)]
    var bandList: [(volts: Int, amps: Int)] {
        bands.split(separator: ",").compactMap { part in
            let p = part.split(separator: ":")
            guard p.count == 2, let v = num(String(p[0])), let a = num(String(p[1])) else { return nil }
            return (Int(v), min(Int(a), maxAmps > 0 ? maxAmps : Int(a)))
        }
    }
}

/// Optional air-raid alert for the user's area, written by the bot into live.json ("air_alert").
/// Absent when the feature is off.
struct AirAlert: Equatable, Sendable {
    var active = false
    var since: Date?
    var place = ""
    var level: String?          // "red" / "yellow" / nil
    var checked: Date?
    var error: String?
    var kindText = "Повітряна тривога"
    var threats: [String] = []  // ready-to-show labels
    var threatSource: String?   // "neptun" when the reason comes from an unofficial channel
    var threatCredit: String?   // must be shown next to the reason whenever set
    var nearby: [Track] = []    // up to 3 nearby tracks
    // yellow level and detail (newer bots; all optional)
    var warn: Warn?
    var warnText: String?
    var areas: [Area] = []
    var threatItems: [ThreatItem] = []
    var historyText: String?

    /// A declared (red) alert: `active` is true only for red; older bots send no level.
    var isRed: Bool { active || level == "red" }
    /// Yellow: a possible threat, never a declared alert.
    var isYellow: Bool { !isRed && level == "yellow" }

    struct Warn: Equatable, Sendable {
        var place = ""
        var since: Date?
        var kinds: [String] = []
        var threats: [String] = []
        init?(_ any: Any?) {
            guard let d = any as? [String: Any] else { return nil }
            place = d["place"] as? String ?? ""
            since = num(d["since"]).map { Date(timeIntervalSince1970: $0) }
            kinds = ((d["kinds"] as? [Any]) ?? []).compactMap { $0 as? String }
            threats = ((d["threats"] as? [Any]) ?? []).compactMap { $0 as? String }
                .map { AirAlert.threatName($0) }
        }
    }

    struct Area: Equatable, Sendable, Hashable {
        var title = ""
        var type: String?
        var level: String?
        var kind: String?
        var since: Date?
        var uid: String?
        init?(_ any: Any?) {
            guard let d = any as? [String: Any], let t = d["title"] as? String, !t.isEmpty else { return nil }
            title = String(t.prefix(80)); type = d["type"] as? String; level = d["level"] as? String
            kind = d["kind"] as? String; since = num(d["since"]).map { Date(timeIntervalSince1970: $0) }
            uid = (d["uid"] as? String) ?? num(d["uid"]).map { String(Int($0)) }
        }
    }

    struct ThreatItem: Equatable, Sendable, Hashable {
        var type = ""
        var level: String?
        var since: Date?
        var text = ""
        init?(_ any: Any?) {
            guard let d = any as? [String: Any] else { return nil }
            type = d["type"] as? String ?? ""
            level = d["level"] as? String
            since = num(d["since"]).map { Date(timeIntervalSince1970: $0) }
            text = (d["text"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if text.isEmpty { text = (d["name"] as? String) ?? AirAlert.threatName(type) }
            if text.isEmpty { return nil }
            text = String(text.prefix(60))
        }
    }

    struct Track: Equatable, Sendable, Hashable {
        var type = ""
        var text = ""
        var km: Double?
        var heading: Double?        // degrees, 0 = north
        var headingText: String?    // when the bot gives a word instead of a number
        var toward = false          // heading at Dnipro (±30°)
        var etaMin: Int?            // minutes to Dnipro at its speed, when heading at us

        init?(_ any: Any?) {
            guard let d = any as? [String: Any] else { return nil }
            type = (d["type"] as? String ?? "").lowercased()
            text = (d["text"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            km = num(d["km"]).flatMap { $0 >= 0 && $0 < 100_000 ? $0 : nil }
            toward = d["toward"] as? Bool ?? false
            etaMin = num(d["eta_min"]).flatMap { $0 >= 0 && $0 < 24 * 60 ? Int($0.rounded()) : nil }
            if let h = num(d["heading"]) { heading = h.truncatingRemainder(dividingBy: 360) }
            else if let h = d["heading"] as? String {
                let t = h.trimmingCharacters(in: .whitespaces)
                if let v = num(Double(t)) { heading = v.truncatingRemainder(dividingBy: 360) } else if !t.isEmpty { headingText = t }
            }
            if text.isEmpty && type.isEmpty { return nil }
        }

        var symbol: String {
            let t = type + " " + text.lowercased()
            if ["drone", "shahed", "бпла", "дрон", "шахед"].contains(where: t.contains) { return "fanblades.fill" }
            if ["ballistic", "missile", "rocket", "cruise", "kab", "bomb", "ракет", "баліст", "каб"].contains(where: t.contains) { return "flame.fill" }
            if ["aviation", "plane", "mig", "tu", "авіа", "літак"].contains(where: t.contains) { return "airplane" }
            return "scope"
        }
    }

    static let threatNames: [String: String] = [
        "ballistic_missiles": "Балістика", "drones": "Дрони", "cruise_missiles": "Крилаті ракети",
        "guided_aerial_bombs": "КАБи", "mig31k_departure": "Зліт МіГ-31К", "artillery": "Артобстріл",
        "aviation": "Авіація", "missiles": "Ракети",
        // every alerts.in.ua threat_type (unspecified_missiles is what it sends most, Dec 2026)
        "unspecified_missiles": "Ракети", "strategic_aircraft_activity": "Стратегічна авіація",
        "tactic_aircraft_activity": "Тактична авіація", "air_defense": "Робота ППО",
        "recon_drones": "Розвідувальні дрони", "unknown": "Невідома загроза",
    ]
    /// A threat code in words: the map, else «Загроза: some new type», never raw snake_case.
    static func threatName(_ code: String) -> String {
        if let n = threatNames[code] { return n }
        let words = code.replacingOccurrences(of: "_", with: " ").replacingOccurrences(of: "-", with: " ")
            .split(separator: " ").joined(separator: " ").lowercased()
        return words.isEmpty ? "Невідома загроза" : "Загроза: " + words
    }

    init?(_ any: Any?) {
        guard let d = any as? [String: Any] else { return nil }
        active = d["active"] as? Bool ?? false
        since = num(d["since"]).map { Date(timeIntervalSince1970: $0) }
        place = d["place"] as? String ?? ""
        level = d["level"] as? String
        checked = num(d["checked"]).map { Date(timeIntervalSince1970: $0) }
        if let e = d["error"] as? String, !e.isEmpty { error = e }
        if let k = d["kind_text"] as? String, !k.isEmpty { kindText = k }
        if let t = d["threat_text"] as? String, !t.trimmingCharacters(in: .whitespaces).isEmpty {
            threats = t.components(separatedBy: ", ").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
        } else if let codes = d["threats"] as? [String] {
            threats = codes.map { Self.threatName($0) }
        }
        if let s = d["threat_source"] as? String, !s.isEmpty { threatSource = s }
        if let c = d["threat_credit"] as? String, !c.trimmingCharacters(in: .whitespaces).isEmpty {
            threatCredit = c.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        if let n = d["nearby"] as? [Any] { nearby = Array(n.compactMap(Track.init).prefix(3)) }
        warn = Warn(d["warn"])
        if let w = d["warn_text"] as? String, !w.trimmingCharacters(in: .whitespaces).isEmpty { warnText = String(w.prefix(200)) }
        areas = Array(((d["areas"] as? [Any]) ?? []).compactMap(Area.init).prefix(8))
        threatItems = Array(((d["threat_items"] as? [Any]) ?? []).compactMap(ThreatItem.init).prefix(8))
        if let h = d["history_text"] as? String, !h.trimmingCharacters(in: .whitespaces).isEmpty { historyText = String(h.prefix(200)) }
    }
}

struct Live: Sendable {
    var written: Date?
    var grid: String?
    var since: Date?
    var voltage: Double?
    var phases: [(String, Double)] = []
    var frequency: Double?
    var soc: Double?
    var batteryPower: Double?   // Deye sign: + discharging, - charging
    var load: Double?
    var hoursLeft: Double?
    var solar: Double?
    var gridPower: Double?
    var collectedAt: Date?
    var online = true
    var error: String?
    var sn: String?
    var values: [(key: String, value: String)] = []
    var insights = Insights()
    var hasNumbers: Bool { soc != nil || voltage != nil || grid != nil }
    var etaFull: ChargeETA?      // bot's time to 100 % (only while charging)
    var batteryKWh: Double?      // rated Ah × battery volts, for the fallback estimate
    var forecast: SocForecast?   // the bot's 24 h charge forecast (same as the Mini App's)
    var batteryWeek: BatteryWeekReport?   // the bot's weekly battery report (every 6 h)
    var batteryTemp: Double?     // BMS temperature, °C

    /// Time to 100 %: the bot's figure, or an estimate while clearly charging.
    var eta: ChargeETA? {
        guard let p = batteryPower, p < -30, let s = soc, s < 99 else { return nil }
        if let e = etaFull { return e }
        let kwh = insights.health?.capacityKWh ?? batteryKWh
        return kwh.flatMap { ChargeETA(soc: s, kwh: $0, watts: -p) }
    }
    var inbox: [InboxItem]?     // the bot's request inbox (nil: older bot without one)
    var changes: [ChangeEntry] = []   // settings change history, newest first
    var ext = LiveExt()               // ⚡ charge now, grid-cap presets, inverter orders (ChargeNow.swift)
    var relayOpen = false       // inverter's grid relay is open ("Break"): grid present but not used
    var gridUsable: Bool?       // the bot's verdict (preferred over the app's own detection)
    var gridUnusableReason: String?   // "frequency" / "relay"

    /// Power is there but the inverter can't use it (bad frequency / relay open).
    var gridUnusable: Bool {
        guard grid == "on" else { return false }
        if let u = gridUsable { return !u }
        return relayOpen
    }
    var unusableText: String {
        let r = gridUnusableReason ?? (relayOpen ? "relay" : nil)
        switch r {
        case "frequency": return frequency.map { String(format: "частота %.1f Гц", $0) } ?? "частота"
        case "relay": return "реле розімкнене"
        default: return frequency.map { String(format: "частота %.1f Гц", $0) } ?? "інвертор не бере"
        }
    }
    var charge = ChargeStatus()
    var pollSeconds = 60.0
    var airAlert: AirAlert?
    var daily: [String: Double] = [:]   // today's kWh from the inverter (DailyConsumption, ...)
    var stations: [Station] = []

    init() {}
    init(_ d: [String: Any]) {
        written = num(d["written"]).map { Date(timeIntervalSince1970: $0) }
        grid = d["grid"] as? String
        since = num(d["since"]).map { Date(timeIntervalSince1970: $0) }
        if let v = d["voltages"] as? [String: Any] {
            phases = v.compactMap { k, x in num(x).map { (k.replacingOccurrences(of: "GridVoltage", with: ""), $0) } }
                .sorted { $0.0 < $1.0 }
            voltage = phases.map(\.1).max()
        }
        frequency = num(d["frequency"])
        insights = Insights(d)
        inbox = InboxItem.list(d["inbox"])
        changes = ChangeEntry.list(d["changes"])
        ext = LiveExt(d)
        gridUsable = d["grid_usable"] as? Bool
        if let r = d["grid_unusable_reason"] as? String, !r.isEmpty { gridUnusableReason = r }
        soc = num(d["soc"])
        batteryPower = num(d["battery_power"])
        load = num(d["load"])
        hoursLeft = num(d["hours_left"])
        collectedAt = num(d["collected_at"]).map { Date(timeIntervalSince1970: $0) }
        online = (d["online"] as? Bool) ?? true
        error = d["error"] as? String
        sn = d["sn"] as? String
        pollSeconds = num(d["poll_seconds"]) ?? 60
        var raw: [String: Double] = [:]
        if let vals = d["values"] as? [String: Any] {
            for (k, x) in vals {
                if let arr = x as? [Any], let first = arr.first {
                    let unit = arr.count > 1 ? "\(arr[1])" : ""
                    values.append((k, "\(first) \(unit)".trimmingCharacters(in: .whitespaces)))
                    if let n = num(first) { raw[k] = n }
                }
            }
            values.sort { $0.key < $1.key }
            if let r = (vals["GridRelayStatus"] as? [Any])?.first as? String {
                relayOpen = r.lowercased().contains("break") || r.lowercased() == "open"
            }
        }
        solar = raw["TotalSolarPower"] ?? raw["TotalDCInputPower"] ?? {
            let pv = raw.filter { $0.key.range(of: #"^(DCPowerPV|PV)\d+(Power)?$"#, options: .regularExpression) != nil }
            return pv.isEmpty ? nil : pv.values.reduce(0, +)
        }()
        gridPower = raw["TotalGridPower"] ?? raw["GridPower"]
        if let ah = raw["BatteryRatedCapacity"], ah > 0 {
            let v = raw["BatteryVoltage"].flatMap { (40...60).contains($0) ? $0 : nil } ?? 51.2
            batteryKWh = ah * v / 1000
        }
        forecast = SocForecast(d["soc_forecast"])
        batteryWeek = BatteryWeekReport(d["battery_week"])
        batteryTemp = raw["BMSTemperature"] ?? raw["Temperature- Battery"] ?? raw["BatteryTemperature"]
        etaFull = ChargeETA(d["eta_full"]) ?? ChargeETA((d["charge"] as? [String: Any])?["eta_full"])
        for k in ["DailyConsumption", "DailyEnergyPurchased", "DailyChargingEnergy", "DailyDischargingEnergy",
                  "DailyActiveProduction", "PVDailyPowerGenerationActive", "DailyGridFeedIn"] {
            if let v = raw[k] { daily[k] = v }
        }
        if let c = d["charge"] as? [String: Any] { charge = ChargeStatus(c) }
        airAlert = AirAlert(d["air_alert"])
        stations = Station.list(d["stations"])
    }

    /// Power from the grid into the house, estimated when the inverter does not report it.
    var gridIn: Double {
        if grid == "off" { return 0 }
        if let g = gridPower { return max(0, g) }
        let l = load ?? 0, s = solar ?? 0, b = batteryPower ?? 0
        return max(0, l - s - b)
    }
}

struct Outage: Identifiable, Equatable, Sendable {
    let start: Date
    let end: Date
    var id: Double { start.timeIntervalSince1970 }
}

struct ScheduleDay: Identifiable, Equatable, Sendable {
    let day: Date            // local midnight
    let ranges: [ClosedRange<Int>]   // minutes after midnight, planned OFF
    var id: Double { day.timeIntervalSince1970 }
}

struct Sample: Identifiable, Equatable, Sendable {
    let t: Date
    let voltage: Double?
    let soc: Double?
    let grid: String?
    var id: Double { t.timeIntervalSince1970 }
}

struct PeriodStat: Identifiable, Equatable, Sendable {
    let key: String
    let covered: Double
    let off: Double
    let outages: Int
    let longest: Double
    let vmin: Double?
    let vavg: Double?
    let vmax: Double?
    var id: String { key }
}

struct GridEvent: Equatable, Sendable {
    let t: Date
    let state: String
}

struct InverterSettings {
    var readAt: Date?
    var workMode: String?
    var energyPattern: String?
    var maxCharge: Int?
    var maxDischarge: Int?
    var battLow: Int?
    var maxSell: Int?
    var tou: String?
    var errors: [String] = []

    init() {}
    init(_ d: [String: Any]) {
        readAt = num(d["read_at"]).map { Date(timeIntervalSince1970: $0) }
        let s = d["system"] as? [String: Any] ?? [:]
        workMode = (s["systemWorkMode"] ?? s["workMode"]) as? String
        energyPattern = s["energyPattern"] as? String
        maxSell = num(s["maxSellPower"]).map { Int($0) }
        let b = d["battery"] as? [String: Any] ?? [:]
        maxCharge = num(b["maxChargeCurrent"]).map { Int($0) }
        maxDischarge = num(b["maxDischargeCurrent"]).map { Int($0) }
        battLow = num(b["battLowCapacity"]).map { Int($0) }
        tou = (d["tou"] as? [String: Any])?["touAction"] as? String
        errors = d.filter { $0.key.hasSuffix("_error") }.compactMap { $0.value as? String }
    }
}

// MARK: - Store

enum Source { case bot, direct }

struct Toast: Identifiable, Equatable {
    let id = UUID()
    let text: String
    let ok: Bool
}

/// Errors only, once per distinct message: to the unified log and to stderr (deye-energy.log under launchd).
enum Log {
    private static let logger = Logger(subsystem: "com.deye.energy", category: "app")
    private static var last: [String: String] = [:]
    private static let lock = NSLock()

    static func error(_ kind: String, _ message: String) {
        lock.lock()
        let repeated = last[kind] == message
        last[kind] = message
        lock.unlock()
        guard !repeated else { return }
        logger.error("\(kind, privacy: .public): \(message, privacy: .public)")
        let line = "\(ISO8601DateFormatter().string(from: Date())) DeyeEnergy \(kind): \(message)\n"
        FileHandle.standardError.write(Data(line.utf8))
    }

    static func recovered(_ kind: String) {
        lock.lock(); last[kind] = nil; lock.unlock()
    }

    /// Keep the launchd log small: over 1 MB, keep only its last 256 KB.
    static func trim(_ url: URL, max: Int = 1 << 20, keep: Int = 256 << 10) {
        guard let size = (try? FileManager.default.attributesOfItem(atPath: url.path))?[.size] as? Int, size > max,
              let h = try? FileHandle(forUpdating: url) else { return }
        defer { try? h.close() }
        do {
            try h.seek(toOffset: UInt64(size - keep))
            var tail = try h.readToEnd() ?? Data()
            if let nl = tail.firstIndex(of: 10) { tail = tail[(nl + 1)...] }
            try h.truncate(atOffset: 0)
            try h.write(contentsOf: Data("— log trimmed —\n".utf8) + tail)
        } catch {}
    }
}

@MainActor
final class Store: ObservableObject {
    @Published var live = Live() {
        didSet {
            // only real transitions seen by the bot (direct Deye data carries no alert)
            if let o = oldValue.airAlert, let n = live.airAlert, o.isRed != n.isRed {
                AlertNotifier.post(n.isRed ? n : o, started: n.isRed)
            }
            if let n = live.airAlert, n.isYellow, oldValue.airAlert?.isYellow == false {
                AlertNotifier.yellow(n)
            }
            if let o = oldValue.grid, let n = live.grid, o != n, ["on", "off"].contains(o), ["on", "off"].contains(n) {
                AlertNotifier.grid(on: n == "on", since: live.since, previous: oldValue.since)
            }
        }
    }
    @Published var source: Source = .bot
    @Published var botRunning: Bool?
    @Published var botSince: Date?         // when the bot's current process started
    @Published var cloud: CloudStatus?     // the bot runs on the server; this Mac only mirrors its files
    @Published var rampResetPending = false
    @Published var botSettings: BotSettings?          // settings.json schema from the bot
    @Published var botSettingsMissing = false
    @Published var botEdits: [String: SettingValue] = [:]   // staged, not applied
    @Published var outstanding: [String: Outstanding] = [:]   // requests sent, outcome not seen yet (Requests.swift)
    var dismissAfterSettings = false   // a manually edited suggestion: dismiss it once the bot applied the values
    var botSettingsMTime: Date?
    var botSettingsParsing = false
    @Published var restarting = false
    @Published var scheduleDays: [ScheduleDay] = []
    @Published var outages: [Outage] = []
    @Published var samples: [Sample] = []
    @Published var events: [GridEvent] = []
    @Published var stats: [PeriodStat] = []
    @Published var historyLoaded = false
    @Published var chartHours = 24
    @Published var settings = InverterSettings()
    @Published var settingsLoading = false
    @Published var busy: String?
    @Published var toast: Toast?
    @Published var now = Date()
    @Published var emergency: String?      // active emergency outage note from schedule.json
    @Published var restorePending = false
    @Published var bandsPending = false     // charge_bands.request waiting for the bot
    @Published var bandsDismissed = false   // charge_bands.dismiss waiting for the bot
    @Published var setupProblem: String?   // e.g. the bot's .venv is missing
    /// The panel is on screen: animate and refresh every 5 s. Closed: no animation, live data every 15 s.
    @Published var panelVisible = false {
        didSet {
            guard panelVisible != oldValue else { return }
            scheduleTimer()
            if panelVisible { panelOpened() }
        }
    }

    let dir: URL
    let tz = TimeZone(identifier: "Europe/Kyiv") ?? .current
    private var timer: Timer?
    private var watcher: FolderWatcher?
    private var liveParsing = false
    private var lastLiveData: Data?
    private var scheduleParsing = false
    private var wakeObserver: NSObjectProtocol?
    private var screenObserver: NSObjectProtocol?
    private var panelObserver: NSObjectProtocol?
    private var debugObserver: NSObjectProtocol?
    private var dumpObserver: NSObjectProtocol?

    /// One line of state to stderr, for tests (fault injection) and support.
    func dumpState() {
        let l = live
        let line = "state source=\(source) grid=\(l.grid ?? "nil") v=\(l.voltage.map { "\(Int($0))" } ?? "nil") soc=\(l.soc.map { "\(Int($0))" } ?? "nil") "
            + "written=\(l.written.map { "\(Int($0.timeIntervalSince1970))" } ?? "nil") err=\(l.error ?? "nil") days=\(scheduleDays.count) outages=\(outages.count) "
            + "samples=\(samples.count) setup=\(setupProblem ?? "ok") retry=\(retryAt.keys.sorted()) inflight=\(inFlight.sorted()) requests=\(outstanding.keys.sorted()) cloud=\(cloud?.checked.map { Int($0.timeIntervalSince1970) } ?? -1) silent=\(serverSilentSince.map { Int($0.timeIntervalSince1970) } ?? -1) age=\(Int(dataAge ?? -1)) visible=\(panelVisible) camframes=\(CameraFeed.fetched)\n"
        FileHandle.standardError.write(Data(line.utf8))
    }
    private var lastLiveRead = Date.distantPast
    private var lastHistory = Date.distantPast
    private var lastSettings = Date.distantPast
    private var liveMTime: Date?
    private var historyMTime: Date?
    private var scheduleMTime: Date?
    private var lastBotCheck = Date.distantPast
    private var checkingBot = false
    private var nextDirect = Date.distantPast
    // helper calls: at most one of each kind at a time, and failures back off 1, 2, 5 min
    private var inFlight = Set<String>()
    private var failures: [String: Int] = [:]
    private var retryAt: [String: Date] = [:]

    init() {
        let env = ProcessInfo.processInfo.environment["DEYE_BOT_DIR"]
        let saved = UserDefaults.standard.string(forKey: "botDir")
        let path = env ?? saved ?? (NSHomeDirectory() + "/Developer/deye-grid-bot")
        dir = URL(fileURLWithPath: (path as NSString).expandingTildeInPath)
        Log.trim(dir.appendingPathComponent("deye-energy.log"))
        tick()
        Task { await loadHistory() }   // inverter settings are read lazily, when their page opens
        scheduleTimer()
        watcher = FolderWatcher(url: dir) { [weak self] in self?.filesChanged() }
        wakeObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didWakeNotification, object: nil, queue: .main) { [weak self] _ in
            Task { @MainActor in await self?.didWake() }
        }
        // test hooks, scoped to this bot folder (the notification's object is the folder path)
        dumpObserver = DistributedNotificationCenter.default().addObserver(
            forName: Notification.Name("com.deye.energy.test.dump"), object: dir.path, queue: .main) { [weak self] _ in
            Task { @MainActor in self?.dumpState() }
        }
        screenObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.screensDidWakeNotification, object: nil, queue: .main) { [weak self] _ in
            Task { @MainActor in self?.liveMTime = nil; self?.tick() }
        }
        // lets a test run the wake path without sleeping the Mac:
        // (`bash macapp/stress.sh` posts "com.deye.energy.test.wake" with its own folder)
        // test window only: show / hide it, so a soak test can open and close "the panel"
        if ProcessInfo.processInfo.environment["DEYE_BOT_DIR"] != nil {
            panelObserver = DistributedNotificationCenter.default().addObserver(
                forName: Notification.Name("com.deye.energy.test.panel"), object: dir.path, queue: .main) { _ in
                Task { @MainActor in
                    guard let w = Instance.testWindow else { return }
                    if w.isVisible { w.orderOut(nil) } else { w.orderFront(nil) }
                }
            }
        }
        debugObserver = DistributedNotificationCenter.default().addObserver(
            forName: Notification.Name("com.deye.energy.test.wake"), object: dir.path, queue: .main) { [weak self] _ in
            Task { @MainActor in await self?.didWake() }
        }
    }

    /// Open: every 5 s (countdowns, "updated N min ago"). Closed: a 60 s safety poll, generous tolerance
    /// so macOS can batch the wake-up; changes to the bot's files arrive through the folder watcher.
    private func scheduleTimer() {
        timer?.invalidate()
        let interval: TimeInterval = panelVisible ? 5 : 60
        let t = Timer(timeInterval: interval, repeats: true) { [weak self] _ in Task { @MainActor in self?.heartbeat() } }
        t.tolerance = panelVisible ? 1 : 10
        RunLoop.main.add(t, forMode: .common)
        timer = t
    }

    private func heartbeat() {
        if watcher?.isRunning != true { watcher?.start() }   // the folder came back, or was replaced
        tick()
        historyIfChanged()
        if panelVisible && settingsWanted && Date().timeIntervalSince(lastSettings) >= 3600 { Task { await readSettings() } }
        markStationsWanted()
    }

    /// The stations card is on screen: tell anker_reader.py to stream live values (anker_wanted.py contract:
    /// stations_wanted.local.json = {"at": epoch, "by": "menubar"}, counts 90 s, rewritten at most every 10 s,
    /// atomically). Runs from the 5 s heartbeat while the panel is open; stops by itself when it closes.
    private var lastStationsMark = Date.distantPast
    private func markStationsWanted() {
        guard panelVisible, !live.stations.isEmpty else { return }
        let now = Date()
        guard now.timeIntervalSince(lastStationsMark) >= 10 else { return }
        let url = dir.appendingPathComponent("stations_wanted.local.json")
        if let d = try? Data(contentsOf: url),
           let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
           let at = (j["at"] as? NSNumber)?.doubleValue,
           now.timeIntervalSince1970 - at < 10 { lastStationsMark = now; return }   // someone (hubcast) marked just now
        let body: [String: Any] = ["at": now.timeIntervalSince1970, "by": "menubar"]
        guard let data = try? JSONSerialization.data(withJSONObject: body) else { return }
        do { try data.write(to: url, options: .atomic); lastStationsMark = now }   // temp file + rename
        catch { Log.error("stations-mark", error.localizedDescription) }
    }

    /// The folder watcher saw the bot write something (already coalesced to one call per 300 ms).
    private func filesChanged() {
        tick()
        DoorNotifier.check(dir)
        historyIfChanged()
    }

    /// history.db is read natively (milliseconds), but the chart redraws on every load: at most once a minute.
    private func historyIfChanged() {
        if Date().timeIntervalSince(lastHistory) >= 60 && historyChanged() { Task { await loadHistory() } }
    }

    private func panelOpened() {
        tick()
        historyIfChanged()
        markStationsWanted()
    }

    /// The settings page asks for fresh inverter settings (cloud call) at most every 10 minutes.
    private var settingsWanted = false
    func settingsPageOpened() {
        settingsWanted = true
        if Date().timeIntervalSince(lastSettings) >= 600 { Task { await readSettings() } }
    }

    private func didWake() async {
        retryAt = [:]
        failures = [:]
        liveMTime = nil
        nextDirect = .distantPast
        tick()
        checkBot(force: true)
        await loadHistory()
        if settingsWanted {
            try? await Task.sleep(nanoseconds: 20_000_000_000)   // let the network come back
            await readSettings()
        }
    }

    func mtime(_ name: String) -> Date? {
        (try? FileManager.default.attributesOfItem(atPath: dir.appendingPathComponent(name).path))?[.modificationDate] as? Date
    }

    private func historyChanged() -> Bool {
        let m = historyStamp()
        return m != nil && m != historyMTime
    }

    private func historyStamp() -> Date? {
        [mtime("history.db"), mtime("history.db-wal"), mtime("history.db-journal")].compactMap { $0 }.max()
    }

    // MARK: live data
    func tick() {
        let t = Date()
        lastLiveRead = t
        // the menu bar only needs minutes: while the panel is closed, publish `now` once a minute
        if panelVisible || Int(t.timeIntervalSince1970 / 60) != Int(now.timeIntervalSince1970 / 60) { now = t }
        loadBotSettings()
        syncRequests()
        loadSchedule()
        checkBot()
        readLiveFile()
    }

    /// live.json is rewritten by the bot every poll. A read during that write can be partial:
    /// keep the last good value then and try again on the next change. Reading and decoding happen
    /// off the main thread; the UI is touched only when the file's bytes actually changed.
    private func readLiveFile() {
        let m = mtime("live.json")
        if let m, m == liveMTime, source == .bot, isFresh(live, fallback: m) { return }   // nothing new
        guard !liveParsing else { return }
        guard let m else { fetchDirect(); return }
        liveParsing = true
        let url = dir.appendingPathComponent("live.json"), last = lastLiveData
        Task.detached(priority: .utility) {
            let r = Self.parseLive(url, last: last)
            await MainActor.run {
                self.liveParsing = false
                self.applyLive(r, mtime: m)
            }
        }
    }

    enum LiveRead: Sendable { case same, bad, ok(Live, Data) }

    nonisolated static func parseLive(_ url: URL, last: Data?) -> LiveRead {
        // a sane live.json is a few KB: refuse anything huge instead of decoding it
        let size = (try? FileManager.default.attributesOfItem(atPath: url.path))?[.size] as? Int ?? 0
        guard size > 0, size < 4 << 20, let data = try? Data(contentsOf: url) else { return .bad }
        if data == last { return .same }
        guard let d = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return .bad }
        return .ok(Live(d), data)
    }

    private func applyLive(_ r: LiveRead, mtime m: Date) {
        switch r {
        case .same:
            liveMTime = m
            if isFresh(live, fallback: m) { if source != .bot { source = .bot }; return }
        case .ok(let l, let data):
            if isFresh(l, fallback: m) {
                live = l
                if !outstanding.isEmpty { syncRequests() }   // the bot may have just reported on one
                lastLiveData = data
                liveMTime = m
                if source != .bot { source = .bot }
                Log.recovered("live")
                return
            }
            // stale: still better than a blank panel. Shown as old (freshness label, dimmed numbers)
            // unless a direct read from Deye already gave newer numbers.
            let directOK = source == .direct && live.error == nil && live.hasNumbers
            if !directOK, (l.written ?? m) > (live.written ?? .distantPast) || !live.hasNumbers {
                live = l
                lastLiveData = data
                liveMTime = m
            }
        case .bad:
            if Date().timeIntervalSince(m) < 30 { return }   // being written right now
        }
        fetchDirect()
    }

    private func isFresh(_ l: Live, fallback: Date) -> Bool {
        Date().timeIntervalSince(l.written ?? fallback) < max(180, l.pollSeconds * 3)
    }

    /// The bot is not writing: ask Deye directly, at most once a minute (longer after failures).
    private func fetchDirect(force: Bool = false) {
        guard force || Date() >= nextDirect else { return }
        nextDirect = Date().addingTimeInterval(60)
        Task {
            do {
                let d = try await helper("latest", ["latest"], timeout: 60, user: force)
                live = Live(d)
                source = .direct
            } catch HelperError.skipped {
            } catch {
                live.error = error.localizedDescription
                source = .direct
                nextDirect = retryAt["latest"] ?? nextDirect
            }
        }
    }

    func refresh() {
        retryAt = [:]
        liveMTime = nil
        tick()
        if source == .direct { fetchDirect(force: true) }
        checkBot(force: true)
        Task { await loadHistory(user: true) }
    }

    var hasData: Bool { live.written != nil || live.collectedAt != nil || live.soc != nil }

    var isStale: Bool {
        if source == .direct || !live.online { return true }
        if let a = dataAge { return a > 900 }   // collected_at, else the file's own time
        return false
    }

    // MARK: bot process
    func checkBot(force: Bool = false) {
        guard !checkingBot, force || Date().timeIntervalSince(lastBotCheck) >= 60 else { return }
        lastBotCheck = Date()
        checkingBot = true
        if CloudStatus.isCloudSetup {
            // the bot lives on the server: its health comes through the mirror (cloud-health.json)
            let url = dir.appendingPathComponent("cloud-health.json")
            Task.detached(priority: .utility) {
                let c = CloudStatus.read(url)
                await MainActor.run {
                    self.checkingBot = false
                    if self.cloud != c { self.cloud = c }
                    let running = c.botOK
                    if self.botRunning != running { self.botRunning = running }
                    if self.botSince != nil { self.botSince = nil }
                }
            }
            return
        }
        if cloud != nil { cloud = nil }
        Task.detached(priority: .utility) {
            let out = Shell.run("/bin/launchctl", ["print", "gui/\(getuid())/com.deye-grid-bot"], timeout: 10)
            let running = out.status == 0 && out.stdout.contains("state = running")
            var since: Date?
            if running, let m = out.stdout.range(of: #"\bpid = (\d+)"#, options: .regularExpression) {
                let pid = out.stdout[m].split(separator: " ").last.map(String.init) ?? ""
                let et = Shell.run("/bin/ps", ["-o", "etime=", "-p", pid], timeout: 5).stdout
                if let secs = Self.elapsed(et) { since = Date().addingTimeInterval(-secs) }
            }
            let started = since
            await MainActor.run {
                self.checkingBot = false
                if self.botRunning != running { self.botRunning = running }
                // ps rounds to seconds: only publish a real change
                if let a = started, let b = self.botSince, abs(a.timeIntervalSince(b)) < 5 { return }
                if started != self.botSince { self.botSince = started }
            }
        }
    }

    /// ps etime "[[dd-]hh:]mm:ss" -> seconds
    nonisolated static func elapsed(_ s: String) -> TimeInterval? {
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return nil }
        var days = 0.0, rest = Substring(t)
        if let dash = t.firstIndex(of: "-") { days = Double(t[..<dash]) ?? 0; rest = t[t.index(after: dash)...] }
        let parts = rest.split(separator: ":").compactMap { Double($0) }
        guard !parts.isEmpty, parts.count <= 3 else { return nil }
        return days * 86400 + parts.reduce(0) { $0 * 60 + $1 }
    }

    /// Restart the bot (safe, no confirmation): kickstart, or load the agent if launchd does not have it.
    /// Cloud setup: restart this Mac's mirror (the link to the server), never a local bot.
    func restartMirror() {
        guard busy == nil, !restarting else { return }
        restarting = true
        busy = "Перезапускаю синхронізацію…"
        Task.detached {
            let r = Shell.run("/bin/launchctl", ["kickstart", "-k", "gui/\(getuid())/\(CloudStatus.mirrorLabel)"], timeout: 20)
            try? await Task.sleep(nanoseconds: 2_000_000_000)
            await MainActor.run {
                self.busy = nil
                self.restarting = false
                self.checkBot(force: true)
                if r.status == 0 {
                    self.show("Синхронізацію з сервером перезапущено", ok: true)
                } else {
                    Log.error("mirror restart", r.stderr.isEmpty ? "kickstart failed" : r.stderr)
                    self.show("Не вдалося перезапустити синхронізацію", ok: false)
                }
            }
        }
    }

    /// "Почати зарядку з 5 А": the bot drops the current level and climbs again from 5 A.
    func resetRamp() {
        guard busy == nil, !requestPending(Req.rampReset) else { return }
        guard Dialogs.confirm(title: "Почати зарядку з 5 А?",
                              message: "Бот скине поточний рівень і почне підйом заново з 5 А, з паузами між кроками.",
                              ok: "Почати з 5 А") else { return }
        if sendRequest(Req.rampReset) {
            syncRequests()
            show("Запит надіслано: бот почне з 5 А протягом хвилини", ok: true)
        }
    }

    func restartBot() {
        if CloudStatus.isCloudSetup { return restartMirror() }
        guard busy == nil, !restarting else { return }   // debounce double clicks
        restarting = true
        busy = "Перезапускаю бота…"
        Task.detached {
            let uid = getuid()
            let r = Shell.run("/bin/launchctl", ["kickstart", "-k", "gui/\(uid)/com.deye-grid-bot"], timeout: 20)
            if r.status != 0 {
                let plist = NSHomeDirectory() + "/Library/LaunchAgents/com.deye-grid-bot.plist"
                _ = Shell.run("/bin/launchctl", ["bootstrap", "gui/\(uid)", plist], timeout: 20)
            }
            try? await Task.sleep(nanoseconds: 3_000_000_000)
            let check = Shell.run("/bin/launchctl", ["print", "gui/\(uid)/com.deye-grid-bot"], timeout: 10)
            let ok = check.status == 0 && check.stdout.contains("state = running")
            await MainActor.run {
                self.busy = nil
                self.restarting = false
                self.liveMTime = nil
                self.botSince = nil
                self.checkBot(force: true)
                if ok {
                    self.show("Бота перезапущено", ok: true)
                } else {
                    Log.error("restart", r.stderr.isEmpty ? "bot not running after restart" : r.stderr)
                    self.show("Бот не запустився: див. bot.log", ok: false)
                }
            }
        }
    }

    // MARK: schedule
    struct ScheduleParse: Sendable {
        var days: [ScheduleDay]
        var outages: [Outage]
        var emergency: String?
    }

    func loadSchedule() {
        // missing or half-written: keep what we have
        guard !scheduleParsing, let m = mtime("schedule.json"), m != scheduleMTime else { return }
        scheduleParsing = true
        let url = dir.appendingPathComponent("schedule.json"), tz = self.tz
        Task.detached(priority: .utility) {
            let r = Self.parseSchedule(url, tz: tz)
            await MainActor.run {
                self.scheduleParsing = false
                guard let r else { return }   // retried on the next change
                self.scheduleMTime = m
                if r.days != self.scheduleDays { self.scheduleDays = r.days }
                if r.outages != self.outages { self.outages = r.outages }
                if r.emergency != self.emergency { self.emergency = r.emergency }
            }
        }
    }

    nonisolated static func parseSchedule(_ url: URL, tz: TimeZone) -> ScheduleParse? {
        let size = (try? FileManager.default.attributesOfItem(atPath: url.path))?[.size] as? Int ?? 0
        guard size > 0, size < 4 << 20, let data = try? Data(contentsOf: url),
              let d = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let days = d["days"] as? [String: Any] else { return nil }
        let fmt = DateFormatter()
        fmt.dateFormat = "yyyy-MM-dd"
        fmt.timeZone = tz
        var result: [ScheduleDay] = []
        var raw: [(Date, Date)] = []
        for (key, value) in days {
            guard let day = fmt.date(from: key), let list = value as? [Any] else { continue }
            var ranges: [ClosedRange<Int>] = []
            for item in list {
                guard let pair = item as? [Any], pair.count == 2, let a = num(pair[0]), let b = num(pair[1]), b > a else { continue }
                ranges.append(Int(a)...Int(b))
                raw.append((day.addingTimeInterval(a * 60), day.addingTimeInterval(b * 60)))
            }
            result.append(ScheduleDay(day: day, ranges: ranges.sorted { $0.lowerBound < $1.lowerBound }))
        }
        var emergency: String?
        if let em = d["emergency"] as? [String: Any] {
            for (city, v) in em {
                if let e = v as? [String: Any], (e["active"] as? Bool) == true {
                    emergency = city.isEmpty ? "Екстрені відключення по області" : "Екстрені відключення: \(city)"
                    break
                }
            }
        }
        raw.sort { $0.0 < $1.0 }
        var merged: [Outage] = []
        for (a, b) in raw {
            if let last = merged.last, a.timeIntervalSince(last.end) <= 60 {
                merged[merged.count - 1] = Outage(start: last.start, end: max(last.end, b))
            } else {
                merged.append(Outage(start: a, end: b))
            }
        }
        return ScheduleParse(days: result.sorted { $0.day < $1.day }, outages: merged, emergency: emergency)
    }

    var currentOutage: Outage? { outages.first { $0.start <= now && now < $0.end } }
    var nextOutage: Outage? { outages.first { $0.start > now } }

    // MARK: history and stats
    func loadHistory(user: Bool = false) async {
        lastHistory = Date()
        let m = historyStamp()
        let path = dir.appendingPathComponent("history.db").path
        if FileManager.default.fileExists(atPath: path) {
            let hours = chartHours, tz = self.tz
            do {
                let r = try await Task.detached(priority: .utility) { try HistoryDB.load(path: path, hours: hours, tz: tz) }.value
                historyMTime = m
                applyHistory(samples: r.samples, events: r.events, stats: r.stats)
                Log.recovered("history.db")
                return
            } catch {
                Log.error("history.db", error.localizedDescription)   // locked or damaged: ask Python instead
            }
        }
        do {
            let d = try await helper("history", ["history", "--hours=\(chartHours)"], timeout: 60, user: user)
            historyMTime = m
            let samples = Self.downsample((d["samples"] as? [[Any]] ?? []).compactMap { r in
                guard r.count >= 4, let ts = num(r[0]) else { return nil }
                return Sample(t: Date(timeIntervalSince1970: ts), voltage: num(r[1]), soc: num(r[2]), grid: r[3] as? String)
            })
            let events: [GridEvent] = (d["events"] as? [[Any]] ?? []).compactMap { r in
                guard r.count >= 2, let ts = num(r[0]), let s = r[1] as? String else { return nil }
                return GridEvent(t: Date(timeIntervalSince1970: ts), state: s)
            }
            let stats = (d["stats"] as? [[String: Any]] ?? []).map { s in
                PeriodStat(key: s["key"] as? String ?? "", covered: num(s["covered"]) ?? 0, off: num(s["off"]) ?? 0,
                           outages: Int(num(s["outages"]) ?? 0), longest: num(s["longest"]) ?? 0,
                           vmin: num(s["vmin"]), vavg: num(s["vavg"]), vmax: num(s["vmax"]))
            }
            applyHistory(samples: samples, events: events, stats: stats)
        } catch {
            if case HelperError.skipped = error { return }
            historyLoaded = true   // show the empty state, not a spinner forever
        }
    }

    private func applyHistory(samples s: [Sample], events e: [GridEvent], stats st: [PeriodStat]) {
        if s != samples { samples = s }
        if e != events { events = e }
        if st != stats { stats = st }
        if !historyLoaded { historyLoaded = true }
    }

    /// At most ~300 points for the chart (the 3-day view can hold thousands): keep every n-th sample,
    /// plus every grid on/off change and the last one, so outages stay exact.
    nonisolated static func downsample(_ all: [Sample], max: Int = 300) -> [Sample] {
        guard all.count > max else { return all }
        let step = Int((Double(all.count) / Double(max)).rounded(.up))
        var out: [Sample] = []
        out.reserveCapacity(max + 32)
        for (i, s) in all.enumerated() {
            let change = i > 0 && (all[i - 1].grid == "off") != (s.grid == "off")
            if i % step == 0 || change || i == all.count - 1 { out.append(s) }
        }
        return out
    }

    /// Outage spans (from the bot's grid on/off events) inside the chart window.
    var outageSpans: [Outage] {
        let start = now.addingTimeInterval(-Double(chartHours) * 3600)
        var spans: [Outage] = []
        for (i, e) in events.enumerated() where e.state == "off" {
            let end = i + 1 < events.count ? events[i + 1].t : now
            spans.append(Outage(start: max(e.t, start), end: end))
        }
        return spans
    }

    // MARK: inverter settings
    func readSettings(user: Bool = false) async {
        lastSettings = Date()
        settingsLoading = true
        defer { settingsLoading = false }
        do {
            settings = InverterSettings(try await helper("read", ["read"], timeout: 90, user: user))
        } catch HelperError.skipped {
        } catch {
            settings.errors = [error.localizedDescription]
        }
    }

    /// The only way the app changes the inverter: a confirmation that shows the old and the new value.
    func change(_ name: String, old: String, new: String, action: String, value: String, rampWarning: Bool = false) {
        guard busy == nil else { return }
        var msg = "\(name)\n\nЗараз: \(old)\nНове: \(new)\n\nІнвертор \(live.sn ?? "—"). Це змінить налаштування справжнього інвертора."
        if rampWarning && live.charge.mode == "on" {
            msg += "\n\nКерування зарядкою в реальному режимі теж змінює струм заряду від мережі і може перезаписати це значення."
        }
        guard Dialogs.confirm(title: "Змінити налаштування інвертора?", message: msg, ok: "Змінити") else { return }
        busy = "\(name): надсилаю на інвертор…"
        Task {
            defer { busy = nil }
            do {
                let r = try await helper("set", ["set", action, value, "--confirmed"], timeout: 120, user: true)
                if (r["state"] as? String) == "pending" {
                    show("\(name): команду надіслано, інвертор ще не підтвердив", ok: true)
                } else {
                    show("\(name): \(new) ✓", ok: true)
                }
            } catch {
                Dialogs.info(title: "Не вдалося", message: "\(name): \(error.localizedDescription)")
            }
            await readSettings(user: true)
        }
    }

    func setChargeMode(_ mode: String) {
        guard busy == nil, mode != live.charge.mode else { return }
        let c = live.charge
        let msg: String
        if mode == "on" {
            let bands = c.bandList.map { "\($0.volts)+ В → \($0.amps) А" }.joined(separator: ", ")
            msg = "Бот сам змінюватиме струм заряду від мережі на інверторі \(live.sn ?? "—") за смугами: \(bands) (макс \(c.maxAmps) А)"
                + (c.gridLimitKW > 0 ? " і поставить ліміт споживання з мережі \(Int(c.gridLimitKW)) кВт." : ".")
                + "\n\nБот буде перезапущено."
        } else {
            msg = "Перевести керування зарядкою в режим «\(Labels.chargeMode(mode))»? Бот буде перезапущено."
        }
        guard Dialogs.confirm(title: mode == "on" ? "Увімкнути РЕАЛЬНЕ керування зарядкою?" : "Керування зарядкою",
                              message: msg, ok: mode == "on" ? "Увімкнути" : "Змінити") else { return }
        busy = "Змінюю режим…"
        Task {
            defer { busy = nil }
            do {
                _ = try await helper("charge-mode", ["charge-mode", mode, "--confirmed"], timeout: 30, user: true)
                live.charge.mode = mode
                show("Керування зарядкою: \(Labels.chargeMode(mode))", ok: true)
            } catch {
                Dialogs.info(title: "Не вдалося", message: error.localizedDescription)
            }
        }
    }

    /// Ask the bot to turn auto charging off and write the saved original settings back.
    /// The bot does the work on its next poll (about a minute) and reports in Telegram.
    /// Apply the bot's suggested charge steps: only after the user confirms, by writing exactly
    /// suggested.bands into charge_bands.request; the bot picks it up on its next pass.
    func applySuggestedBands() {
        guard busy == nil, !requestPending(Req.bands), let s = live.charge.extra.suggested else { return }
        func fmt(_ b: String?) -> String {
            let p = BandSuggestion.parse(b)
            return p.isEmpty ? (b ?? "—") : p.map { "\($0.volts) В → \($0.amps) А" }.joined(separator: ", ")
        }
        let c = live.charge
        let nowBands = s.current ?? c.bands
        let nowHold = s.currentHold ?? c.holdMinutes
        var msg = "Зараз: \(fmt(nowBands)); крок вгору кожні \(Int(nowHold)) хв.\n\n"
        msg += "Нове: \(fmt(s.bands))" + (s.holdMinutes.map { "; крок вгору кожні \(Int($0)) хв" } ?? "")
            + (s.gapSeconds.map { "; пауза між змінами \(Int($0)) с" } ?? "") + "."
        if let why = s.why { msg += "\n\nЧому: \(why)" }
        msg += "\n\nБот змінить кроки зарядки протягом хвилини і напише в Telegram."
        guard Dialogs.confirm(title: s.isWartime ? "Увімкнути режим воєнного часу?" : "Застосувати нові кроки зарядки?",
                              message: msg, ok: "Застосувати") else { return }
        if sendRequest(Req.bands, json: ["bands": s.bands]) {   // exactly the suggested string
            syncRequests()
            show("Запит надіслано: бот застосує нові кроки протягом хвилини", ok: true)
        }
    }

    /// "Later": tell the bot to drop this suggestion (small confirm first).
    func dismissSuggestedBands() {
        let x = live.charge.extra
        guard busy == nil, x.suggested != nil || x.suggestedSettings != nil, !requestPending(Req.dismiss) else { return }
        let msg = x.suggested != nil ? "Кроки зарядки лишаться як є. Бот запропонує знову, коли зміниться напруга в мережі."
                                     : "Налаштування лишаться як є. Бот може запропонувати знову наступного тижня."
        guard Dialogs.confirm(title: "Відхилити пропозицію?", message: msg, ok: "Відхилити") else { return }
        if sendRequest(Req.dismiss) { syncRequests() }
    }

    func restoreOriginals() {
        guard busy == nil, !requestPending(Req.restore) else { return }
        let c = live.charge
        var saved = "Збережені значення: "
        if let at = c.backupAt {
            var parts: [String] = []
            if let g = c.backupGridCharge { parts.append("заряд від мережі \(g ? "увімк." : "вимк.")") }
            if let a = c.backupAmps { parts.append("струм \(a) А") }
            saved += (parts.isEmpty ? "знімок налаштувань" : parts.joined(separator: ", ")) + " (збережено \(Fmt.clock(at, tz: tz, now: now)))"
        } else {
            saved = "Бот ще не зберіг початкових налаштувань: він лише вимкне автоматичне керування і ліміт з мережі."
        }
        let msg = "Бот ЗАПИШЕ на інвертор \(live.sn ?? "—") збережені налаштування, які були до реального режиму, вимкне автоматичне керування і ліміт споживання з мережі.\n\n\(saved)\n\nБот зробить це протягом хвилини і напише результат у Telegram."
        // owner 2026-12-18: say plainly that this PAUSES auto charging (it was pressed 4 times in 25 min one night)
        let q = live.ext.restoreQuestion ?? "Це призупинить авто-зарядку і поверне збережені налаштування. Продовжити?"
        guard Dialogs.confirm(title: q, message: msg, ok: "Так") else { return }
        if sendRequest(Req.restore) {
            syncRequests()
            show("Запит надіслано: бот відновить налаштування протягом хвилини", ok: true)
        }
    }

    func show(_ text: String, ok: Bool) {
        toast = Toast(text: text, ok: ok)
        let id = toast?.id
        Task {
            try? await Task.sleep(nanoseconds: 4_000_000_000)
            if toast?.id == id { toast = nil }
        }
    }

    // MARK: helper calls (no overlap per kind, back-off on failure, quiet unless the user asked)
    private func helper(_ kind: String, _ args: [String], timeout: TimeInterval, user: Bool) async throws -> [String: Any] {
        if inFlight.contains(kind) { throw HelperError.skipped }
        if !user, let r = retryAt[kind], r > Date() { throw HelperError.skipped }
        let python = dir.appendingPathComponent(".venv/bin/python").path
        guard FileManager.default.isExecutableFile(atPath: python) else {
            let hint = "Немає .venv у \(dir.path): запустіть mac-setup.sh"
            if setupProblem != hint { setupProblem = hint }
            Log.error("setup", hint)
            throw HelperError.failed(hint)
        }
        if setupProblem != nil { setupProblem = nil }
        inFlight.insert(kind)
        defer { inFlight.remove(kind) }
        do {
            let r = try await Helper.run(dir, args, timeout: timeout)
            failures[kind] = nil
            retryAt[kind] = nil
            Log.recovered(kind)
            return r
        } catch {
            let n = (failures[kind] ?? 0) + 1
            failures[kind] = n
            retryAt[kind] = Date().addingTimeInterval([60, 120, 300][min(n, 3) - 1])
            Log.error(kind, error.localizedDescription)
            throw error
        }
    }
}

// MARK: - Folder watcher

/// Watches the bot's folder (kqueue via DispatchSource): the bot writes live.json and schedule.json by
/// atomic rename and history.db through a journal, so every update changes the folder. Bursts are
/// coalesced to one callback per 300 ms; the app's 60 s safety poll covers anything missed.
final class FolderWatcher {
    private let url: URL
    private let onChange: () -> Void
    private var source: DispatchSourceFileSystemObject?
    private var scheduled = false

    init(url: URL, onChange: @escaping () -> Void) {
        self.url = url
        self.onChange = onChange
        start()
    }

    var isRunning: Bool { source != nil }

    func start() {
        stop()
        let fd = open(url.path, O_EVTONLY)
        guard fd >= 0 else { return }
        let s = DispatchSource.makeFileSystemObjectSource(fileDescriptor: fd, eventMask: [.write, .rename, .delete], queue: .main)
        s.setEventHandler { [weak self, weak s] in
            guard let self, let s else { return }
            if !s.data.isDisjoint(with: [.rename, .delete]) {
                self.stop()   // the folder itself moved or vanished: the safety poll reopens it
                return
            }
            guard !self.scheduled else { return }
            self.scheduled = true
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { [weak self] in
                guard let self else { return }
                self.scheduled = false
                self.onChange()
            }
        }
        s.setCancelHandler { close(fd) }
        s.resume()
        source = s
    }

    func stop() {
        source?.cancel()
        source = nil
    }

    deinit { source?.cancel() }
}

// MARK: - Python helper (deye_ctl.py) and shell

enum HelperError: LocalizedError {
    case failed(String)
    case skipped
    var errorDescription: String? {
        switch self {
        case .failed(let s): return s
        case .skipped: return "вже виконується"
        }
    }
}

enum Helper {
    static func run(_ dir: URL, _ args: [String], timeout: TimeInterval) async throws -> [String: Any] {
        let python = dir.appendingPathComponent(".venv/bin/python").path
        let script = dir.appendingPathComponent("deye_ctl.py").path
        return try await withCheckedThrowingContinuation { cont in
            DispatchQueue.global(qos: .utility).async {
                let r = Shell.run(python, [script] + args, cwd: dir, timeout: timeout)
                let line = r.stdout.split(separator: "\n").last.map(String.init) ?? ""
                let obj = (try? JSONSerialization.jsonObject(with: Data(line.utf8))) as? [String: Any]
                // "error": null means no error (deye_ctl latest always sends the key)
                let err = (obj?["error"] as? String).flatMap { $0.isEmpty ? nil : $0 }
                if let obj, r.status == 0, err == nil {
                    cont.resume(returning: obj)
                } else {
                    let msg = err
                        ?? (r.status == -2 ? "немає відповіді за \(Int(timeout)) с" : nil)
                        ?? r.stderr.split(separator: "\n").last.map(String.init)
                        ?? (obj == nil ? "некоректна відповідь помічника" : "помилка \(r.status)")
                    cont.resume(throwing: HelperError.failed(msg))
                }
            }
        }
    }
}

enum Shell {
    struct Result { let status: Int32; let stdout: String; let stderr: String }

    /// Thread-safe buffers for the two pipe readers.
    private final class Output: @unchecked Sendable {
        private let lock = NSLock()
        private var out = Data(), err = Data()
        func set(out d: Data) { lock.lock(); out = d; lock.unlock() }
        func set(err d: Data) { lock.lock(); err = d; lock.unlock() }
        var both: (Data, Data) { lock.lock(); defer { lock.unlock() }; return (out, err) }
    }

    /// Runs a program with a hard timeout: SIGTERM, then SIGKILL 2 s later. Both pipes are drained
    /// on their own threads, so a chatty child can never block on a full pipe.
    static func run(_ exe: String, _ args: [String], cwd: URL? = nil, timeout: TimeInterval = 15) -> Result {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: exe)
        p.arguments = args
        if let cwd { p.currentDirectoryURL = cwd }
        p.standardInput = FileHandle.nullDevice
        let out = Pipe(), err = Pipe()
        p.standardOutput = out
        p.standardError = err
        do { try p.run() } catch { return Result(status: -1, stdout: "", stderr: error.localizedDescription) }
        let buf = Output()
        let group = DispatchGroup()
        group.enter()
        DispatchQueue.global(qos: .utility).async { buf.set(out: out.fileHandleForReading.readDataToEndOfFile()); group.leave() }
        group.enter()
        DispatchQueue.global(qos: .utility).async { buf.set(err: err.fileHandleForReading.readDataToEndOfFile()); group.leave() }
        if group.wait(timeout: .now() + timeout) == .timedOut {
            p.terminate()
            let until = Date().addingTimeInterval(2)
            while p.isRunning && Date() < until { usleep(50_000) }
            if p.isRunning { kill(p.processIdentifier, SIGKILL) }
            return Result(status: -2, stdout: "", stderr: "timed out")
        }
        p.waitUntilExit()
        let (o, e) = buf.both
        return Result(status: p.terminationStatus,
                      stdout: String(decoding: o, as: UTF8.self),
                      stderr: String(decoding: e, as: UTF8.self))
    }
}

// MARK: - Dialogs (AppKit, modal, always in front)

enum Dialogs {
    @MainActor
    static func confirm(title: String, message: String, ok: String) -> Bool {
        NSApp.activate(ignoringOtherApps: true)
        let a = NSAlert()
        a.messageText = title
        a.informativeText = message
        a.alertStyle = .warning
        a.addButton(withTitle: ok)
        a.addButton(withTitle: "Скасувати")
        a.buttons.last?.keyEquivalent = "\u{1b}"
        return a.runModal() == .alertFirstButtonReturn
    }

    @MainActor
    static func info(title: String, message: String) {
        NSApp.activate(ignoringOtherApps: true)
        let a = NSAlert()
        a.messageText = title
        a.informativeText = message
        a.runModal()
    }

    /// Ask for a number; nil when cancelled or invalid.
    @MainActor
    static func number(title: String, message: String, current: Int?, range: ClosedRange<Double>) -> Double? {
        NSApp.activate(ignoringOtherApps: true)
        let a = NSAlert()
        a.messageText = title
        a.informativeText = message
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 180, height: 24))
        field.stringValue = current.map(String.init) ?? ""
        a.accessoryView = field
        a.addButton(withTitle: "Далі")
        a.addButton(withTitle: "Скасувати")
        a.window.initialFirstResponder = field
        guard a.runModal() == .alertFirstButtonReturn else { return nil }
        let text = field.stringValue.replacingOccurrences(of: ",", with: ".").trimmingCharacters(in: .whitespaces)
        guard let v = Double(text), range.contains(v) else {
            info(title: title, message: "Потрібне число від \(Int(range.lowerBound)) до \(Int(range.upperBound)).")
            return nil
        }
        return v
    }
}

// MARK: - Labels and formatting

enum Labels {
    static let workModes = ["SELLING_FIRST", "ZERO_EXPORT_TO_LOAD", "ZERO_EXPORT_TO_CT"]
    static let patterns = ["BATTERY_FIRST", "LOAD_FIRST"]

    static func workMode(_ m: String?) -> String {
        switch m {
        case "SELLING_FIRST": return "Продаж у мережу"
        case "ZERO_EXPORT_TO_LOAD": return "Нуль експорту (навантаження)"
        case "ZERO_EXPORT_TO_CT": return "Нуль експорту (CT)"
        case nil: return "—"
        default: return m!
        }
    }

    static func pattern(_ p: String?) -> String {
        switch p {
        case "BATTERY_FIRST": return "Спочатку батарея"
        case "LOAD_FIRST": return "Спочатку навантаження"
        case nil: return "—"
        default: return p!
        }
    }

    static func chargeMode(_ m: String) -> String {
        switch m {
        case "test": return "Тест"
        case "on": return "Реальний"
        default: return "Вимкнено"
        }
    }
}

enum Fmt {
    static func power(_ w: Double?) -> String {
        guard let w else { return "—" }
        let a = abs(w)
        return a >= 1000 ? "\(dec(a / 1000))\u{00A0}кВт" : "\(Int(a.rounded()))\u{00A0}Вт"
    }

    /// String(format:) with a Ukrainian decimal comma: "2,2 год", "50,01 Гц".
    static func ukf(_ format: String, _ args: CVarArg...) -> String { uk(String(format: format, arguments: args)) }
    /// "2.2" → "2,2" between digits only (bot texts arrive with points).
    static func uk(_ s: String) -> String { s.replacingOccurrences(of: #"(\d)\.(\d)"#, with: "$1,$2", options: .regularExpression) }

    /// Ukrainian decimal: "1,4" (comma, fixed digits).
    static func dec(_ x: Double, _ digits: Int = 1) -> String {
        String(format: "%.\(digits)f", x).replacingOccurrences(of: ".", with: ",")
    }

    static func duration(_ s: TimeInterval) -> String {
        let m = Int(max(0, s) / 60)
        if m < 1 { return "<1 хв" }
        let h = m / 60, r = m % 60
        if h > 0 && r > 0 { return "\(h) год \(r) хв" }
        if h > 0 { return "\(h) год" }
        return "\(r) хв"
    }

    static func shortDuration(_ s: TimeInterval) -> String {
        let m = Int(max(0, s) / 60)
        if m < 60 { return "\(max(m, 1)) хв" }
        let h = m / 60, r = m % 60
        return r == 0 ? "\(h) год" : "\(h):\(String(format: "%02d", r))"
    }

    private static var formatters: [String: DateFormatter] = [:]
    private static let lock = NSLock()

    /// DateFormatter is costly to make and these run on every redraw: keep one per format and zone.
    static func formatter(_ format: String, tz: TimeZone) -> DateFormatter {
        lock.lock(); defer { lock.unlock() }
        let key = format + tz.identifier
        if let f = formatters[key] { return f }
        let f = DateFormatter()
        f.timeZone = tz
        f.dateFormat = format
        formatters[key] = f
        return f
    }

    static func time(_ d: Date, tz: TimeZone) -> String {
        formatter("HH:mm", tz: tz).string(from: d)
    }

    static func seconds(_ d: Date, tz: TimeZone) -> String {
        formatter("HH:mm:ss", tz: tz).string(from: d)
    }

    static func clock(_ d: Date, tz: TimeZone, now: Date = Date()) -> String {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = tz
        return formatter(cal.isDate(d, inSameDayAs: now) ? "HH:mm" : "dd.MM HH:mm", tz: tz).string(from: d)
    }
}

// MARK: - Alert notifications
// (power on/off notices live here too: same silent style)

/// A macOS notification when an air-raid alert starts or ends. Asks for permission the first time.
/// Only inside the installed .app (the bare binary used for --snapshot has no bundle to notify from).
enum AlertNotifier {
    static var available: Bool { Bundle.main.bundleURL.pathExtension == "app" && Bundle.main.bundleIdentifier != nil }

    /// Silent "power is back / power is off" notice. Deduplicated across restarts by the bot's `since`.
    static func grid(on: Bool, since: Date?, previous: Date?) {
        guard available, UserDefaults.standard.object(forKey: "notifyGrid") as? Bool ?? true else { return }
        let key = "\(on)-\(Int((since ?? Date()).timeIntervalSince1970 / 60))"
        guard UserDefaults.standard.string(forKey: "lastGridNotice") != key else { return }
        UserDefaults.standard.set(key, forKey: "lastGridNotice")
        let center = UNUserNotificationCenter.current()
        center.requestAuthorization(options: [.alert]) { granted, _ in
            guard granted else { return }
            let c = UNMutableNotificationContent()
            c.title = on ? "Світло є" : "Світла немає"
            if let previous {
                let d = Fmt.duration((since ?? Date()).timeIntervalSince(previous))
                c.body = on ? "Не було \(d)" : "Було \(d)"
            }
            c.sound = nil
            c.interruptionLevel = .passive
            center.add(UNNotificationRequest(identifier: "grid", content: c, trigger: nil))
        }
    }

    /// Yellow level: one passive, silent notice per warning (never a sound, never "тривога").
    static func yellow(_ a: AirAlert) {
        guard available else { return }
        let key = "yellow-\(Int((a.warn?.since ?? Date()).timeIntervalSince1970 / 60))"
        guard UserDefaults.standard.string(forKey: "lastYellowNotice") != key else { return }
        UserDefaults.standard.set(key, forKey: "lastYellowNotice")
        let center = UNUserNotificationCenter.current()
        center.requestAuthorization(options: [.alert]) { granted, _ in
            guard granted else { return }
            let c = UNMutableNotificationContent()
            c.title = a.warnText ?? "🟡 Жовтий рівень: можлива загроза"
            let t = a.threatItems.map(\.text) + (a.warn?.threats ?? [])
            if !t.isEmpty { c.body = Array(NSOrderedSet(array: t)).compactMap { $0 as? String }.joined(separator: ", ") }
            c.sound = nil
            c.interruptionLevel = .passive
            center.add(UNNotificationRequest(identifier: "air-yellow", content: c, trigger: nil))
        }
    }

    static func post(_ a: AirAlert?, started: Bool) {
        guard available, let a else { return }
        let center = UNUserNotificationCenter.current()
        center.requestAuthorization(options: [.alert]) { granted, error in
            if let error { Log.error("notify", error.localizedDescription) }
            guard granted else { return }
            let c = UNMutableNotificationContent()
            let place = a.place.isEmpty ? "" : " · \(a.place)"
            if started {
                c.title = "\(a.kindText)\(place)"
                if a.threats.isEmpty {
                    c.body = "Пройдіть в укриття"
                } else {
                    // the reason must always carry its source when it is unofficial
                    c.body = a.threats.joined(separator: ", ") + (a.threatCredit.map { "\n\($0)" } ?? "")
                }
                c.sound = nil                    // silent by choice
                c.interruptionLevel = .passive
            } else {
                c.title = "Відбій тривоги\(place)"
                c.sound = nil
                c.interruptionLevel = .passive
                c.body = a.since.map { "Тривала \(Fmt.duration(Date().timeIntervalSince($0)))" } ?? ""
            }
            center.add(UNNotificationRequest(identifier: "air-alert-\(started)", content: c, trigger: nil))
        }
    }
}
