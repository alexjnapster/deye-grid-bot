import AppKit
import SwiftUI

/// `DeyeEnergy --snapshot <dir>`: render the panel in every tab and page, light and dark,
/// into PNGs (for design review), then quit. Reads the bot's files like the real app; changes nothing.
@MainActor
enum Snapshot {
    static func runIfRequested() {
        let args = CommandLine.arguments
        // `DeyeEnergy --history-json <history.db> <hours>`: the native reader's output, to compare with
        // `deye_ctl.py history` (read-only)
        if let i = args.firstIndex(of: "--history-json"), i + 2 < args.count {
            let tz = TimeZone(identifier: "Europe/Kyiv") ?? .current
            let t0 = Date()
            do {
                let r = try HistoryDB.load(path: args[i + 1], hours: Int(args[i + 2]) ?? 24, tz: tz)
                let ms = Int(Date().timeIntervalSince(t0) * 1000)
                let stats = r.stats.map { ["key": $0.key, "covered": $0.covered, "off": $0.off, "outages": $0.outages,
                                           "longest": $0.longest, "vmin": $0.vmin as Any, "vavg": $0.vavg as Any, "vmax": $0.vmax as Any] }
                let out: [String: Any] = ["ms": ms, "samples": r.samples.count, "events": r.events.count, "stats": stats]
                let data = try JSONSerialization.data(withJSONObject: out, options: [.sortedKeys])
                print(String(decoding: data, as: UTF8.self))
            } catch {
                print("{\"error\": \"\(error.localizedDescription)\"}")
            }
            exit(0)
        }
        // `DeyeEnergy --camsoak <seconds>` (DEYE_BOT_DIR set): the camera feed alone at 1 fps, printing frames and memory
        if let i = args.firstIndex(of: "--camsoak"), i + 1 < args.count,
           let dirPath = ProcessInfo.processInfo.environment["DEYE_BOT_DIR"] {
            let secs = Double(args[i + 1]) ?? 60
            let feed = CameraFeed(dir: URL(fileURLWithPath: dirPath))
            Task { @MainActor in
                await feed.refresh()
                print("cams=\(feed.cams.map(\.name)) offline=\(feed.offline)")
                for c in feed.cams { feed.watch(c.i); try? await Task.sleep(nanoseconds: 2_000_000_000) }   // switch like a hover
                guard let first = feed.cams.first else { exit(1) }
                feed.watch(first.i)
                let t0 = Date()
                while Date().timeIntervalSince(t0) < secs {
                    try? await Task.sleep(nanoseconds: 30_000_000_000)
                    var info = mach_task_basic_info(); var n = mach_msg_type_number_t(MemoryLayout<mach_task_basic_info>.size / 4)
                    _ = withUnsafeMutablePointer(to: &info) { $0.withMemoryRebound(to: integer_t.self, capacity: Int(n)) {
                        task_info(mach_task_self_, task_flavor_t(MACH_TASK_BASIC_INFO), $0, &n) } }
                    print("t=\(Int(Date().timeIntervalSince(t0))) frames=\(CameraFeed.fetched) cached=\(feed.frames.count) rss_mb=\(info.resident_size / 1_048_576)")
                    fflush(stdout)
                }
                feed.stop()
                exit(0)
            }
            NSApplication.shared.run()
        }
        guard let i = args.firstIndex(of: "--snapshot"), i + 1 < args.count else { return }
        let out = URL(fileURLWithPath: args[i + 1])
        try? FileManager.default.createDirectory(at: out, withIntermediateDirectories: true)
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        PanelView.uncapped = true
        let store = Store()
        store.panelVisible = true
        Task { await store.readSettings() }
        Task { @MainActor in
            try? await Task.sleep(nanoseconds: 12_000_000_000)   // history + settings load
            // design renders only: stage edits on the bot settings page ("KEY=value,KEY=value")
            if let e = ProcessInfo.processInfo.environment["DEYE_SNAPSHOT_EDITS"], let schema = store.botSettings {
                for pair in e.split(separator: ",") {
                    let kv = pair.split(separator: "=", maxSplits: 1).map(String.init)
                    guard kv.count == 2, let item = schema.item(kv[0]) else { continue }
                    let v: SettingValue = kv[1] == "true" ? .bool(true) : kv[1] == "false" ? .bool(false)
                        : Double(kv[1]).map(SettingValue.number) ?? .text(kv[1])
                    store.stage(item, v)
                }
            }
            let shots: [(String, PanelView.Page, MainPage.Tab)] = [
                ("chart", .main, .chart), ("stats", .main, .stats), ("charge", .main, .charge),
                ("settings", .settings, .chart), ("botsettings", .bot, .chart),
            ]
            UserDefaults.standard.set(false, forKey: "panel.detailsOpen")
            for scheme in ["light", "dark"] {
                MainPage.detailsForced = false   // the page as it opens: details folded
                await capture(PanelView(page: .main, tab: .chart).environmentObject(store),
                              dark: scheme == "dark", to: out.appendingPathComponent("energy-main-\(scheme).png"))
                MainPage.detailsForced = true
                for (name, page, tab) in shots {
                    await capture(PanelView(page: page, tab: tab).environmentObject(store),
                                  dark: scheme == "dark", to: out.appendingPathComponent("energy-\(name)-\(scheme).png"))
                }
            }
            exit(0)
        }
        app.run()
        exit(0)
    }

    static func capture<V: View>(_ view: V, dark: Bool, to url: URL) async {
        let t0 = Date()
        let host = NSHostingView(rootView: view)
        let size = host.fittingSize
        // cold build + layout of the whole panel: what opening it costs
        FileHandle.standardError.write(Data("layout \(url.lastPathComponent) \(Int(Date().timeIntervalSince(t0) * 1000)) ms\n".utf8))
        let rect = NSRect(x: 80, y: 120, width: size.width, height: size.height)
        let w = NSWindow(contentRect: rect, styleMask: [.borderless], backing: .buffered, defer: false)
        w.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
        w.isOpaque = false
        w.backgroundColor = .clear
        w.level = .floating
        w.hasShadow = true
        let fx = NSVisualEffectView(frame: NSRect(origin: .zero, size: size))
        fx.material = .popover
        fx.blendingMode = .behindWindow
        fx.state = .active
        fx.wantsLayer = true
        fx.layer?.cornerRadius = 22
        fx.layer?.masksToBounds = true
        host.frame = fx.bounds
        host.autoresizingMask = [.width, .height]
        fx.addSubview(host)
        w.contentView = fx
        w.orderFrontRegardless()
        try? await Task.sleep(nanoseconds: 1_200_000_000)
        // the panel measures itself after its first layout: size the window to the final height
        let final = host.fittingSize
        w.setFrame(NSRect(x: rect.minX, y: rect.maxY - final.height, width: final.width, height: final.height), display: true)
        try? await Task.sleep(nanoseconds: 500_000_000)
        _ = Shell.run("/usr/sbin/screencapture", ["-x", "-o", "-l", "\(w.windowNumber)", url.path])
        if !FileManager.default.fileExists(atPath: url.path) {
            // locked screen: screencapture can't see windows. Draw the view itself (no blur behind it).
            fx.layer?.backgroundColor = (dark ? NSColor(white: 0.11, alpha: 1) : NSColor(white: 0.93, alpha: 1)).cgColor
            if let rep = fx.bitmapImageRepForCachingDisplay(in: fx.bounds) {
                fx.cacheDisplay(in: fx.bounds, to: rep)
                try? rep.representation(using: .png, properties: [:])?.write(to: url)
            }
        }
        w.orderOut(nil)
    }
}
