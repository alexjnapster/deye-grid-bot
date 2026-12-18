import SwiftUI

// ⚡ «Зарядити зараз», grid-cap presets and the bot's inverter orders (live.json "charge_now", "grid_preset",
// "orders", 2026-12-17). The widget only ASKS: charge_now.request / charge_now_cancel.request / settings.request.
// The bot's automatic controller decides, inside every protection; nothing here talks to the inverter.

/// live.json "charge_now": requested / active / confirmed / blocked (+ reason) / unknown / expired / cancelled.
struct ChargeNowState: Equatable, Sendable {
    var id: String
    var status: String
    var reason: String?
    var reasonText: String?
    var text: String
    var source: String
    var minutes: Int
    var expires: Date?
    var since: Date?
    var active: Bool
    var batteryW: Double?
    var telemetryAge: Double?

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], let id = d["id"] as? String, let st = d["status"] as? String else { return nil }
        self.id = id
        status = st
        reason = d["reason"] as? String
        reasonText = d["reason_text"] as? String
        text = String(((d["text"] as? String) ?? st).prefix(160))
        source = (d["source"] as? String) ?? ""
        minutes = Int(num(d["minutes"]) ?? 30)
        expires = num(d["expires"]).map { Date(timeIntervalSince1970: $0) }
        since = num(d["since"]).map { Date(timeIntervalSince1970: $0) }
        active = (d["active"] as? Bool) ?? false
        batteryW = num(d["batt_w"])
        telemetryAge = num(d["telemetry_age_s"])
    }

    var tint: Color {
        switch status {
        case "confirmed": return Palette.green
        case "blocked": return Palette.red
        case "unknown": return Palette.orange
        case "active", "requested": return Palette.teal
        default: return .secondary
        }
    }

    var symbol: String {
        switch status {
        case "confirmed": return "checkmark.circle.fill"
        case "blocked": return "hand.raised.fill"
        case "unknown": return "questionmark.circle.fill"
        case "expired", "cancelled": return "clock.badge.checkmark"
        default: return "bolt.circle.fill"
        }
    }
}

/// live.json "grid_preset": the owner's grid cap (GRID_PRESET_KW), never above GRID_LIMIT_KW.
struct GridPresetState: Equatable, Sendable {
    var value: Double
    var presets: [Double]
    var limitKW: Double?
    var effectiveKW: Double?

    init?(_ any: Any?) {
        guard let d = any as? [String: Any] else { return nil }
        value = num(d["value"]) ?? 0
        presets = ((d["presets"] as? [Any]) ?? []).compactMap(num)
        limitKW = num(d["limit_kw"])
        effectiveKW = num(d["effective_kw"])
    }
}

/// One inverter order the bot sent (live.json "orders", newest first), with who asked and Deye's order id.
struct OrderEntry: Identifiable, Equatable, Sendable {
    var id: String
    var at: Date
    var source: String
    var key: String
    var old: String?
    var new: String?
    var orderId: String?
    var status: String?
    var error: String?

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], let id = d["id"] as? String, let t = num(d["at"]) else { return nil }
        self.id = id
        at = Date(timeIntervalSince1970: t)
        source = (d["source"] as? String) ?? "bot"
        key = (d["key"] as? String) ?? "?"
        func s(_ x: Any?) -> String? {
            guard let x, !(x is NSNull) else { return nil }
            if let n = num(x) { return n.rounded() == n ? String(Int(n)) : String(format: "%.1f", n) }
            return "\(x)"
        }
        old = s(d["old"])
        new = s(d["new"])
        orderId = d["order_id"] as? String
        status = d["status"] as? String
        error = d["error"] as? String
    }

    static func list(_ any: Any?) -> [OrderEntry] { ((any as? [Any]) ?? []).prefix(30).compactMap(OrderEntry.init) }

    var label: String {
        switch key {
        case "MAX_CHARGE_CURRENT": return "Max A Charge"
        case "GRID_CHARGE_AMPS": return "Заряд від мережі"
        case "PEAK_SHAVING_W": return "Ліміт мережі"
        default: return key
        }
    }

    func value(_ v: String?) -> String {
        guard let v else { return "—" }
        if v == "off" { return "вимк." }
        if key == "PEAK_SHAVING_W", let w = Double(v) { return String(format: "%g кВт", w / 1000) }
        if key.hasSuffix("CURRENT") || key.hasSuffix("AMPS") { return "\(v) А" }
        return v
    }
}

/// Parsed in Live.init (one line there): the 2026-12-17 additions.
struct LiveExt: Sendable {
    var chargeNow: ChargeNowState?
    var gridPreset: GridPresetState?
    var orders: [OrderEntry] = []
    var hold: HoldState?          // F56 hold: the bot sends no charging commands until the alarm clears
    var safety: SafetyState?      // safeguards 2026-12-17 (Safety.swift)
    var presets: PresetsState?    // 🎛 quick presets 2026-12-18 (Presets.swift)
    var night: NightState?        // F56 cycles tonight + "inverter protection, not the bot"
    var pause: PauseState?        // ⏸ auto paused since / why (owner 2026-12-18, Presets.swift)
    var restoreQuestion: String?  // "Це призупинить авто-зарядку і поверне 70 А / мережу 50 А. Продовжити?"
    var etaGoal: (target: Int, at: Date, minutes: Int?)?   // charge.eta {target, at, minutes}: the one ETA the hero shows
    var eta: String?              // charge.eta.text: "до 80 % ≈ о 05:40 при цьому темпі (оцінка)" (owner's pick 9)

    init() {}
    init(_ d: [String: Any]) {
        hold = HoldState(d["hold"])
        safety = SafetyState(d["safety"])
        presets = PresetsState(d["presets"])
        night = NightState(d["night"])
        pause = PauseState(d["pause"])
        restoreQuestion = d["restore_question"] as? String
        let ce = (d["charge"] as? [String: Any])?["eta"] as? [String: Any]
        eta = ce?["text"] as? String
        if let at = num(ce?["at"]), at > 0 {
            etaGoal = (Int(num(ce?["target"]) ?? 100), Date(timeIntervalSince1970: at), num(ce?["minutes"]).map { Int($0) })
        }
        chargeNow = ChargeNowState(d["charge_now"])
        gridPreset = GridPresetState(d["grid_preset"])
        orders = OrderEntry.list(d["orders"])
    }
}

/// live.json "hold": {label, alert, since, held_orders, text}.
struct HoldState: Equatable, Sendable {
    var label: String
    var text: String
    var since: Date?
    var heldOrders: Int

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], let label = d["label"] as? String else { return nil }
        self.label = label
        text = String(((d["text"] as? String) ?? "Утримую команди зарядки: \(label)").prefix(200))
        since = num(d["since"]).map { Date(timeIntervalSince1970: $0) }
        heldOrders = Int(num(d["held_orders"]) ?? 0)
    }
}

/// «Утримую команди зарядки: F56»: the inverter is in protection, the bot sends nothing until it clears.
struct HoldBanner: View {
    @EnvironmentObject var store: Store

    var body: some View {
        if let h = store.live.ext.hold {
            HStack(alignment: .top, spacing: Space.s) {
                Image(systemName: "pause.octagon.fill").foregroundStyle(Palette.orange).accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 2) {
                    Text(h.text.replacingOccurrences(of: "⏸ ", with: "")).font(.callout.weight(.medium))
                        .fixedSize(horizontal: false, vertical: true)
                    Text("Ваші «Повернути налаштування» і «Пауза» працюють; бот продовжить сам, щойно аварія зникне")
                        .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 0)
            }
            .padding(Space.m)
            .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(Palette.orange.opacity(0.12)))
            .accessibilityElement(children: .combine)
        }
    }
}

extension Req {
    static let chargeNow = "charge_now.request"
    static let chargeNowCancel = "charge_now_cancel.request"
}

extension Store {
    /// «Зарядити зараз» for 15 / 30 / 60 min: a priority request to the bot's controller (no inverter write here).
    func chargeNow(minutes: Int) {
        guard busy == nil, !requestPending(Req.chargeNow) else { return }
        if sendRequest(Req.chargeNow, json: ["minutes": minutes, "source": "widget",
                                              "requested_at": Date().timeIntervalSince1970]) {
            syncRequests()
            show("Запит надіслано: бот поспішить із зарядкою \(minutes) хв, у межах усіх захистів", ok: true)
        }
    }

    func cancelChargeNow() {
        guard busy == nil, !requestPending(Req.chargeNowCancel) else { return }
        var body: [String: Any] = ["source": "widget", "requested_at": Date().timeIntervalSince1970]
        if let id = live.ext.chargeNow?.id { body["request_id"] = id }
        if sendRequest(Req.chargeNowCancel, json: body) {
            syncRequests()
            show("Скасовую «Зарядити зараз»: бот повернеться до звичайного режиму", ok: true)
        }
    }

    /// A grid-cap preset chip: the same settings.request the settings page sends (the bot backs up and logs it).
    func setGridPreset(_ kw: Double) {
        guard busy == nil, !requestPending(Req.settings) else { return }
        let text = kw > 0 ? String(format: "%g кВт", kw) : "без обмеження"
        guard Dialogs.confirm(title: "Обмеження мережі: \(text)?",
                              message: "Бот не підніматиме ліміт мережі вище цього. Може змінити налаштування інвертора. "
                                + "Бот зробить резервну копію і запише зміну в історію.", ok: "Застосувати") else { return }
        if sendRequest(Req.settings, json: ["changes": ["GRID_PRESET_KW": kw], "source": "widget",
                                            "requested_at": Date().timeIntervalSince1970]) {
            syncRequests()
            show("Запит надіслано: обмеження мережі \(text)", ok: true)
        }
    }
}

// MARK: - Views

/// The ⚡ block on the charge tab: pick 15 / 30 / 60 min, see what the bot does with it, cancel.
struct ChargeNowCard: View {
    @EnvironmentObject var store: Store

    var body: some View {
        let s = store.live.ext.chargeNow
        let pending = store.requestPending(Req.chargeNow) || store.requestPending(Req.chargeNowCancel)
        let paused = store.live.charge.paused || store.live.charge.mode != "on"
        VStack(alignment: .leading, spacing: Space.s) {
            HStack(spacing: Space.s) {
                Image(systemName: "bolt.fill").foregroundStyle(Palette.yellow).accessibilityHidden(true)
                Text("Зарядити зараз").font(.subheadline.weight(.semibold))
                Spacer(minLength: Space.s)
                if pending { ProgressView().controlSize(.small) }
            }
            if let s, s.active || s.status == "expired" || s.status == "cancelled" {
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    Image(systemName: s.symbol).foregroundStyle(s.tint).accessibilityHidden(true)
                    Text(s.text).font(.callout.weight(.medium)).foregroundStyle(s.status == "blocked" ? Palette.red : .primary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .accessibilityElement(children: .combine)
                if s.active, let e = s.expires {
                    Text("до \(Fmt.clock(e, tz: store.tz, now: store.now)) · запит: \(sourceName(s.source))")
                        .font(.caption).foregroundStyle(.secondary).monospacedDigit()
                }
            } else if store.requestLate(Req.chargeNow) {
                Text("Запит ще не дійшов до бота…").font(.caption).foregroundStyle(Palette.orange)
            } else {
                Text(paused ? "Бот на паузі: запит чекатиме, доки керування не ввімкнуть"
                            : "Бот поспішить у межах усіх захистів (напруга, BMS, температура, аварії)")
                    .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            HStack(spacing: Space.xs) {
                ForEach([15, 30, 60], id: \.self) { m in
                    let on = s?.active == true && s?.minutes == m
                    Button { store.chargeNow(minutes: m) } label: {
                        Text("\(m) хв").monospacedDigit().lineLimit(1).fixedSize()
                    }
                    .buttonStyle(TintedButtonStyle(color: on ? Palette.green : Palette.teal))
                    .disabled(pending || store.busy != nil)
                    .help("Попросити бота заряджати якнайшвидше \(m) хв")
                    .accessibilityAddTraits(on ? .isSelected : [])
                }
                if s?.active == true {
                    Button { store.cancelChargeNow() } label: {
                        Text("Скасувати").lineLimit(1).fixedSize()
                    }
                    .buttonStyle(TintedButtonStyle(color: .gray))
                    .disabled(pending || store.busy != nil)
                }
            }
        }
        .padding(Space.m)
        .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(Palette.card2))
    }
}

func sourceName(_ s: String) -> String {
    switch s {
    case "widget": return "віджет"
    case "miniapp": return "Mini App"
    case "telegram": return "Telegram"
    case "hub": return "Nest Hub"
    case "readback": return "перевірка"
    case "watchdog": return "захист"
    default: return "бот"
    }
}

/// Grid-cap chips: «без обмеження», 2, 3, 4.5, 6.3 kW (only those under GRID_LIMIT_KW).
struct GridPresetChips: View {
    @EnvironmentObject var store: Store

    var body: some View {
        if let g = store.live.ext.gridPreset, !g.presets.isEmpty {
            let opts = [0.0] + g.presets
            VStack(alignment: .leading, spacing: Space.xs) {
                HStack {
                    Text("Обмеження мережі").font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                    Spacer(minLength: Space.s)
                    if let e = g.effectiveKW {
                        Text(String(format: "зараз до %g кВт", e)).font(.caption).foregroundStyle(.secondary).monospacedDigit()
                    }
                }
                // adaptive: the chips wrap instead of squeezing their labels
                FlowChips(items: opts.map { kw in (kw, kw > 0 ? String(format: "%g кВт", kw) : "без обмеження") },
                          selected: g.value) { store.setGridPreset($0) }
                    .disabled(store.requestPending(Req.settings) || store.busy != nil)
            }
        }
    }
}

/// Chips that wrap to the next line rather than truncate.
struct FlowChips: View {
    let items: [(Double, String)]
    let selected: Double
    let tap: (Double) -> Void

    var body: some View {
        ChipFlow(spacing: Space.xs) {
            ForEach(items, id: \.0) { kw, text in
                let on = abs(kw - selected) < 0.01
                Button { tap(kw) } label: {
                    Text(text).font(.caption.weight(.semibold)).monospacedDigit().lineLimit(1).fixedSize()
                        .padding(.horizontal, 10).padding(.vertical, 5)
                        .foregroundStyle(on ? Color.white : Palette.limit)
                        .background(Capsule().fill(on ? Palette.limit : Palette.limit.opacity(0.14)))
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(on ? .isSelected : [])
            }
        }
    }
}

/// «Команди інвертору»: the bot's last orders with who asked for them and Deye's order id (history page).
struct OrdersSection: View {
    @EnvironmentObject var store: Store
    @State private var showAll = false

    var body: some View {
        let all = store.live.ext.orders
        if !all.isEmpty {
            let shown = showAll ? all : Array(all.prefix(6))
            VStack(alignment: .leading, spacing: Space.s) {
                HStack(spacing: 8) {
                    IconTile(symbol: "paperplane", tint: .gray)
                    Text("Команди інвертору").font(.subheadline.weight(.semibold))
                    Spacer()
                }
                VStack(spacing: 0) {
                    ForEach(Array(shown.enumerated()), id: \.element.id) { i, o in
                        if i > 0 { Divider().padding(.leading, Space.m) }
                        HStack(alignment: .top, spacing: Space.s) {
                            Text(Fmt.clock(o.at, tz: store.tz, now: store.now))
                                .font(.caption.weight(.semibold)).monospacedDigit().foregroundStyle(.secondary)
                                .frame(width: 70, alignment: .leading)
                            VStack(alignment: .leading, spacing: 2) {
                                Text("\(o.label): \(o.value(o.old)) → \(o.value(o.new))").font(.callout)
                                    .fixedSize(horizontal: false, vertical: true)
                                Text([sourceName(o.source), o.status == "failed" ? "не вдалося" : nil,
                                      o.orderId.map { "№ \($0)" }].compactMap { $0 }.joined(separator: " · "))
                                    .font(.caption2).foregroundStyle(o.status == "failed" ? Palette.red : .secondary)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                            Spacer(minLength: 0)
                        }
                        .padding(.horizontal, Space.m).padding(.vertical, Space.s)
                        .accessibilityElement(children: .combine)
                    }
                    if all.count > 6 {
                        Divider()
                        Button(showAll ? "Згорнути" : "Показати всі (\(all.count))") {
                            withAnimation(.easeInOut(duration: 0.2)) { showAll.toggle() }
                        }
                        .buttonStyle(.plain).font(.callout).foregroundStyle(Palette.blue)
                        .frame(maxWidth: .infinity).padding(.vertical, Space.s)
                    }
                }
                .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(Palette.card))
                .clipShape(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous))
            }
        }
    }
}
