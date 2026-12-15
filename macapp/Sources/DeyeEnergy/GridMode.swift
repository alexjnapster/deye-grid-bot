import SwiftUI

/// live.json charge.grid_mode (CHARGE_STRATEGY grid_limit / grid_dry): Max A Charge stays fixed,
/// the bot moves only the inverter's grid limit by the 5-min voltage.
struct GridMode: Equatable, Sendable {
    struct Change: Equatable, Sendable {
        var at: Date
        var from: Double?
        var to: Double?
        var volts: Double?
        var why: String?
    }
    var live: Bool             // "live": written to the inverter; "dry": test, nothing written
    var kw: Double
    var changes24h: Int
    var upVolts: Double?
    var maxAmps: Int?
    var last: Change?
    var topKW: Double?          // ceiling: 0.5 kW under the draw at a grid drop-off in the last 6 h
    var boost = false           // outage within 2 h and SOC < 95 %: climbs every 5 min
    struct Trip: Equatable, Sendable, Identifiable { var at: Date; var kw: Double?; var volts: Double?; var id: Double { at.timeIntervalSince1970 } }
    var trips: [Trip] = []      // grid drop-offs, oldest first

    init?(_ any: Any?) {
        guard let d = any as? [String: Any], let kw = num(d["kw"]), kw >= 0, kw < 100 else { return nil }
        live = (d["mode"] as? String) == "live"
        self.kw = kw
        changes24h = Int(num(d["changes_24h"]) ?? 0)
        upVolts = num(d["up_volts"]).flatMap { $0 > 0 ? $0 : nil }
        maxAmps = num(d["max_amps"]).map { Int($0) }
        topKW = num(d["top_kw"]).flatMap { $0 > 0 && $0 < 100 ? $0 : nil }
        boost = (d["boost"] as? Bool) ?? false
        trips = ((d["trips"] as? [Any]) ?? []).suffix(50).compactMap { x in
            guard let t = x as? [String: Any], let at = num(t["at"]) else { return nil }
            return Trip(at: Date(timeIntervalSince1970: at), kw: num(t["kw"]), volts: num(t["v"]))
        }.sorted { $0.at < $1.at }
        if let l = d["last"] as? [String: Any], let at = num(l["at"]) {
            last = Change(at: Date(timeIntervalSince1970: at), from: num(l["from"]), to: num(l["to"]), volts: num(l["v"]),
                          why: (l["why"] as? String).flatMap { $0.isEmpty ? nil : String($0.prefix(200))
                              .replacingOccurrences(of: #"(\d) V\b"#, with: "$1 В", options: .regularExpression) })
        }
    }

    static func kwText(_ v: Double) -> String { String(format: "%.1f", v) }

    enum Zone: Int { case hard, down, hold, up }
}

/// Hero of the charge card in this mode: "4.0 кВт ліміт мережі · до 95 А".
struct GridModeHero: View {
    let g: GridMode
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 4) {
            if !g.live {
                Text("тест — не записує").font(.caption2.weight(.semibold)).foregroundStyle(Palette.orange)
                    .padding(.horizontal, 6).padding(.vertical, 2)
                    .background(Capsule().fill(Palette.orange.opacity(0.14)))
            }
            Text("\(GridMode.kwText(g.kw)) кВт").font(Typo.number(17)).monospacedDigit().lineLimit(1).minimumScaleFactor(0.7)
                .contentTransition(.numericText(value: g.kw))
            VStack(alignment: .leading, spacing: 0) {
                Text("ліміт мережі").font(.caption).foregroundStyle(.secondary)
                if let a = g.maxAmps { Text("до \(a) А").font(.caption2).foregroundStyle(.tertiary).monospacedDigit() }
            }
        }
        .animation(.smooth, value: g.kw)
        .accessibilityElement(children: .combine)
    }
}

/// «−1 кВт <150 В» · «−0.5 кВт <160 В» · «тримає» · «+0.5 кВт ≥195 В (15 хв)», «макс 6.3 кВт»; the zone now is outlined.
struct GridModeRules: View {
    @EnvironmentObject var store: Store
    let g: GridMode

    var body: some View {
        let c = store.live.charge
        let hard = c.rules?.hard ?? setting("CHARGE_HARD_VOLTS") ?? 150
        let floor = setting("GRID_LOW_VOLTS") ?? c.rules?.floor ?? setting("CHARGE_FLOOR_VOLTS") ?? 160
        let up = g.upVolts ?? setting("GRID_UP_VOLTS") ?? 195
        let maxKW = setting("GRID_LIMIT_KW").flatMap { $0 > 0 ? $0 : nil } ?? (c.gridLimitKW > 0 ? c.gridLimitKW : nil)
        let v = store.live.grid == "on" ? (c.extra.voltage ?? store.live.voltage) : nil
        let now: GridMode.Zone? = v.map { $0 < hard ? .hard : $0 < floor ? .down : $0 >= up ? .up : .hold }
        let tiles: [(GridMode.Zone, String, String, Color)] = [
            (.hard, "−1 кВт", "<\(Int(hard)) В", Palette.red),
            (.down, "−0.5 кВт", "<\(Int(floor)) В", Palette.orange),
            (.hold, "тримає", "\(Int(floor))–\(Int(up)) В", .gray),
            (.up, "+0.5 кВт", "≥\(Int(up)) В · 15 хв", Palette.battery),
        ]
        VStack(alignment: .leading, spacing: Space.s) {
            HStack(spacing: Space.xs) {
                ForEach(tiles, id: \.0) { t in
                    let here = now == t.0
                    VStack(spacing: 2) {
                        Text(t.1).font(.caption.weight(.semibold)).monospacedDigit()
                            .foregroundStyle(here ? t.3 : .primary)
                        Text(t.2).font(Typo.micro).monospacedDigit()
                            .foregroundStyle(here ? Palette.voltage : .secondary)
                            .lineLimit(1).minimumScaleFactor(0.75)
                    }
                    .frame(maxWidth: .infinity).padding(.vertical, Space.s)
                    .background(RoundedRectangle(cornerRadius: Radius.chip, style: .continuous)
                        .fill(here ? t.3.opacity(0.16) : Palette.card2))
                    .overlay(RoundedRectangle(cornerRadius: Radius.chip, style: .continuous)
                        .strokeBorder(here ? Palette.voltage : Color.primary.opacity(0.05), lineWidth: here ? 1.5 : 0.5))
                    .overlay(alignment: .top) {
                        if here {
                            Image(systemName: "arrowtriangle.down.fill").font(.system(size: 7)).foregroundStyle(Palette.voltage)
                                .offset(y: -6)
                        }
                    }
                    .accessibilityElement(children: .combine)
                    .accessibilityAddTraits(here ? .isSelected : [])
                    .help("Що робить бот, коли середня напруга за 5 хв у цьому діапазоні" + (here ? " · зараз тут" : ""))
                }
            }
            .animation(.smooth(duration: 0.35), value: now)
            // "середня напруга за 5 хв · макс 6.3 кВт · стеля 4.0 кВт": one wrapping line (the 95 А is in the header)
            let top = g.topKW.flatMap { $0 < (maxKW ?? .infinity) ? $0 : nil }
            (Text("середня напруга за 5 хв")
             + Text(maxKW.map { " · макс \(GridMode.kwText($0)) кВт" } ?? "")
             + Text(top.map { " · стеля \(GridMode.kwText($0)) кВт" } ?? "").foregroundColor(Palette.limit))
                .font(.caption).foregroundStyle(.secondary).monospacedDigit()
                .fixedSize(horizontal: false, vertical: true)
                .help(top != nil ? "Стеля: після відключення мережі за останні 6 год ліміт не піднімається вище" : "")
            LastChangeLine(g: g)
            TripsLine(g: g)
        }
    }

    func setting(_ key: String) -> Double? {
        guard let s = store.botSettings else { return nil }
        for grp in s.groups { if let i = grp.items.first(where: { $0.key == key }), case .number(let n) = i.value { return n } }
        return nil
    }
}

/// "20:34 4.0 → 3.5 кВт · 158 В · why" + "змін за добу: N".
private struct LastChangeLine: View {
    @EnvironmentObject var store: Store
    let g: GridMode
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: Space.s) {
            Image(systemName: "arrow.left.arrow.right").font(.caption).foregroundStyle(.secondary)
            if let l = g.last {
                let fromTo = (l.from.map { GridMode.kwText($0) } ?? "—") + " → " + (l.to.map { GridMode.kwText($0) } ?? "—") + " кВт"
                Text("\(Fmt.clock(l.at, tz: store.tz, now: store.now)) \(fromTo)"
                     + (l.volts.map { " · \(Int($0.rounded())) В" } ?? "") + (l.why.map { " · \($0)" } ?? ""))
                    .fixedSize(horizontal: false, vertical: true)
            } else {
                Text("Ліміт ще не змінювався")
            }
            Spacer(minLength: 4)
            Text("змін за добу: \(g.changes24h)").foregroundStyle(.tertiary)
        }
        .font(.caption).foregroundStyle(.secondary).monospacedDigit()
    }
}

/// "Відключення мережі за 6 год: 20:41 при 4.5 кВт · 148 В" (latest one or two, "+N").
private struct TripsLine: View {
    @EnvironmentObject var store: Store
    let g: GridMode
    var body: some View {
        let recent = g.trips.filter { store.now.timeIntervalSince($0.at) < 6 * 3600 }
        if !recent.isEmpty {
            let shown = recent.suffix(2).reversed().map { t in
                Fmt.time(t.at, tz: store.tz) + (t.kw.map { " при \(GridMode.kwText($0)) кВт" } ?? "")
                    + (t.volts.map { " · \(Int($0.rounded())) В" } ?? "")
            }
            Label {
                Text("Відключення мережі за 6 год: " + shown.joined(separator: "; ")
                     + (recent.count > 2 ? " +\(recent.count - 2)" : ""))
                    .fixedSize(horizontal: false, vertical: true)
            } icon: {
                Image(systemName: "powerplug.portrait").foregroundStyle(Palette.orange)
            }
            .font(.caption).foregroundStyle(.secondary).monospacedDigit()
        }
    }
}

/// "Підготовка до відключення · швидше": an outage is near, the limit climbs every 5 min.
struct BoostChip: View {
    var body: some View {
        Label("Підготовка до відключення · швидше", systemImage: "bolt.fill")
            .font(.caption.weight(.semibold)).foregroundStyle(Palette.limit)
            .padding(.horizontal, 8).padding(.vertical, 3)
            .background(Capsule().fill(Palette.limit.opacity(0.13)))
            .overlay(Capsule().strokeBorder(Palette.limit.opacity(0.25), lineWidth: 0.5))
            .help("Відключення за графіком менш ніж за 2 год, батарея нижче 95%: ліміт мережі піднімається кожні 5 хв")
    }
}

extension Store {
    /// «Змінити…» → «Застосувати…»: the owner's own steps. Unchanged → the normal apply path.
    /// Changed → charge_bands.request {"bands", "hold_minutes", "manual": true} after a confirm listing every step.
    @discardableResult
    func applyEditedBands(_ bands: String, hold: Double, suggestion s: BandSuggestion) -> Bool {
        guard busy == nil, !requestPending(Req.bands) else { return false }
        let steps = BandSuggestion.parse(bands)
        let top = max(5, live.charge.maxAmps)
        guard !steps.isEmpty, steps.count == bands.split(separator: ",").count,
              steps.allSatisfy({ (100...260).contains($0.volts) && (5...top).contains($0.amps) }),
              zip(steps, steps.dropFirst()).allSatisfy({ $0.volts < $1.volts && $0.amps <= $1.amps }),
              (1...120).contains(Int(hold)) else {
            Dialogs.info(title: "Неприпустимі кроки",
                         message: "Напруга 100–260 В і зростає; струм 5–\(top) А і не зменшується; крок вгору 1–120 хв.")
            return false
        }
        if bands == s.bands && Int(hold) == Int(s.holdMinutes ?? live.charge.holdMinutes) {
            applySuggestedBands()
            return true
        }
        let list = steps.map { "• від \($0.volts) В → \($0.amps) А" }.joined(separator: "\n")
        let msg = "Ваші кроки зарядки:\n\n\(list)\n\nКрок вгору кожні \(Int(hold)) хв.\n\nБот змінить струм заряду на інверторі за цими кроками і напише в Telegram."
        guard Dialogs.confirm(title: "Застосувати змінені кроки?", message: msg, ok: "Застосувати") else { return false }
        guard sendRequest(Req.bands, json: ["bands": bands, "hold_minutes": hold, "manual": true]) else { return false }
        syncRequests()
        show("Запит надіслано: бот застосує ваші кроки протягом хвилини", ok: true)
        return true
    }
}
