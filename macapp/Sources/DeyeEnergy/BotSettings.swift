import AppKit
import Foundation

// "Налаштування бота": the bot publishes its settings as a schema (settings.json next to live.json,
// mirrored down from the server). The app shows whatever the schema lists, stages edits, and applies
// them only after a confirm, by writing settings.request; the bot answers in settings.json last_result.

/// A setting's value, kept in the JSON type the bot used.
enum SettingValue: Equatable, Hashable, Sendable {
    case number(Double)
    case bool(Bool)
    case text(String)
    case null

    init(_ any: Any?) {
        switch any {
        case let n as NSNumber:
            // JSON true/false and 1/0 are both NSNumber: only CFBoolean is a bool
            if CFGetTypeID(n) == CFBooleanGetTypeID() { self = .bool(n.boolValue) }
            else if let v = num(n.doubleValue) { self = .number(v) } else { self = .null }
        case let b as Bool: self = .bool(b)
        case let s as String: self = .text(s)
        default: self = .null
        }
    }

    /// For JSONSerialization; whole numbers go out as integers.
    var json: Any {
        switch self {
        case .number(let d): return d == d.rounded() && abs(d) < 1e15 ? Int(d) as Any : d as Any
        case .bool(let b): return b
        case .text(let s): return s
        case .null: return NSNull()
        }
    }

    var double: Double? { if case .number(let d) = self { return d }; return nil }
    var bool: Bool? { if case .bool(let b) = self { return b }; return nil }
    var string: String? { if case .text(let s) = self { return s }; return nil }
}

struct SettingOption: Equatable, Hashable, Sendable {
    let value: SettingValue
    let title: String
}

struct SettingItem: Identifiable, Equatable, Sendable {
    enum Kind: String, Sendable { case number, bool, `enum`, time, text }

    let key: String
    let title: String
    let help: String?
    let kind: Kind
    let value: SettingValue
    let def: SettingValue?
    let min: Double?
    let max: Double?
    let step: Double?
    let unit: String?
    let options: [SettingOption]
    let affectsInverter: Bool
    let danger: Bool
    let restart: Bool           // the bot restarts to apply it
    var id: String { key }

    /// QUIET_HOURS-style "HH:MM-HH:MM" text (or empty = off): shown as two time pickers.
    var isTimeRange: Bool {
        guard kind == .text else { return false }
        if key.uppercased().contains("HOURS") { return true }
        return value.string.map { $0.range(of: #"^\d{2}:\d{2}-\d{2}:\d{2}$"#, options: .regularExpression) != nil } ?? false
    }

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], let key = d["key"] as? String, !key.isEmpty,
              let kind = Kind(rawValue: (d["type"] as? String) ?? "") else { return nil }
        self.key = key
        self.kind = kind
        title = (d["title"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? key
        let given = (d["help"] as? String).flatMap { $0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : $0 }
        // AUTO off only pauses the bot now: nothing is written, the owner's settings stay
        let fallback: [String: String] = [   // settings the bot sends without an explanation
            "GRID_HARD_TO_MIN": "Якщо напруга падає нижче жорсткого порогу, ліміт мережі одразу стає 1 кВт, а не −1 кВт.",
            "GRID_SOFT_WAIT_MIN": "Скільки чекати на 1 кВт після просідання чи відключення, перш ніж піднімати ліміт.",
        ]
        help = key.uppercased() != "AUTO" ? (given ?? fallback[key]) : "Вимкнено = ручний режим (бот зупиняється, нічого не записує). Записати збережені налаштування назад: «Повернути мої налаштування» на вкладці «Зарядка»."
        value = SettingValue(d["value"])
        def = d.keys.contains("default") ? SettingValue(d["default"]) : nil
        min = num(d["min"])
        max = num(d["max"])
        step = num(d["step"]).flatMap { $0 > 0 ? $0 : nil }
        unit = (d["unit"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        options = ((d["options"] as? [Any]) ?? []).compactMap { o in
            guard let o = o as? [String: Any] else { return nil }
            let v = SettingValue(o["value"])
            guard v != .null else { return nil }
            var title = (o["title"] as? String) ?? "\(o["value"] ?? "")"
            if key == "CHARGE_STRATEGY", case .text(let raw) = v {   // the widget's short labels for the charging mode
                title = ["voltage": "За напругою (струм)", "grid_dry": "Ліміт мережі — тест", "grid_limit": "Ліміт мережі"][raw] ?? title
            }
            return SettingOption(value: v, title: title)
        }
        affectsInverter = (d["affects_inverter"] as? Bool) ?? false
        danger = (d["danger"] as? Bool) ?? false
        restart = (d["restart"] as? Bool) ?? false
        if kind == .enum && options.isEmpty { return nil }
    }

    /// The value to write, or nil when it is not allowed. Numbers are clamped to min...max and
    /// snapped to the step; nothing outside the schema ever leaves the app.
    func sanitize(_ v: SettingValue) -> SettingValue? {
        switch kind {
        case .number:
            guard var d = v.double, d.isFinite else { return nil }
            if let step {
                let base = min ?? 0
                d = base + ((d - base) / step).rounded() * step
            }
            if let min { d = Swift.max(d, min) }
            if let max { d = Swift.min(d, max) }
            d = (d * 1e6).rounded() / 1e6
            return .number(d)
        case .bool:
            return v.bool.map(SettingValue.bool)
        case .enum:
            return options.contains { $0.value == v } ? v : nil
        case .time:
            guard let s = v.string, s.range(of: #"^([01]\d|2[0-3]):[0-5]\d$"#, options: .regularExpression) != nil else { return nil }
            return v
        case .text:
            guard let s = v.string else { return nil }
            let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
            if isTimeRange && !t.isEmpty {
                let ok = t.range(of: #"^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$"#, options: .regularExpression) != nil
                return ok ? .text(t) : nil
            }
            return t.count <= 500 ? .text(t) : nil
        }
    }

    /// "6.3 кВт", "увімк.", option title, "22:00".
    func format(_ v: SettingValue) -> String {
        switch v {
        case .null: return "—"
        case .bool(let b): return b ? "увімк." : "вимк."
        case .number(let d):
            if let o = options.first(where: { $0.value == v }) { return o.title }
            let decimals = step.map { s -> Int in
                s >= 1 ? 0 : Swift.min(3, Int((-log10(s)).rounded(.up)))
            } ?? (d == d.rounded() ? 0 : 2)
            let n = String(format: "%.\(decimals)f", d)
            return unit.map { "\(n) \($0)" } ?? n
        case .text(let s):
            if let o = options.first(where: { $0.value == v }) { return o.title }
            if kind == .text && s.isEmpty { return isTimeRange ? "вимк." : "(порожньо)" }
            if isTimeRange { return s.replacingOccurrences(of: "-", with: "–") }
            return s
        }
    }
}

struct SettingGroup: Identifiable, Equatable, Sendable {
    let id: String
    let title: String
    let icon: String
    let items: [SettingItem]
}

struct BotSettings: Equatable, Sendable {
    struct Result: Equatable, Sendable {
        var ok: Bool?
        var error: String?
        var at: Date?
        var changed: [String] = []
    }

    var version: Int?
    var updated: Date?
    var groups: [SettingGroup] = []
    var lastResult: Result?

    func item(_ key: String) -> SettingItem? {
        for g in groups { if let i = g.items.first(where: { $0.key == key }) { return i } }
        return nil
    }

    /// nil when the file is missing, too big or not a settings schema (keep what we had then).
    nonisolated static func parse(_ url: URL) -> BotSettings? {
        let size = (try? FileManager.default.attributesOfItem(atPath: url.path))?[.size] as? Int ?? 0
        guard size > 0, size < 4 << 20, let data = try? Data(contentsOf: url),
              let d = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let groups = d["groups"] as? [Any] else { return nil }
        var s = BotSettings()
        s.version = num(d["version"]).map { Int($0) }
        s.updated = num(d["updated"]).map { Date(timeIntervalSince1970: $0) }
        var seen = Set<String>()
        s.groups = groups.prefix(64).compactMap { g in
            guard let g = g as? [String: Any] else { return nil }
            let items = ((g["items"] as? [Any]) ?? []).prefix(200).compactMap(SettingItem.init)
                .filter { seen.insert($0.key).inserted }   // a key appears once
            guard !items.isEmpty else { return nil }
            let id = (g["id"] as? String) ?? UUID().uuidString
            return SettingGroup(id: id, title: (g["title"] as? String) ?? id,
                                icon: (g["icon"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? "gearshape", items: items)
        }
        if let r = d["last_result"] as? [String: Any] {
            s.lastResult = Result(ok: r["ok"] as? Bool, error: (r["error"] as? String).flatMap { $0.isEmpty ? nil : $0 },
                                  at: num(r["at"]).map { Date(timeIntervalSince1970: $0) },
                                  changed: ((r["changed"] as? [Any]) ?? []).compactMap { "\($0)" })
        }
        return s
    }
}

// MARK: - Store: load, stage, apply

extension Store {
    static let settingsFile = "settings.json"
    static let settingsRequestFile = "settings.request"

    /// Called from tick(): re-read settings.json only when it changed; resolve a pending request.
    func loadBotSettings() {
        let m = mtime(Self.settingsFile)
        if m == nil {
            if botSettingsMissing == false { botSettingsMissing = true }
            return
        }
        guard !botSettingsParsing, m != botSettingsMTime else { return }
        botSettingsParsing = true
        let url = dir.appendingPathComponent(Self.settingsFile)
        Task.detached(priority: .utility) {
            let r = BotSettings.parse(url)
            await MainActor.run {
                self.botSettingsParsing = false
                if self.botSettingsMissing { self.botSettingsMissing = false }
                guard let r else { return }   // half-written: next change
                self.botSettingsMTime = m
                if r != self.botSettings { self.botSettings = r }
                // drop staged edits that now match the bot's value or whose item is gone
                let edits = self.botEdits.filter { k, v in r.item(k).map { $0.value != v } ?? false }
                if edits != self.botEdits { self.botEdits = edits }
                self.syncRequests()
            }
        }
    }

    /// Combinations the bot refuses (it rejects the whole request): checked on the staged values.
    /// key -> message, shown under that row; Apply stays off while any is there.
    static let comboRules: [(a: String, op: String, b: String)] = [
        ("CHARGE_FLOOR_VOLTS", "<=", "CHARGE_UP_VOLTS"),
        ("CHARGE_HARD_VOLTS", "<", "CHARGE_FLOOR_VOLTS"),
        ("CHARGE_MIN_AMPS", "<", "CHARGE_MAX_AMPS"),
    ]

    var comboProblems: [String: String] {
        guard let s = botSettings else { return [:] }
        var out: [String: String] = [:]
        for r in Self.comboRules {
            guard let ia = s.item(r.a), let ib = s.item(r.b),
                  let a = staged(ia).double, let b = staged(ib).double else { continue }
            let ok = r.op == "<" ? a < b : a <= b
            if !ok {
                let key = botEdits[r.a] != nil || botEdits[r.b] == nil ? r.a : r.b
                out[key] = "«\(ia.title)» має бути \(r.op == "<" ? "менше" : "не більше"), ніж «\(ib.title)» (\(ib.format(.number(b))))"
            }
        }
        return out
    }

    func stage(_ item: SettingItem, _ v: SettingValue) {
        guard let s = item.sanitize(v) else { NSSound.beep(); return }
        if s == item.value { botEdits[item.key] = nil } else { botEdits[item.key] = s }
    }

    func staged(_ item: SettingItem) -> SettingValue { botEdits[item.key] ?? item.value }

    func discardBotEdits() { botEdits = [:] }

    /// Confirm every change (old → new), then write settings.request for the bot.
    func applyBotEdits() {
        guard busy == nil, !settingsPending, let schema = botSettings, !botEdits.isEmpty else { return }
        if let p = comboProblems.values.first {
            Dialogs.info(title: "Так бот не прийме", message: p)
            return
        }
        var changes: [String: Any] = [:]
        var lines: [String] = []
        var risky = false
        var restarts = false
        var notes: [String] = []
        for g in schema.groups {
            for item in g.items {
                guard let v = botEdits[item.key] else { continue }
                guard let safe = item.sanitize(v) else {   // last guard before anything is written
                    Dialogs.info(title: "Неприпустиме значення", message: "\(item.title): \(item.format(v))")
                    return
                }
                changes[item.key] = safe.json
                lines.append("• \(item.title): \(item.format(item.value)) → \(item.format(safe))")
                let autoOff = item.key.uppercased() == "AUTO" && safe == .bool(false)   // a pause: writes nothing
                if (item.affectsInverter || item.danger) && !autoOff { risky = true }
                if item.restart { restarts = true }
                if item.key.uppercased() == "AUTO" || item.key.uppercased().hasSuffix("_AUTO"), safe == .bool(false) {
                    notes.append("Ручний режим (бот зупиняється, нічого не записує): на інверторі лишаються поточні налаштування. Записати збережені — окрема кнопка «Повернути мої налаштування».")
                }
            }
        }
        guard !changes.isEmpty else { botEdits = [:]; return }
        var warning = risky ? "Бот змінить налаштування справжнього інвертора." : nil
        if !notes.isEmpty { warning = ([warning].compactMap { $0 } + notes).joined(separator: "\n") }
        if restarts { lines.append("\nБот перезапуститься, щоб застосувати це (≈ 10 с).") }
        guard Dialogs.confirmList(title: changes.count == 1 ? "Застосувати зміну?" : "Застосувати \(Plural.changes(changes.count))?",
                                  warning: warning, lines: lines,
                                  footer: "Бот застосує їх протягом хвилини і відповість тут і в Telegram.",
                                  ok: "Застосувати") else { return }
        let body: [String: Any] = ["changes": changes, "requested_at": Date().timeIntervalSince1970]
        if sendRequest(Req.settings, json: body) {
            syncRequests()
            show("Надіслано боту: \(Plural.changes(changes.count))", ok: true)
        }
    }
}

extension Dialogs {
    /// A confirm with a list of changes and an optional bold warning above it.
    @MainActor
    static func confirmList(title: String, warning: String?, lines: [String], footer: String, ok: String) -> Bool {
        NSApp.activate(ignoringOtherApps: true)
        let a = NSAlert()
        a.messageText = title
        a.informativeText = footer
        a.alertStyle = warning == nil ? .warning : .critical
        let text = NSMutableAttributedString()
        if let warning {
            text.append(NSAttributedString(string: "⚠︎ " + warning + "\n\n", attributes: [
                .font: NSFont.boldSystemFont(ofSize: NSFont.systemFontSize), .foregroundColor: NSColor.systemRed]))
        }
        text.append(NSAttributedString(string: lines.joined(separator: "\n"), attributes: [
            .font: NSFont.monospacedDigitSystemFont(ofSize: NSFont.smallSystemFontSize, weight: .regular),
            .foregroundColor: NSColor.labelColor]))
        let field = NSTextField(labelWithAttributedString: text)
        field.preferredMaxLayoutWidth = 320
        field.lineBreakMode = .byWordWrapping
        field.maximumNumberOfLines = 0
        field.frame = NSRect(origin: .zero, size: field.fittingSize)
        a.accessoryView = field
        a.addButton(withTitle: ok)
        a.addButton(withTitle: "Скасувати")
        a.buttons.last?.keyEquivalent = "\u{1b}"
        return a.runModal() == .alertFirstButtonReturn
    }
}

extension Store {
    /// The appliance hint shows only while the owner keeps APPLIANCE_HINTS on (off or unknown: hidden).
    var applianceHintsOn: Bool {
        guard let s = botSettings else { return false }
        for g in s.groups { if let i = g.items.first(where: { $0.key == "APPLIANCE_HINTS" }) { return i.value == .bool(true) } }
        return false
    }
}
