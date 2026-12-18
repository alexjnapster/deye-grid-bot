import AppKit
import SwiftUI

/// Tapo previews through hubcast (com.deye-hubcast, 127.0.0.1:8790 unless hubcast_url.txt says otherwise): the widget never sees camera credentials.
/// GET /api/hub?k=… lists the cameras ("cams": [{i, name, at, error}]); GET /cam/<i>.jpg?k=… is the latest frame
/// (hubcast refreshes it about once a second while someone looks). The key is hub_token.txt in the bot folder.
/// Fetching happens only while the panel is on screen: the list and thumbnails at most every 30 s,
/// ~1 fps for the one camera being hovered or pinned, nothing otherwise.
@MainActor
final class CameraFeed: ObservableObject {
    struct Cam: Identifiable, Equatable { let i: Int; let name: String; var error: String?; var id: Int { i } }
    struct Frame { let image: NSImage; let data: Data; let fetched: Date; var changed: Date }

    @Published private(set) var cams: [Cam] = []
    static var fetched = 0          // frames fetched since launch (test dump)
    @Published private(set) var frames: [Int: Frame] = [:]
    @Published private(set) var offline = false     // hubcast didn't answer
    @Published private(set) var loaded = false
    private var listAt: Date?
    private var live: Task<Void, Never>?
    /// hubcast's address: the first line of hubcast_url.txt in the bot folder (http(s)://host[:port], e.g. the
    /// Orange Pi after the cutover), else this Mac. The same file the watchdog reads.
    private lazy var base: URL = CameraFeed.hubcastBase(dir)
    nonisolated static func hubcastBase(_ dir: URL) -> URL {
        let fallback = URL(string: "http://127.0.0.1:8790")!
        guard let raw = try? String(contentsOf: dir.appendingPathComponent("hubcast_url.txt"), encoding: .utf8),
              let line = raw.split(whereSeparator: \.isNewline).first?.trimmingCharacters(in: .whitespaces),
              var c = URLComponents(string: line.hasSuffix("/") ? String(line.dropLast()) : line),
              ["http", "https"].contains(c.scheme ?? ""), c.host?.isEmpty == false, c.path.isEmpty, c.query == nil
        else { return fallback }
        c.fragment = nil
        return c.url ?? fallback
    }
    private let session: URLSession = {
        let c = URLSessionConfiguration.ephemeral
        c.timeoutIntervalForRequest = 4
        c.requestCachePolicy = .reloadIgnoringLocalCacheData
        c.urlCache = nil
        c.httpMaximumConnectionsPerHost = 2
        return URLSession(configuration: c)
    }()
    let dir: URL

    init(dir: URL) { self.dir = dir }

    /// Never the doorbell (and nothing without a name).
    static func allowed(_ name: String) -> Bool {
        let n = name.lowercased()
        return !n.isEmpty && !["дзвін", "doorbell", "door bell", "дверний", "звонок"].contains { n.contains($0) }
    }

    private var key: String? {
        let k = (try? String(contentsOf: dir.appendingPathComponent("hub_token.txt"), encoding: .utf8))?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return (k?.isEmpty ?? true) || (k?.count ?? 0) > 200 ? nil : k
    }

    private func url(_ path: String) -> URL? {
        guard let k = key, var c = URLComponents(url: base.appendingPathComponent(path), resolvingAgainstBaseURL: false)
        else { return nil }
        c.queryItems = [URLQueryItem(name: "k", value: k)]
        return c.url
    }

    /// Panel shown: refresh the list and thumbnails if older than 30 s.
    func refresh() async {
        if let a = listAt, Date().timeIntervalSince(a) < 30 { return }
        listAt = Date()
        guard let u = url("api/hub") else { loaded = true; return }   // no hubcast here: the row stays hidden
        do {
            let (data, r) = try await session.data(from: u)
            guard (r as? HTTPURLResponse)?.statusCode == 200,
                  let d = try JSONSerialization.jsonObject(with: data) as? [String: Any] else { throw URLError(.badServerResponse) }
            let list = ((d["cams"] as? [Any]) ?? []).compactMap { x -> Cam? in
                guard let c = x as? [String: Any], let i = num(c["i"]).map(Int.init), let n = c["name"] as? String,
                      Self.allowed(n) else { return nil }
                return Cam(i: i, name: String(n.prefix(40)), error: (c["error"] as? String).flatMap { $0.isEmpty ? nil : $0 })
            }
            if list != cams { cams = list }
            offline = false
        } catch {
            offline = true
        }
        loaded = true
        for c in cams { await fetch(c.i, maxAge: 30) }
    }

    /// One frame; skipped if the cached one is younger than `maxAge`.
    func fetch(_ i: Int, maxAge: TimeInterval = 0) async {
        if maxAge > 0, let f = frames[i], Date().timeIntervalSince(f.fetched) < maxAge { return }
        guard let u = url("cam/\(i).jpg") else { return }
        do {
            let (data, r) = try await session.data(from: u)
            guard (r as? HTTPURLResponse)?.statusCode == 200, data.count < 4_000_000,
                  data.starts(with: [0xFF, 0xD8]), let img = NSImage(data: data) else { throw URLError(.cannotDecodeContentData) }
            let now = Date()
            let same = frames[i]?.data == data
            frames[i] = Frame(image: img, data: data, fetched: now, changed: same ? frames[i]!.changed : now)
            Self.fetched += 1
            offline = false
        } catch {
            if frames[i] == nil { offline = cams.isEmpty }
        }
    }

    /// ~1 fps for one camera while it is hovered or pinned.
    func watch(_ i: Int?) {
        live?.cancel()
        guard let i else { live = nil; return }
        live = Task { [weak self] in
            while !Task.isCancelled {
                await self?.fetch(i)
                try? await Task.sleep(nanoseconds: 1_000_000_000)
            }
        }
    }

    func stop() { watch(nil) }

    /// --snapshot renders: load synchronously once (localhost, short timeout).
    func loadForSnapshot() {
        guard let u = url("api/hub") else { loaded = true; return }
        guard let data = try? Data(contentsOf: u),
              let d = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { offline = true; loaded = true; return }
        cams = ((d["cams"] as? [Any]) ?? []).compactMap { x in
            guard let c = x as? [String: Any], let i = num(c["i"]).map(Int.init), let n = c["name"] as? String,
                  Self.allowed(n) else { return nil }
            return Cam(i: i, name: n, error: c["error"] as? String)
        }
        for c in cams {
            if let u = url("cam/\(c.i).jpg"), let data = try? Data(contentsOf: u), let img = NSImage(data: data) {
                frames[c.i] = Frame(image: img, data: data, fetched: Date(), changed: Date())
            }
        }
        loaded = true
    }
}

/// «Камери»: one thumbnail per camera. Hover → larger live preview; click pins it; Esc closes.
struct CamerasRow: View {
    @EnvironmentObject var store: Store
    @StateObject private var feed: CameraFeed

    init(dir: URL) { _feed = StateObject(wrappedValue: CameraFeed(dir: dir)) }

    var body: some View {
        Group {
            if !feed.loaded || !feed.cams.isEmpty || feed.offline {
                VStack(alignment: .leading, spacing: Space.s) {
                    HStack {
                        SectionTitle(text: "Камери", symbol: "video")
                        Spacer()
                        if feed.offline {
                            Text("hubcast не відповідає").font(.caption2).foregroundStyle(.tertiary)
                        } else {
                            Text("наведіть, щоб дивитись").font(.caption2).foregroundStyle(.tertiary)
                        }
                    }
                    if !feed.cams.isEmpty {
                        HStack(spacing: Space.s) {
                            ForEach(feed.cams) { c in CameraThumb(cam: c, feed: feed) }
                        }
                    } else if feed.offline {
                        Label("Камери зараз недоступні", systemImage: "video.slash")
                            .font(.callout).foregroundStyle(.secondary)
                    }
                }
                .card()
            }
        }
        .task(id: store.panelVisible) {
            if PanelView.uncapped { if !feed.loaded { feed.loadForSnapshot() }; return }
            if store.panelVisible {
                await feed.refresh()
                // soak tests (test copies only): keep the first camera "hovered" while the window is shown
                if ProcessInfo.processInfo.environment["DEYE_TEST_CAMWATCH"] == "1",
                   ProcessInfo.processInfo.environment["DEYE_BOT_DIR"] != nil, let c = feed.cams.first { feed.watch(c.i) }
            } else { feed.stop() }
        }
        .onDisappear { feed.stop() }
    }
}

private struct CameraThumb: View {
    @EnvironmentObject var store: Store
    let cam: CameraFeed.Cam
    @ObservedObject var feed: CameraFeed
    @State private var hoverThumb = false
    @State private var hoverPop = false
    @State private var pinned = false
    @State private var shown = false

    var body: some View {
        let f = feed.frames[cam.i]
        Button { pinned.toggle(); update() } label: { thumb(f) }
            .buttonStyle(.plain)
            .onHover { h in hoverThumb = h; update() }
            .popover(isPresented: Binding(get: { shown }, set: { v in if !v { pinned = false; hoverThumb = false; hoverPop = false; update() } }),
                     arrowEdge: .bottom) {
                CameraPreview(cam: cam, feed: feed, pinned: pinned, pin: { pinned = true; update() }) {
                    pinned = false; hoverPop = false; hoverThumb = false; update()
                }
                    .onHover { h in hoverPop = h; update() }
            }
            .help(cam.name)
            .contextMenu {
                Button("Оновити кадр") { Task { await feed.fetch(cam.i) } }
                Button(pinned ? "Закрити перегляд" : "Закріпити перегляд") { pinned.toggle(); update() }
            }
            .accessibilityLabel("Камера \(cam.name)")
            .accessibilityValue(cam.error != nil ? "не відповідає" : f == nil ? "немає кадру"
                                : Freshness.text(Date().timeIntervalSince(f!.changed)).replacingOccurrences(of: "дані", with: "кадр"))
            .accessibilityHint(pinned ? "Закрити перегляд" : "Відкрити перегляд")
    }

    func thumb(_ f: CameraFeed.Frame?) -> some View {
        // equal widths whatever the frames' sizes: the picture is an overlay on a flexible base
        RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(Palette.card2)
            .frame(maxWidth: .infinity).frame(height: 74)
            .overlay {
                if let f {
                    Image(nsImage: f.image).resizable().aspectRatio(contentMode: .fill)
                        .opacity(cam.error == nil ? 1 : 0.55)
                } else {
                    Image(systemName: cam.error == nil ? "video" : "video.slash")
                        .font(.system(size: 18)).foregroundStyle(.tertiary)
                        .offset(y: -8)
                }
            }
            .overlay(alignment: .bottomLeading) {
                HStack(spacing: 4) {
                    Circle().fill(cam.error == nil && f != nil ? Palette.green : Color.gray).frame(width: 6, height: 6)
                    Text(cam.name).font(.caption.weight(.semibold)).lineLimit(1).minimumScaleFactor(0.75)
                }
                .foregroundStyle(f == nil ? Color.primary : Color.white)
                .padding(.horizontal, 7).padding(.vertical, 3)
                .background(Capsule().fill(f == nil ? Color.clear : Color.black.opacity(0.45)))
                .padding(5)
            }
            .clipShape(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous)
                .strokeBorder(pinned ? Palette.blue : .clear, lineWidth: 2))
            .contentShape(Rectangle())
    }

    /// Open while hovered (thumb or preview) or pinned; a short grace period so moving the mouse onto the preview
    /// doesn't close it.
    func update() {
        let want = pinned || hoverThumb || hoverPop
        if want {
            if !shown { shown = true; feed.watch(cam.i) }
        } else {
            Task { @MainActor in
                try? await Task.sleep(nanoseconds: 350_000_000)
                if !(pinned || hoverThumb || hoverPop) && shown { shown = false; feed.watch(nil) }
            }
        }
    }
}

private struct CameraPreview: View {
    @EnvironmentObject var store: Store
    let cam: CameraFeed.Cam
    @ObservedObject var feed: CameraFeed
    let pinned: Bool
    var pin: () -> Void = {}
    let close: () -> Void
    // Live on home Wi-Fi (LiveLAN.swift / LivePlayer.swift): video with sound through livelan on this Mac
    @State private var live = false
    @State private var muted = false
    @State private var liveFailed = false

    var body: some View {
        let f = feed.frames[cam.i]
        let lan = LiveLAN.shared(feed.dir)
        VStack(alignment: .leading, spacing: Space.s) {
            HStack {
                Text(cam.name).font(.headline)
                Spacer()
                if lan.installed {
                    if live {
                        Button { muted.toggle() } label: {
                            Image(systemName: muted ? "speaker.slash.fill" : "speaker.wave.2.fill")
                        }
                        .buttonStyle(.plain).foregroundStyle(.secondary)
                        .help(muted ? "Увімкнути звук" : "Вимкнути звук")
                        .accessibilityLabel(muted ? "Увімкнути звук" : "Вимкнути звук")
                    }
                    Button { live.toggle(); liveFailed = false; if live { pin() } } label: {
                        Label(live ? "Кадри" : "Наживо", systemImage: live ? "photo" : "play.fill")
                            .font(.caption.weight(.semibold)).labelStyle(.titleAndIcon)
                    }
                    .buttonStyle(.bordered).controlSize(.small)
                    .help(live ? "Повернутись до кадрів раз на секунду" : "Відео зі звуком (лише в домашній Wi-Fi)")
                }
                if !live, let f {
                    TimelineView(.periodic(from: .now, by: 1)) { ctx in
                        Text(age(ctx.date.timeIntervalSince(f.changed)))
                            .font(.caption).monospacedDigit()
                            .foregroundStyle(ctx.date.timeIntervalSince(f.changed) > 20 ? Palette.orange : .secondary)
                    }
                }
                if pinned {
                    Button { close() } label: { Image(systemName: "xmark.circle.fill") }
                        .buttonStyle(.plain).foregroundStyle(.secondary).keyboardShortcut(.cancelAction)
                        .help("Закрити (Esc)")
                }
            }
            ZStack {
                RoundedRectangle(cornerRadius: 8, style: .continuous).fill(Color.black)
                if live, !liveFailed, let u = lan.playerURL(stream: String(cam.i)) {
                    LivePlayerView(url: u, muted: muted) { st in if st == "error" { liveFailed = true } }
                } else if let f {
                    Image(nsImage: f.image).resizable().aspectRatio(contentMode: .fit)
                } else {
                    VStack(spacing: 6) {
                        Image(systemName: "video.slash").font(.system(size: 26))
                        Text(cam.error == nil ? "Чекаю кадр…" : "Камера не відповідає").font(.callout)
                    }
                    .foregroundStyle(.white.opacity(0.7))
                }
            }
            .frame(width: 480, height: 270)
            .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
            if live && liveFailed {
                Label("Наживо лише в домашній Wi-Fi (livelan не відповідає) — показую кадри", systemImage: "wifi.slash")
                    .font(.caption).foregroundStyle(Palette.orange).fixedSize(horizontal: false, vertical: true)
            } else if live {
                Text("Наживо зі звуком · домашня Wi-Fi").font(.caption2).foregroundStyle(.tertiary)
            } else if cam.error != nil, f != nil {
                Label("Камера не відповідає — показую останній кадр", systemImage: "exclamationmark.triangle")
                    .font(.caption).foregroundStyle(Palette.orange)
            } else if !pinned {
                Text("Клацніть мініатюру, щоб закріпити").font(.caption2).foregroundStyle(.tertiary)
            }
        }
        .padding(Space.m)
        .onExitCommand { close() }
        .onChange(of: live) { _, on in feed.watch(on ? nil : cam.i) }   // live: no 1 fps frames meanwhile
    }

    func age(_ s: TimeInterval) -> String {
        let n = max(0, Int(s))
        if n < 60 { return "\(n) с тому" }
        if n < 3600 { return "\(n / 60) хв тому" }
        return "\(n / 3600) год тому"
    }
}
