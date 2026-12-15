import AppKit
import UserNotifications

/// «Дзвінок у двері» on the Mac: hubcast writes door.json (+ door.jpg) into the bot folder only when someone rings
/// the Nest doorbell (through the Starling hub). The folder watcher calls check(); one notification per ring,
/// with the ring's snapshot when there is one. Never polls the doorbell itself.
enum DoorNotifier {
    private static var lastAt: Double = UserDefaults.standard.double(forKey: "lastDoorRing")

    static func check(_ dir: URL, force: Bool = false) {
        guard AlertNotifier.available, UserDefaults.standard.object(forKey: "notifyDoor") as? Bool ?? true,
              let data = try? Data(contentsOf: dir.appendingPathComponent("door.json")),
              let d = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let at = (d["at"] as? NSNumber)?.doubleValue,
              at > lastAt, Date().timeIntervalSince1970 - at < 90 else { return }
        let src = dir.appendingPathComponent("door.jpg")
        let jpgAt = ((try? FileManager.default.attributesOfItem(atPath: src.path))?[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
        if jpgAt < at - 1 && !force && Date().timeIntervalSince1970 - at < 6 {
            // the snapshot usually follows within seconds: wait for it (its own write calls check again), at most 6 s
            DispatchQueue.main.asyncAfter(deadline: .now() + 6) { check(dir, force: true) }
            return
        }
        lastAt = at
        UserDefaults.standard.set(at, forKey: "lastDoorRing")
        let name = (d["name"] as? String).map { String($0.prefix(40)) } ?? "Двері"
        let center = UNUserNotificationCenter.current()
        center.requestAuthorization(options: [.alert, .sound]) { granted, _ in
            guard granted else { return }
            let c = UNMutableNotificationContent()
            c.title = "Дзвінок у двері"
            c.body = name
            c.sound = .default
            c.interruptionLevel = .timeSensitive
            // the ring's snapshot, if hubcast already has it (a copy: the attachment is moved into the store)
            if jpgAt >= at - 1 {
                let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("door-\(Int(at)).jpg")
                try? FileManager.default.removeItem(at: tmp)
                if (try? FileManager.default.copyItem(at: src, to: tmp)) != nil,
                   let a = try? UNNotificationAttachment(identifier: "snap", url: tmp) {
                    c.attachments = [a]
                }
            }
            center.add(UNNotificationRequest(identifier: "door", content: c, trigger: nil))
        }
    }
}
