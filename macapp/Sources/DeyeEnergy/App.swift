import AppKit
import SwiftUI

@main
struct DeyeEnergyApp: App {
    @StateObject private var store: Store
    /// Only the installed app owns the menu bar item. Test copies (stress.sh, fault tests: run from the
    /// build folder or with DEYE_BOT_DIR) run headless, so the user never sees a second widget.
    @State private var inMenuBar = Instance.isInstalledApp

    init() {
        Snapshot.runIfRequested()
        if Instance.isInstalledApp {
            // One copy only: launchd, a login item or a double-click may all try to start it.
            guard Instance.acquireLock() else { exit(0) }
            let me = ProcessInfo.processInfo.processIdentifier
            let others = NSRunningApplication.runningApplications(withBundleIdentifier: Bundle.main.bundleIdentifier ?? "")
                .filter { $0.processIdentifier != me }
            if !others.isEmpty { exit(0) }
        } else {
            Instance.headless = Store()   // test copy: data and test hooks only, no UI
            if ProcessInfo.processInfo.environment["DEYE_TEST_WINDOW"] == "1", let st = Instance.headless {
                // performance tests: the panel in a plain window, to measure CPU while it is on screen
                DispatchQueue.main.asyncAfter(deadline: .now() + 1) {
                    let w = NSWindow(contentRect: NSRect(x: 40, y: 40, width: 392, height: 900),
                                     styleMask: [.titled, .closable], backing: .buffered, defer: false)
                    w.title = "Deye Energy (тест)"
                    w.isReleasedWhenClosed = false
                    w.contentView = NSHostingView(rootView: PanelView().environmentObject(st))
                    w.orderFrontRegardless()
                    Instance.testWindow = w
                }
            }
        }
        let shared = Instance.headless
        _store = StateObject(wrappedValue: shared ?? Store())   // one Store per process
    }

    var body: some Scene {
        MenuBarExtra(isInserted: $inMenuBar) {
            PanelView()
                .environmentObject(store)
        } label: {
            StatusLabel()
                .environmentObject(store)
        }
        .menuBarExtraStyle(.window)
    }
}

enum Instance {
    @MainActor static var headless: Store?
    @MainActor static var testWindow: NSWindow?
    private static var lockFD: Int32 = -1

    /// The real app: running from an .app bundle and reading the default bot folder.
    static var isInstalledApp: Bool {
        Bundle.main.bundleURL.pathExtension == "app" && ProcessInfo.processInfo.environment["DEYE_BOT_DIR"] == nil
    }

    /// An exclusive lock held for the life of the process (released by the kernel even on a crash).
    static func acquireLock() -> Bool {
        let dir = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0].appendingPathComponent("com.deye.energy")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let fd = open(dir.appendingPathComponent("instance.lock").path, O_CREAT | O_RDWR, 0o644)
        guard fd >= 0 else { return true }   // cannot lock: fall back to the bundle check
        if flock(fd, LOCK_EX | LOCK_NB) != 0 { close(fd); return false }
        lockFD = fd
        return true
    }
}

/// What sits in the menu bar: icon, voltage, battery, and the next scheduled outage at a glance.
struct StatusLabel: View {
    @EnvironmentObject var store: Store

    var body: some View {
        Label { Text(text(store.live)).monospacedDigit() } icon: { Image(systemName: icon) }
            .labelStyle(.titleAndIcon)
            .accessibilityLabel("Deye Energy: \(text(store.live))"
                                + (store.isStale ? ". " + (store.dataAge.map(Freshness.spoken) ?? "Дані застарілі") : ""))
    }

    var icon: String {
        if store.live.airAlert?.isRed == true { return "light.beacon.max.fill" }
        if store.isStale { return "exclamationmark.triangle" }
        switch store.live.grid {
        case "on": return store.live.gridUnusable ? "bolt.trianglebadge.exclamationmark.fill" : "bolt.fill"
        case "off": return "bolt.slash.fill"
        default: return "bolt"
        }
    }

    func text(_ l: Live) -> String {
        var parts: [String] = []
        if l.airAlert?.isRed == true { parts.append("Тривога") }
        else if l.airAlert?.isYellow == true { parts.append("🟡") }   // a small dot, never the red treatment
        if l.grid == "off" {
            // the crossed-out bolt already says "no power"
        } else if let v = l.voltage {
            parts.append("\(Int(v.rounded())) В" + (l.gridUnusable ? " ⚠︎" : ""))
        } else {
            parts.append("…")
        }
        if let s = l.soc {
            // while charging: when it will be full, compactly
            parts.append("\(Int(s.rounded()))%" + (l.eta.map { " ↑\(Fmt.time($0.at, tz: store.tz))" } ?? ""))
        }
        if UserDefaults.standard.object(forKey: "showSchedule") as? Bool ?? true {
            if let o = store.currentOutage {
                let left = o.end.timeIntervalSince(store.now)
                parts.append(left < 3600 ? "світло за \(max(1, Int(left / 60))) хв" : "до \(Fmt.time(o.end, tz: store.tz))")
            } else if let o = store.nextOutage, o.start.timeIntervalSince(store.now) < 12 * 3600 {
                let left = o.start.timeIntervalSince(store.now)
                parts.append(left < 3600 ? "відкл. за \(max(1, Int(left / 60))) хв" : "відкл. \(Fmt.time(o.start, tz: store.tz))")
            }
        }
        return parts.joined(separator: " · ")
    }
}

/// Reports whether the panel's window is actually on screen (MenuBarExtra keeps the view alive
/// while hidden, so onAppear alone is not enough). Drives animation and refresh rates.
struct WindowVisibility: NSViewRepresentable {
    var height: CGFloat = 0
    let onChange: (Bool) -> Void

    func makeNSView(context: Context) -> Probe { Probe(onChange) }
    func updateNSView(_ v: Probe, context: Context) { v.fit(height) }

    final class Probe: NSView {
        let onChange: (Bool) -> Void
        private var tokens: [NSObjectProtocol] = []
        private var last: Bool?

        init(_ onChange: @escaping (Bool) -> Void) {
            self.onChange = onChange
            super.init(frame: .zero)
        }
        required init?(coder: NSCoder) { fatalError() }

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            tokens.forEach(NotificationCenter.default.removeObserver)
            tokens = []
            guard let w = window else { report(false); return }
            let names: [Notification.Name] = [NSWindow.didChangeOcclusionStateNotification, NSWindow.didBecomeKeyNotification,
                                              NSWindow.didResignKeyNotification, NSWindow.willCloseNotification]
            tokens = names.map { n in
                NotificationCenter.default.addObserver(forName: n, object: w, queue: .main) { [weak self] note in
                    MainActor.assumeIsolated {
                        self?.update(closing: note.name == NSWindow.willCloseNotification)
                    }
                }
            }
            update(closing: false)
            fit(wanted)
        }

        private var wanted: CGFloat = 0

        /// MenuBarExtra does not always follow content height changes: keep the window's top edge
        /// under the menu bar and set its height to the content's.
        func fit(_ h: CGFloat) {
            wanted = h
            guard h > 0, let w = window, w.contentView != nil else { return }
            let chrome = w.frame.height - w.contentLayoutRect.height
            let target = (h + chrome).rounded()
            guard abs(w.frame.height - target) > 0.5 else { return }
            var f = w.frame
            let top = f.maxY
            f.size.height = target
            f.origin.y = top - target
            w.setFrame(f, display: true, animate: false)
        }

        private func update(closing: Bool) {
            guard let w = window else { report(false); return }
            // soak tests on a locked screen (test copies only): count a shown test window as visible
            let forced = ProcessInfo.processInfo.environment["DEYE_TEST_FORCE_VISIBLE"] == "1"
                && ProcessInfo.processInfo.environment["DEYE_BOT_DIR"] != nil
            report(!closing && w.isVisible && (forced || w.occlusionState.contains(.visible)))
        }

        private func report(_ v: Bool) {
            guard v != last else { return }
            last = v
            onChange(v)
        }

        deinit { tokens.forEach(NotificationCenter.default.removeObserver) }
    }
}
