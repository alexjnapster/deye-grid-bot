import AppKit
import SwiftUI

/// Live on home Wi-Fi: livelan.py on this Mac (http://127.0.0.1:8792, token livelan_token.txt in the bot folder).
/// While the panel is on screen the widget keeps one Server-Sent Events stream open (/live/energy/stream): livelan then
/// reads the inverter every second over the home Wi-Fi (read only) and sends the numbers. Panel hidden: nothing open,
/// livelan stops reading. No livelan here (no token file): the card stays hidden, the panel is as before.
@MainActor
final class LiveLAN: ObservableObject {
    struct Snap: Equatable {
        var source = "cloud"
        var at: Date?
        var soc, batteryW, gridV, gridHz, loadW, pvW, battV, battA, battTemp: Double?
        var live = false
        var verified = false
        var fromCloud: [String] = []

        init() {}
        init?(_ d: [String: Any]) {
            guard let s = d["source"] as? String else { return nil }
            source = s
            at = num(d["at"]).map { Date(timeIntervalSince1970: $0) }
            soc = num(d["soc"]); batteryW = num(d["battery_w"]); gridV = num(d["grid_v"]); gridHz = num(d["grid_hz"])
            loadW = num(d["load_w"]); pvW = num(d["pv_w"]); battV = num(d["batt_v"]); battA = num(d["batt_a"])
            battTemp = num(d["batt_temp"])
            live = d["live"] as? Bool ?? false
            verified = d["verified"] as? Bool ?? false
            fromCloud = d["from_cloud"] as? [String] ?? []
        }
        var isLocal: Bool { source == "local" }
    }

    static private var instances: [String: LiveLAN] = [:]
    static func shared(_ dir: URL) -> LiveLAN {
        if let x = instances[dir.path] { return x }
        let x = LiveLAN(dir: dir)
        instances[dir.path] = x
        return x
    }

    @Published private(set) var snap: Snap?
    @Published private(set) var reachable: Bool?        // nil: not tried yet
    @Published private(set) var updated: Date?
    let dir: URL
    let base: URL
    private var task: Task<Void, Never>?

    init(dir: URL) {
        self.dir = dir
        let env = ProcessInfo.processInfo.environment["DEYE_LIVELAN_URL"]
        base = URL(string: env ?? UserDefaults.standard.string(forKey: "livelanURL") ?? "http://127.0.0.1:8792")!
    }

    /// livelan installed here (its token file exists).
    var installed: Bool { token != nil }

    var token: String? {
        let k = (try? String(contentsOf: dir.appendingPathComponent("livelan_token.txt"), encoding: .utf8))?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return (k?.count ?? 0) < 16 || (k?.count ?? 0) > 200 ? nil : k
    }

    /// The player page for one camera (embedded: video only; the token is swapped for a cookie by a redirect).
    func playerURL(stream: String, sd: Bool = true, sound: Bool = true) -> URL? {
        guard let k = token, var c = URLComponents(url: base.appendingPathComponent("live/player"), resolvingAgainstBaseURL: false)
        else { return nil }
        c.queryItems = [URLQueryItem(name: "cam", value: stream), URLQueryItem(name: "embed", value: "1"),
                        URLQueryItem(name: "q", value: sd ? "sd" : "hd"), URLQueryItem(name: "sound", value: sound ? "1" : "0"),
                        URLQueryItem(name: "k", value: k)]
        return c.url
    }

    /// Panel shown: keep the SSE stream open (reconnecting every 5 s while livelan doesn't answer).
    func start() {
        guard task == nil, installed else { return }
        task = Task { [weak self] in
            while !Task.isCancelled {
                await self?.stream()
                try? await Task.sleep(nanoseconds: 5_000_000_000)
            }
        }
    }

    func stop() {
        task?.cancel()
        task = nil
    }

    private func stream() async {
        guard let k = token else { return }
        var req = URLRequest(url: base.appendingPathComponent("live/energy/stream"))
        req.setValue(k, forHTTPHeaderField: "X-Live-Token")
        req.timeoutInterval = 6                          // one event a second; silence this long = gone
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 6
        cfg.urlCache = nil
        let session = URLSession(configuration: cfg)
        defer { session.invalidateAndCancel() }
        do {
            let (bytes, r) = try await session.bytes(for: req)
            guard (r as? HTTPURLResponse)?.statusCode == 200 else { throw URLError(.userAuthenticationRequired) }
            for try await line in bytes.lines {
                if Task.isCancelled { break }
                guard line.hasPrefix("data: "),
                      let d = try? JSONSerialization.jsonObject(with: Data(line.dropFirst(6).utf8)) as? [String: Any],
                      let s = Snap(d) else { continue }
                if s != snap { snap = s }
                updated = Date()
                if reachable != true { reachable = true }
            }
        } catch {
            if !Task.isCancelled { reachable = false }
        }
    }

    /// --snapshot renders: one synchronous read (localhost, short timeout).
    func loadForSnapshot() {
        guard let k = token else { return }
        var req = URLRequest(url: base.appendingPathComponent("live/energy"), timeoutInterval: 3)
        req.setValue(k, forHTTPHeaderField: "X-Live-Token")
        let sem = DispatchSemaphore(value: 0)
        var got: [String: Any]?
        URLSession.shared.dataTask(with: req) { data, r, _ in
            if (r as? HTTPURLResponse)?.statusCode == 200, let data {
                got = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
            }
            sem.signal()
        }.resume()
        _ = sem.wait(timeout: .now() + 4)
        if let d = got, let s = Snap(d) { snap = s; reachable = true; updated = Date() } else { reachable = false }
    }
}

/// The «Наживо» card under the hero: second-by-second numbers from the home Wi-Fi when livelan answers,
/// labelled with their source and age; otherwise one line saying live is only on the home Wi-Fi and the
/// panel shows the cloud. Hidden when livelan isn't installed on this Mac.
struct LiveEnergyStrip: View {
    @EnvironmentObject var store: Store
    @ObservedObject private var lan: LiveLAN

    init(dir: URL) { _lan = ObservedObject(wrappedValue: LiveLAN.shared(dir)) }

    var body: some View {
        Group {
            if lan.installed {
                TimelineView(.periodic(from: .now, by: 1)) { ctx in
                    content(now: ctx.date)
                }
                .card()
            }
        }
        .task(id: store.panelVisible) {
            if PanelView.uncapped { if lan.reachable == nil { lan.loadForSnapshot() }; return }
            if store.panelVisible { lan.start() } else { lan.stop() }
        }
        .onDisappear { lan.stop() }
    }

    @ViewBuilder
    func content(now: Date) -> some View {
        let s = lan.snap
        let fresh = lan.reachable == true && (PanelView.uncapped || (lan.updated.map { now.timeIntervalSince($0) < 8 } ?? false))
        VStack(alignment: .leading, spacing: Space.s) {
            HStack(alignment: .firstTextBaseline, spacing: Space.s) {
                SectionTitle(text: "Наживо", symbol: "dot.radiowaves.left.and.right")
                Spacer(minLength: Space.s)
                sourcePill(s, fresh: fresh, now: now)
            }
            if fresh, let s, s.isLocal {
                Grid(alignment: .leading, horizontalSpacing: Space.m, verticalSpacing: 6) {
                    GridRow {
                        cell("Батарея", s.soc.map { "\(Int($0.rounded())) %" }, Palette.soc(s.soc))
                        cell(batteryCaption(s.batteryW), s.batteryW.map { Fmt0.watts(abs($0)) }, Palette.battery)
                        cell("Мережа", s.gridV.map { "\(Int($0.rounded())) В" }, Palette.volt(s.gridV),
                             sub: s.gridHz.flatMap { $0 > 1 ? String(format: "%.2f Гц", $0) : nil })
                    }
                    GridRow {
                        cell("Батарея, В · А", s.battV.map { v in String(format: "%.1f · %@", v, s.battA.map { String(format: "%.1f", $0) } ?? "—") }, nil)
                        cell("Будинок ☁︎", s.loadW.map { Fmt0.watts($0) }, nil)
                        cell("Темп. батареї", s.battTemp.map { "\(Int($0.rounded())) °C" }, nil)
                    }
                }
                Text("☁︎ — з хмари Deye: домашня Wi-Fi не бачить потужність будинку")
                    .font(.caption2).foregroundStyle(.tertiary).fixedSize(horizontal: false, vertical: true)
            } else {
                Label {
                    Text(lan.reachable == false ? "Наживо лише в домашній Wi-Fi — зараз показую хмару"
                         : "Підключаюсь до домашньої Wi-Fi…")
                        .fixedSize(horizontal: false, vertical: true)
                } icon: { Image(systemName: lan.reachable == false ? "wifi.slash" : "wifi") }
                .font(.callout).foregroundStyle(.secondary)
            }
        }
        .accessibilityElement(children: .combine)
    }

    func batteryCaption(_ w: Double?) -> String {
        guard let w, abs(w) >= 30 else { return "Батарея, Вт" }
        // Deye: battery power > 0 = discharging, < 0 = charging
        return w > 0 ? "Розряд" : "Заряд"
    }

    @ViewBuilder
    func sourcePill(_ s: LiveLAN.Snap?, fresh: Bool, now: Date) -> some View {
        let local = fresh && (s?.isLocal ?? false)
        let age: TimeInterval? = local ? s?.at.map { now.timeIntervalSince($0) } : store.dataAge
        let text = local ? ((s?.live ?? false) ? "Локально наживо" : "Локально") : "Хмара"
        HStack(spacing: 4) {
            Circle().fill(local ? Palette.green : Color.gray).frame(width: 6, height: 6)
            Text(text + (age.map { " · " + Self.age($0) } ?? ""))
                .font(.caption.weight(.medium)).monospacedDigit()
                .lineLimit(1).fixedSize()
        }
        .padding(.horizontal, 8).padding(.vertical, 2)
        .background(Capsule().fill(local ? Palette.green.opacity(0.18) : Palette.card2))
        .foregroundStyle(local ? Color.primary : Color.secondary)
        .help(local ? "Інвертор через домашню Wi-Fi, щосекунди (перевірено з хмарою Deye)" : "Дані з хмари Deye")
    }

    static func age(_ s: TimeInterval) -> String {
        let n = max(0, Int(s.rounded()))
        if n < 60 { return "\(n) с" }
        if n < 3600 { return "\(n / 60) хв" }
        return "\(n / 3600) год"
    }

    func cell(_ title: String, _ value: String?, _ tint: Color?, sub: String? = nil) -> some View {
        VStack(alignment: .leading, spacing: 1) {
            Text(title).font(.caption2).foregroundStyle(.secondary).lineLimit(1).fixedSize()
            Text(value ?? "—").font(Typo.number(16)).monospacedDigit()
                .foregroundStyle(tint ?? Color.primary).lineLimit(1).fixedSize()
            if let sub { Text(sub).font(.caption2).monospacedDigit().foregroundStyle(.secondary).fixedSize() }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

private enum Fmt0 {
    static func watts(_ w: Double) -> String {
        abs(w) >= 1000 ? String(format: "%.1f кВт", w / 1000) : "\(Int(w.rounded())) Вт"
    }
}
