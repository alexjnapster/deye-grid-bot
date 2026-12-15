import SwiftUI
import AppKit
import QuartzCore

/// One energy line with moving dots: from `a` to `b`, `speed` points per second, a dot every `gap` points.
struct FlowLine: Equatable {
    var a: CGPoint
    var b: CGPoint
    var speed: Double
    var gap: Double
    var color: Color
}

/// The moving dots of the energy flow, animated by Core Animation (the window server moves them:
/// no SwiftUI re-render per frame, ~0 % app CPU while the panel is open). Rebuilt only on data change.
struct FlowDots: NSViewRepresentable {
    var lines: [FlowLine]
    var paused: Bool

    func makeNSView(context: Context) -> DotsView { DotsView() }

    func updateNSView(_ v: DotsView, context: Context) {
        v.set(lines: lines, paused: paused)
    }

    final class DotsView: NSView {
        private let root = CALayer()
        private var current: [FlowLine] = []
        private var wasPaused = true
        private var layers: [(glow: CAShapeLayer, dot: CAShapeLayer)] = []

        init() {
            super.init(frame: .zero)
            wantsLayer = true
            root.isGeometryFlipped = true
            layer?.addSublayer(root)
        }
        required init?(coder: NSCoder) { fatalError() }

        override func hitTest(_ point: NSPoint) -> NSView? { nil }   // never steals clicks or hovers

        override func layout() {
            super.layout()
            CATransaction.begin(); CATransaction.setDisableActions(true)
            root.frame = bounds
            CATransaction.commit()
        }

        override func viewDidChangeEffectiveAppearance() {
            super.viewDidChangeEffectiveAppearance()
            rebuild()   // dynamic colors resolve per appearance
        }

        func set(lines: [FlowLine], paused: Bool) {
            guard lines != current || paused != wasPaused else { return }
            current = lines
            wasPaused = paused
            rebuild()
        }

        private func rebuild() {
            CATransaction.begin(); CATransaction.setDisableActions(true)
            defer { CATransaction.commit() }
            // keep phases where they are, so a data update never makes the dots jump
            let phases = layers.map { $0.dot.presentation()?.lineDashPhase ?? $0.dot.lineDashPhase }
            root.sublayers?.forEach { $0.removeFromSuperlayer() }
            layers = []
            let scale = window?.backingScaleFactor ?? 2
            var colors: [CGColor] = []
            effectiveAppearance.performAsCurrentDrawingAppearance {
                colors = current.map { NSColor($0.color).cgColor }
            }
            for (i, l) in current.enumerated() {
                let path = CGMutablePath()
                path.move(to: l.a)
                path.addLine(to: l.b)
                func shape(width: CGFloat, alpha: CGFloat) -> CAShapeLayer {
                    let s = CAShapeLayer()
                    s.path = path
                    s.fillColor = nil
                    s.strokeColor = colors[i].copy(alpha: colors[i].alpha * alpha)
                    s.lineWidth = width
                    s.lineCap = .round
                    s.lineDashPattern = [0, NSNumber(value: l.gap)]   // zero-length dashes with round caps = dots
                    s.contentsScale = scale
                    root.addSublayer(s)
                    return s
                }
                let glow = shape(width: 10, alpha: 0.18), dot = shape(width: 4.6, alpha: 1)
                // soft fade at both ends, like the drawn version
                let len = hypot(l.b.x - l.a.x, l.b.y - l.a.y)
                if len > 24 {
                    let m = CAGradientLayer()
                    m.frame = CGRect(x: min(l.a.x, l.b.x) - 6, y: min(l.a.y, l.b.y) - 6,
                                     width: abs(l.b.x - l.a.x) + 12, height: abs(l.b.y - l.a.y) + 12)
                    let f = NSNumber(value: Double(10 / len))
                    m.colors = [CGColor.clear, CGColor.black, CGColor.black, CGColor.clear]
                    m.locations = [0, f, NSNumber(value: 1 - f.doubleValue), 1]
                    let horizontal = abs(l.b.x - l.a.x) >= abs(l.b.y - l.a.y)
                    m.startPoint = horizontal ? CGPoint(x: 0, y: 0.5) : CGPoint(x: 0.5, y: 0)
                    m.endPoint = horizontal ? CGPoint(x: 1, y: 0.5) : CGPoint(x: 0.5, y: 1)
                    let group = CALayer()
                    group.frame = root.bounds
                    group.mask = m
                    glow.removeFromSuperlayer(); dot.removeFromSuperlayer()
                    group.addSublayer(glow); group.addSublayer(dot)
                    root.addSublayer(group)
                }
                let start = i < phases.count ? phases[i] : 0
                glow.lineDashPhase = start
                dot.lineDashPhase = start
                if !wasPaused, l.speed > 0 {
                    let a = CABasicAnimation(keyPath: "lineDashPhase")
                    a.fromValue = start
                    a.toValue = start - CGFloat(l.gap)   // phase going down moves the dots from a to b
                    a.duration = l.gap / l.speed
                    a.repeatCount = .infinity
                    a.isRemovedOnCompletion = false
                    glow.add(a, forKey: "flow")
                    dot.add(a, forKey: "flow")
                }
                layers.append((glow, dot))
            }
        }
    }
}

/// A soft ring that grows and fades behind an icon ("ping"), run by Core Animation: no SwiftUI
/// re-render per frame. Replaces a repeating SF Symbol pulse that kept the panel redrawing.
struct PulseHalo: NSViewRepresentable {
    var active: Bool
    var period: Double = 2.4

    func makeNSView(context: Context) -> HaloView { HaloView() }
    func updateNSView(_ v: HaloView, context: Context) { v.set(active: active, period: period) }

    final class HaloView: NSView {
        private let ring = CAShapeLayer()
        private var running = false

        init() {
            super.init(frame: .zero)
            wantsLayer = true
            layer?.masksToBounds = false
            ring.fillColor = NSColor.white.withAlphaComponent(0.35).cgColor
            ring.opacity = 0
            layer?.addSublayer(ring)
        }
        required init?(coder: NSCoder) { fatalError() }
        override func hitTest(_ point: NSPoint) -> NSView? { nil }

        override func layout() {
            super.layout()
            CATransaction.begin(); CATransaction.setDisableActions(true)
            ring.frame = bounds
            ring.path = CGPath(ellipseIn: bounds, transform: nil)
            CATransaction.commit()
        }

        func set(active: Bool, period: Double) {
            guard active != running else { return }
            running = active
            ring.removeAllAnimations()
            guard active else { return }
            let grow = CABasicAnimation(keyPath: "transform.scale")
            grow.fromValue = 1.0; grow.toValue = 1.45
            let fade = CABasicAnimation(keyPath: "opacity")
            fade.fromValue = 0.9; fade.toValue = 0
            let g = CAAnimationGroup()
            g.animations = [grow, fade]
            g.duration = 1.2
            g.timingFunction = CAMediaTimingFunction(name: .easeOut)
            let loop = CAAnimationGroup()
            loop.animations = [g]
            loop.duration = period
            loop.repeatCount = .infinity
            ring.add(loop, forKey: "ping")
        }
    }
}
