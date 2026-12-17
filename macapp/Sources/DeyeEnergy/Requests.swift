import Foundation

// Requests to the bot are files next to state.json (mirrored up to the server). The bot keeps a
// durable inbox and reports each request in live.json "inbox": pending / applied / ignored / failed.
// JSON requests carry our own "id"; empty files are matched by name and time.

struct InboxItem: Equatable, Sendable {
    var id: String
    var name: String
    var status: String          // pending / applied / ignored / failed
    var error: String?
    var at: Date?
    var doneAt: Date?

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], let id = d["id"] as? String, let name = d["name"] as? String else { return nil }
        self.id = id
        self.name = name
        status = (d["status"] as? String) ?? "pending"
        error = (d["error"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        at = num(d["at"]).map { Date(timeIntervalSince1970: $0) }
        doneAt = num(d["done_at"]).map { Date(timeIntervalSince1970: $0) }
    }

    static func list(_ any: Any?) -> [InboxItem]? {
        guard let d = any as? [String: Any] else { return nil }
        return ((d["items"] as? [Any]) ?? []).suffix(50).compactMap(InboxItem.init)
    }
}

/// A request this app sent and has not seen the outcome of yet.
struct Outstanding: Equatable, Sendable {
    var id: String?             // JSON requests only
    var at: Date                // when it was written
}

enum Req {
    static let restore = "charge_restore.request"
    static let pause = "charge_pause.request"
    static let bands = "charge_bands.request"
    static let dismiss = "charge_bands.dismiss"
    static let rampReset = "charge_ramp_reset.request"
    static let settings = "settings.request"
    static let revert = "settings_revert.request"
    static let all = [restore, pause, bands, dismiss, rampReset, settings, revert, chargeNow, chargeNowCancel]

    /// The bot's error text, in Ukrainian where it is one of the known ones (the rest as sent).
    static func explain(_ e: String?) -> String? {
        guard let e, !e.isEmpty else { return nil }
        if e.hasPrefix("bad bands:") { return "неприпустимі кроки —" + e.dropFirst("bad bands:".count) }
        if e.contains("hold_minutes must be") { return "крок вгору має бути 1–120 хв" }
        if e == "not the current suggestion" { return "це вже не поточна пропозиція" }
        if e == "no suggestion" { return "пропозиції вже немає" }
        if e == "charge control is off" { return "керування зарядкою вимкнене" }
        if e == "no active charge-now request" { return "запиту «Зарядити зараз» уже немає" }
        return e
    }

    static func done(_ name: String) -> String {
        switch name {
        case restore: return "Бот записав ваші збережені налаштування"
        case pause: return "Бот на паузі: нічого не записує"
        case bands: return "Нові кроки зарядки застосовано"
        case dismiss: return "Пропозицію сховано"
        case rampReset: return "Бот почав підйом зарядки з 5 А"
        case settings: return "Налаштування застосовано"
        case revert: return "Зміну скасовано: попередні значення повернуто"
        case chargeNow: return "Бот прийняв «Зарядити зараз»"
        case chargeNowCancel: return "«Зарядити зараз» скасовано"
        default: return "Готово"
        }
    }
}

extension Store {
    /// Write a request atomically (temp file + rename, so the mirror never sends half a file).
    /// Refuses while the previous request of that kind is still waiting. Returns false on failure.
    @discardableResult
    func sendRequest(_ name: String, json: [String: Any]? = nil) -> Bool {
        let url = dir.appendingPathComponent(name)
        if requestPending(name) {
            show("Попередній запит ще чекає на бота", ok: false)
            return false
        }
        var body = json
        // JSON requests carry an id: the caller's (a suggestion applied as is) or a fresh one
        let id = json == nil ? nil : ((json?["id"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? UUID().uuidString.lowercased())
        if let id { body?["id"] = id }
        let data: Data
        if let body {
            guard let d = try? JSONSerialization.data(withJSONObject: body, options: [.sortedKeys]) else { return false }
            data = d
        } else {
            data = Data()
        }
        let tmp = dir.appendingPathComponent(".\(name).\(getpid()).tmp")
        do {
            try data.write(to: tmp)
            guard rename(tmp.path, url.path) == 0 else {
                try? FileManager.default.removeItem(at: tmp)
                throw CocoaError(.fileWriteUnknown)
            }
        } catch {
            Dialogs.info(title: "Не вдалося", message: "Не вдалося створити \(url.path)")
            return false
        }
        outstanding[name] = Outstanding(id: id, at: Date())
        return true
    }

    /// Resolve outcomes, then publish the per-kind pending flags the views use.
    func syncRequests() {
        resolveRequests()
        let r = requestPending(Req.restore), b = requestPending(Req.bands)
        let d = requestPending(Req.dismiss), z = requestPending(Req.rampReset)
        if r != restorePending { restorePending = r }
        if b != bandsPending { bandsPending = b }
        if d != bandsDismissed { bandsDismissed = d }
        if z != rampResetPending { rampResetPending = z }
    }

    var settingsRequestedAt: Date? { outstanding[Req.settings]?.at }
    var settingsPending: Bool { requestPending(Req.settings) }

    func requestPending(_ name: String) -> Bool {
        outstanding[name] != nil || FileManager.default.fileExists(atPath: dir.appendingPathComponent(name).path)
    }

    /// Waiting for 3 min with no sign of it in the bot's inbox: the sync to the server may be down.
    func requestLate(_ name: String) -> Bool {
        guard let o = outstanding[name], now.timeIntervalSince(o.at) > 180 else { return false }
        return inboxItem(for: name, o) == nil
    }

    func inboxItem(for name: String, _ o: Outstanding) -> InboxItem? {
        guard let items = live.inbox else { return nil }
        if let id = o.id { return items.last { $0.id == id } }
        // empty files: the bot names them by hash; the one it took after our click is ours
        return items.last { $0.name == name && ($0.at ?? .distantPast) >= o.at.addingTimeInterval(-5) }
    }

    /// From tick(): adopt request files written before this app started, and resolve finished ones.
    func resolveRequests() {
        let fm = FileManager.default
        for name in Req.all where outstanding[name] == nil {
            let url = dir.appendingPathComponent(name)
            guard let attrs = try? fm.attributesOfItem(atPath: url.path), let m = attrs[.modificationDate] as? Date else { continue }
            var id: String?
            if let data = try? Data(contentsOf: url), data.count < 1 << 20,
               let d = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] { id = d["id"] as? String }
            outstanding[name] = Outstanding(id: id, at: m)
        }
        for (name, o) in outstanding {
            if let item = inboxItem(for: name, o) {
                guard item.status != "pending" else { continue }
                outstanding[name] = nil
                switch item.status {
                case "applied":
                    show(Req.done(name), ok: true)
                    if name == Req.settings, dismissAfterSettings {   // own values applied: clear the suggestion card
                        dismissAfterSettings = false
                        if live.charge.extra.suggestedSettings != nil, !requestPending(Req.dismiss) { sendRequest(Req.dismiss) }
                    }
                case "failed":
                    if name == Req.settings { dismissAfterSettings = false }
                    show("Бот не виконав: \(Req.explain(item.error) ?? "помилка")", ok: false)
                default: show("Бот пропустив запит" + (Req.explain(item.error).map { ": \($0)" } ?? ""), ok: true)   // ignored
                }
            } else if live.inbox == nil, !fm.fileExists(atPath: dir.appendingPathComponent(name).path),
                      now.timeIntervalSince(o.at) > 20 {
                // a bot without the inbox: the file was taken, that is all we can know
                outstanding[name] = nil
                if name == Req.settings, let r = botSettings?.lastResult, let at = r.at, at >= o.at.addingTimeInterval(-1), r.ok == false {
                    show("Бот не застосував: \(r.error ?? "помилка")", ok: false)
                } else {
                    show(Req.done(name), ok: true)
                }
            }
        }
    }
}
