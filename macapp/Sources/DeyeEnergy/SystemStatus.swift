import SwiftUI

/// The home system at a glance, under the bot row: the server bot, this Mac's mirror, who stands by if the server
/// goes quiet (this Mac, or the Orange Pi first), and where the Nest Hub caster runs. Read from files that already
/// exist, written by the parts themselves; nothing here asks the network:
///   watchdog.json              cloud/watchdog.py's last round (every 2 min): per part ok/detail/at
///   .cloud-mirror/status.json  the mirror's last good pull and its failover state ("standby", "leading", …)
///   cloud/orangepi.txt         present: the Orange Pi is the first standby (the Mac waits behind it)
///   hubcast_url.txt            where hubcast runs (absent: this Mac)
/// A part shows «застаріло» (grey) when the watchdog has not looked for 6 min, never a stale green. Tap for details.
struct SystemSnapshot: Equatable {
    enum State: Equatable { case ok, warn, down, unknown }
    struct Part: Equatable, Identifiable {
        let id: String
        let title: String       // «Бот», «Mac», «Резерв», «Hub»
        let symbol: String
        let state: State
        let line: String        // one short Ukrainian line for the details
    }
    var parts: [Part] = []
    var checked: Date?

    static let staleAfter: TimeInterval = 6 * 60

    /// Pure: the files' contents in, the row out (tested without a panel).
    static func make(watchdog: [String: Any]?, mirror: [String: Any]?, piTarget: String?, hubcastURL: String?, now: Date) -> SystemSnapshot {
        var s = SystemSnapshot()
        let checked = (watchdog?["checked"] as? Double).map { Date(timeIntervalSince1970: $0) }
        s.checked = checked
        let fresh = checked.map { now.timeIntervalSince($0) < staleAfter } ?? false
        let parts = watchdog?["parts"] as? [String: [String: Any]] ?? [:]
        func state(_ key: String) -> State {
            guard fresh, let p = parts[key] else { return .unknown }
            if let ok = p["ok"] as? Bool { return ok ? .ok : ((p["fails"] as? Int ?? 1) >= 2 ? .down : .warn) }
            return .unknown   // ok: null = not checked (no internet)
        }
        func ago(_ key: String) -> String {
            guard let at = parts[key]?["at"] as? Double else { return "" }
            let m = Int(max(0, now.timeIntervalSince1970 - at) / 60)
            return m < 1 ? "щойно" : "\(m) хв тому"
        }
        let staleNote = checked == nil ? "сторож ще не перевіряв" : "сторож не перевіряв \(Int(now.timeIntervalSince(checked!) / 60)) хв"

        // The server bot: its version from the watchdog's detail («bot active, v2026.12.18.9, …»).
        let botDetail = parts["server_bot"]?["detail"] as? String ?? ""
        let version = botDetail.range(of: #"v\d{4}\.\d{2}\.\d{2}\.\d+"#, options: .regularExpression).map { String(botDetail[$0].dropFirst()) }
        let bs = state("server_bot")
        s.parts.append(Part(id: "bot", title: "Бот", symbol: "server.rack", state: bs,
            line: bs == .unknown ? "Бот на сервері: \(staleNote)"
                : bs == .ok ? "Бот на сервері працює" + (version.map { " · \($0)" } ?? "") + " · перевірено \(ago("server_bot"))"
                : "Бот на сервері: проблема · \(ago("server_bot"))"))

        // This Mac's mirror: its own heartbeat counts even when the watchdog is late.
        let okAt = (mirror?["ok"] as? Double).map { Date(timeIntervalSince1970: $0) }
        let mAge = okAt.map { now.timeIntervalSince($0) }
        let ms: State = mAge.map { $0 < 300 ? .ok : $0 < 900 ? .warn : .down } ?? state("mirror")
        s.parts.append(Part(id: "mirror", title: "Mac", symbol: "arrow.triangle.2.circlepath", state: ms,
            line: mAge.map { "Синхронізація Mac із сервером: " + ($0 < 60 ? "щойно" : "\(Int($0 / 60)) хв тому") }
                ?? "Синхронізація Mac: \(staleNote)"))

        // Standby: who takes over if the server goes quiet.
        let fo = (mirror?["failover"] as? String ?? "").lowercased()
        let pi = !(piTarget ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        let leading = fo == "leading"
        let rs: State = leading ? .warn : fo.isEmpty && !pi ? .unknown : .ok
        let who = pi ? "спершу Orange Pi, потім Mac" : "Mac"
        s.parts.append(Part(id: "standby", title: "Резерв", symbol: pi ? "cpu" : "laptopcomputer", state: rs,
            line: leading ? "Сервер мовчить: бота веде цей Mac" : "Резерв, якщо сервер замовкне: \(who)"))

        // The Nest Hub caster.
        let host = URL(string: (hubcastURL ?? "").trimmingCharacters(in: .whitespacesAndNewlines))?.host
        let onMac = host == nil || ["127.0.0.1", "localhost", "::1"].contains(host!)
        let place = onMac ? "на цьому Mac" : "на Orange Pi (\(host!))"
        let hs = state("hubcast")
        s.parts.append(Part(id: "hub", title: "Hub", symbol: "tv", state: hs,
            line: hs == .unknown ? "Показ на Nest Hub \(place): \(staleNote)"
                : "Показ на Nest Hub \(place): " + (hs == .ok ? "працює" : "не відповідає") + " · \(ago("hubcast"))"))
        return s
    }

    var worst: State {
        parts.contains { $0.state == .down } ? .down : parts.contains { $0.state == .warn } ? .warn
            : parts.allSatisfy { $0.state == .ok } ? .ok : .unknown
    }
}

extension SystemSnapshot.State {
    var color: Color {
        switch self {
        case .ok: return Palette.green
        case .warn: return Palette.orange
        case .down: return Palette.red
        case .unknown: return .secondary
        }
    }
    var word: String {
        switch self {
        case .ok: return "добре"
        case .warn: return "увага"
        case .down: return "не працює"
        case .unknown: return "невідомо"
        }
    }
}

/// Compact row of four status chips; tap opens one line per part.
struct SystemStatusRow: View {
    @EnvironmentObject var store: Store
    @State private var loaded: SystemSnapshot?
    @State private var open = ProcessInfo.processInfo.environment["DEYE_STATUS_OPEN"] == "1"   // design snapshots

    var body: some View {
        let snap = loaded ?? SystemStatusRow.load(store.dir, now: store.now)   // first frame already filled
        VStack(alignment: .leading, spacing: Space.s) {
            Button { withAnimation(.snappy(duration: 0.25)) { open.toggle() } } label: {
                HStack(spacing: Space.xs) {
                    ForEach(snap.parts) { p in
                        HStack(spacing: 5) {
                            Circle().fill(p.state.color).frame(width: 6, height: 6)
                            Text(p.title).font(.caption2.weight(.medium)).lineLimit(1).fixedSize()
                        }
                        .padding(.horizontal, 8).padding(.vertical, 4)
                        .background(Capsule().fill(p.state.color.opacity(p.state == .unknown ? 0.08 : 0.14)))
                        .help(p.line)
                    }
                    Spacer(minLength: 0)
                    Image(systemName: "chevron.down").font(.caption2.weight(.semibold)).foregroundStyle(.secondary)
                        .rotationEffect(.degrees(open ? 180 : 0))
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Стан системи: " + snap.parts.map { "\($0.title) \($0.state.word)" }.joined(separator: ", "))
            .accessibilityHint(open ? "Сховати подробиці" : "Показати подробиці")

            if open {
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(snap.parts) { p in
                        HStack(alignment: .firstTextBaseline, spacing: Space.s) {
                            Image(systemName: p.symbol).font(.caption).foregroundStyle(p.state.color).frame(width: 16)
                            Text(p.line).font(.caption).fixedSize(horizontal: false, vertical: true).monospacedDigit()
                        }
                    }
                }
                .transition(.opacity.combined(with: .move(edge: .top)))
            }
        }
        .padding(.horizontal, Space.m).padding(.vertical, Space.s)
        .background(RoundedRectangle(cornerRadius: Radius.inner + 2, style: .continuous).fill(Palette.card))
        .task(id: store.dir) {
            // a few small local files, every 30 s while the panel shows (the watchdog writes every 2 min)
            while !Task.isCancelled {
                loaded = SystemStatusRow.load(store.dir, now: Date())
                try? await Task.sleep(nanoseconds: 30_000_000_000)
            }
        }
    }

    static func load(_ dir: URL, now: Date) -> SystemSnapshot {
        func json(_ rel: String) -> [String: Any]? {
            (try? Data(contentsOf: dir.appendingPathComponent(rel))).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
        }
        func text(_ rel: String) -> String? {
            (try? String(contentsOf: dir.appendingPathComponent(rel), encoding: .utf8)).flatMap { $0.split(whereSeparator: \.isNewline).first.map(String.init) }
        }
        return SystemSnapshot.make(watchdog: json("watchdog.json"), mirror: json(".cloud-mirror/status.json"),
                                   piTarget: text("cloud/orangepi.txt"), hubcastURL: text("hubcast_url.txt"), now: now)
    }
}
