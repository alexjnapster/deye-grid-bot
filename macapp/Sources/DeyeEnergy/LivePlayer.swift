import AppKit
import SwiftUI
import WebKit

/// Live video with sound from livelan's player page (go2rtc's WebRTC/MSE through livelan, 127.0.0.1 only):
/// a WKWebView that may start with sound (the user asked for it by pressing «Наживо»), with a native mute toggle.
/// Closing the preview tears the view down, which ends the stream.
struct LivePlayerView: NSViewRepresentable {
    let url: URL
    let muted: Bool
    var onState: (String) -> Void = { _ in }

    func makeCoordinator() -> Coordinator { Coordinator(host: url.host, onState: onState) }

    func makeNSView(context: Context) -> WKWebView {
        let cfg = WKWebViewConfiguration()
        cfg.mediaTypesRequiringUserActionForPlayback = []
        cfg.websiteDataStore = .nonPersistent()          // the session cookie lives only as long as this view
        cfg.preferences.isElementFullscreenEnabled = true
        let v = WKWebView(frame: .zero, configuration: cfg)
        v.setValue(false, forKey: "drawsBackground")
        v.navigationDelegate = context.coordinator
        v.allowsMagnification = false
        context.coordinator.muted = muted
        v.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 8))
        return v
    }

    func updateNSView(_ v: WKWebView, context: Context) {
        context.coordinator.muted = muted
        context.coordinator.apply(v)
    }

    static func dismantleNSView(_ v: WKWebView, coordinator: Coordinator) {
        v.stopLoading()
        v.loadHTMLString("", baseURL: nil)               // stops the media and closes the WebSocket now
    }

    final class Coordinator: NSObject, WKNavigationDelegate {
        var muted = false
        let host: String?
        let onState: (String) -> Void
        init(host: String?, onState: @escaping (String) -> Void) { self.host = host; self.onState = onState }

        func apply(_ v: WKWebView, tries: Int = 30) {
            // the page's own control; retried (15 s at most) until its <video> exists
            v.evaluateJavaScript("window.setMuted ? window.setMuted(\(muted)) : false") { [weak self, weak v] r, _ in
                guard (r as? Bool) != true, tries > 0 else { return }
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                    if let v, let self { self.apply(v, tries: tries - 1) }
                }
            }
        }

        func webView(_ v: WKWebView, didFinish navigation: WKNavigation!) { apply(v); onState("loaded") }
        func webView(_ v: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { onState("error") }
        func webView(_ v: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
            onState("error")
        }
        func webView(_ v: WKWebView, decidePolicyFor action: WKNavigationAction,
                     decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
            // only livelan's own pages (and the blank page used to stop)
            let u = action.request.url
            decisionHandler(u?.host == host || u?.scheme == "about" ? .allow : .cancel)
        }
    }
}
