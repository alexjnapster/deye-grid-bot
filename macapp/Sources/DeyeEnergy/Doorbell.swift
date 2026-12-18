import AppKit
import UserNotifications

/// «Дзвінок у двері» on the Mac. Since Dec 18 the Orange Pi watches the Nest doorbell (Google SDM) and the server
/// bot writes door_ring.json (the ring + a small base64 snapshot), which the mirror's down stream brings into the
/// bot folder; the folder watcher calls check(). One notification per ring, with the snapshot when it is there,
/// shown only while the ring is < 60 s old; silent 00:00-06:00; «Ігнорувати» in Telegram removes it here too.
/// The older door.json (hubcast + Starling) still works the same way. Never polls the doorbell itself.
enum DoorNotifier {
    private static var lastAt: Double = UserDefaults.standard.double(forKey: "lastDoorRing")
    private static var withPhoto: Double = 0
    static let show: Double = 60

    static func check(_ dir: URL, force: Bool = false) {
        guard AlertNotifier.available, UserDefaults.standard.object(forKey: "notifyDoor") as? Bool ?? true else { return }
        let ring = read(dir.appendingPathComponent("door_ring.json"))
        let legacy = read(dir.appendingPathComponent("door.json"))
        guard let d = [ring, legacy].compactMap({ $0 }).max(by: { at($0) < at($1) }) else { return }
        let at = at(d), now = Date().timeIntervalSince1970
        let center = UNUserNotificationCenter.current()
        if (d["dismissed"] as? Bool) == true {
            center.removeDeliveredNotifications(withIdentifiers: ["door"])
            return
        }
        guard now - at < show else { return }
        var jpg: Data? = (d["jpg"] as? String).flatMap { Data(base64Encoded: $0) }
        if jpg == nil, d["jpg"] == nil {   // legacy door.json: its door.jpg beside it
            let src = dir.appendingPathComponent("door.jpg")
            let jpgAt = ((try? FileManager.default.attributesOfItem(atPath: src.path))?[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
            if jpgAt >= at - 1 { jpg = try? Data(contentsOf: src) }
        }
        if at > lastAt {
            if jpg == nil && !force && now - at < 6 {
                // the snapshot usually follows within seconds: wait for it (its own write calls check again), at most 6 s
                DispatchQueue.main.asyncAfter(deadline: .now() + 6) { check(dir, force: true) }
                return
            }
        } else if !(at == lastAt && jpg != nil && withPhoto < at) {
            return   // already shown (with its photo, or no photo has come yet)
        }
        lastAt = at
        if jpg != nil { withPhoto = at }
        UserDefaults.standard.set(at, forKey: "lastDoorRing")
        let name = (d["name"] as? String).map { String($0.prefix(40)) } ?? "Двері"
        let quiet = (d["quiet"] as? Bool) ?? false
        center.requestAuthorization(options: [.alert, .sound]) { granted, _ in
            guard granted else { return }
            let c = UNMutableNotificationContent()
            c.title = "Дзвінок у двері"
            c.body = name
            c.sound = quiet ? nil : .default
            c.interruptionLevel = quiet ? .passive : .timeSensitive
            if let jpg {
                let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("door-\(Int(at)).jpg")
                try? FileManager.default.removeItem(at: tmp)
                if (try? jpg.write(to: tmp)) != nil, let a = try? UNNotificationAttachment(identifier: "snap", url: tmp) {
                    c.attachments = [a]
                }
            }
            center.add(UNNotificationRequest(identifier: "door", content: c, trigger: nil))   // same id: the photo replaces
            DispatchQueue.main.asyncAfter(deadline: .now() + max(1, show - (Date().timeIntervalSince1970 - at))) {
                center.removeDeliveredNotifications(withIdentifiers: ["door"])   // the card is gone after 60 s
            }
        }
    }

    private static func read(_ url: URL) -> [String: Any]? {
        guard let data = try? Data(contentsOf: url) else { return nil }
        return try? JSONSerialization.jsonObject(with: data) as? [String: Any]
    }

    private static func at(_ d: [String: Any]) -> Double { (d["at"] as? NSNumber)?.doubleValue ?? 0 }
}
