import SwiftUI

/// "Налаштування бота": every setting the bot publishes, grouped like System Settings.
/// Edits are staged (store.botEdits) and applied together from the bottom bar, after a confirm.
struct BotSettingsPage: View {
    @EnvironmentObject var store: Store
    @Binding var page: PanelView.Page
    @State private var query = ""

    var body: some View {
        VStack(alignment: .leading, spacing: Space.m) {
            ZStack {
                Text("Налаштування бота").font(.headline)
                HStack {
                    BackButton(page: $page)
                    Spacer()
                }
            }
            if let s = store.botSettings {
                SearchField(text: $query)
                StatusLine()
                let groups = filtered(s.groups)
                if groups.isEmpty {
                    Text("Нічого не знайдено").font(.callout).foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity).padding(.vertical, 28)
                } else {
                    ForEach(groups) { g in GroupSection(group: g, forceHelp: !query.isEmpty) }
                }
                if query.isEmpty { ChangeHistorySection(); OrdersSection() }
                if let u = s.updated {
                    Text("Від бота: \(Fmt.clock(u, tz: store.tz, now: store.now))" + (s.version.map { " · версія \($0)" } ?? ""))
                        .font(.caption2).foregroundStyle(.tertiary).monospacedDigit()
                        .frame(maxWidth: .infinity, alignment: .center)
                }
                // NEPTUN credit: here only, not on alert screens (owner 2026-12-18, knowing its terms ask for it by the data)
                Link("Дані про загрози частково: NEPTUN (neptun.in.ua), неофіційно",
                     destination: URL(string: "https://neptun.in.ua/")!)
                    .font(.caption2).foregroundStyle(.tertiary)
                    .frame(maxWidth: .infinity, alignment: .center)
            } else {
                EmptyState(missing: store.botSettingsMissing)
            }
        }
        .padding(Space.l)
        .padding(.bottom, store.botEdits.isEmpty ? 0 : 64)   // room for the sticky bar
        .animation(.easeInOut(duration: 0.2), value: store.botEdits.isEmpty)
    }

    /// Search over group titles, item titles, help and keys.
    func filtered(_ groups: [SettingGroup]) -> [SettingGroup] {
        let q = query.trimmingCharacters(in: .whitespaces).lowercased()
        guard !q.isEmpty else { return groups }
        return groups.compactMap { g in
            if g.title.lowercased().contains(q) { return g }
            let items = g.items.filter {
                $0.title.lowercased().contains(q) || ($0.help ?? "").lowercased().contains(q) || $0.key.lowercased().contains(q)
            }
            return items.isEmpty ? nil : SettingGroup(id: g.id, title: g.title, icon: g.icon, items: items)
        }
    }
}

private struct SearchField: View {
    @Binding var text: String
    var body: some View {
        HStack(spacing: 6) {
            Image(systemName: "magnifyingglass").foregroundStyle(.secondary).font(.callout)
            TextField("Пошук налаштувань", text: $text)
                .textFieldStyle(.plain)
            if !text.isEmpty {
                Button { text = "" } label: { Image(systemName: "xmark.circle.fill").foregroundStyle(.tertiary) }
                    .buttonStyle(.plain).accessibilityLabel("Очистити пошук")
            }
        }
        .padding(.horizontal, Space.m).padding(.vertical, 7)
        .background(RoundedRectangle(cornerRadius: Radius.inner - 4, style: .continuous).fill(Palette.card))
    }
}

/// Pending request / last result from the bot.
private struct StatusLine: View {
    @EnvironmentObject var store: Store
    var body: some View {
        if let asked = store.settingsRequestedAt {
            let late = store.requestLate(Req.settings) && asked < store.now
            HStack(spacing: Space.s) {
                ProgressView().controlSize(.small)
                Text(late ? "Ще не дійшло до бота: перевірте зв'язок із сервером" : "Бот застосовує зміни…")
                    .font(.caption).foregroundStyle(late ? Palette.orange : .secondary)
                Spacer()
            }
            .padding(.horizontal, Space.m).padding(.vertical, Space.s)
            .background(RoundedRectangle(cornerRadius: Radius.inner, style: .continuous).fill(Palette.card))
        } else if let r = store.botSettings?.lastResult, r.ok == false, let e = r.error {
            Label("Останнє застосування не вдалося: \(e)", systemImage: "exclamationmark.triangle.fill")
                .font(.caption).foregroundStyle(Palette.orange)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

private struct EmptyState: View {
    let missing: Bool
    var body: some View {
        VStack(spacing: Space.s) {
            Image(systemName: "gearshape.2").font(.system(size: 30, weight: .light)).foregroundStyle(.tertiary)
            Text("Бот ще не надіслав налаштування").font(.callout.weight(.medium))
            Text(missing ? "Вони з'являться тут, щойно бот на сервері їх опублікує."
                         : "Читаю налаштування…")
                .font(.caption).foregroundStyle(.secondary).multilineTextAlignment(.center)
        }
        .frame(maxWidth: .infinity).padding(.vertical, 40)
        .card()
    }
}

private struct GroupSection: View {
    @EnvironmentObject var store: Store
    let group: SettingGroup
    let forceHelp: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: Space.s) {
            HStack(spacing: Space.s) {
                IconTile(symbol: group.icon, tint: GroupTint.color(group.id))
                Text(group.title).font(.subheadline.weight(.semibold))
                Spacer()
                let n = group.items.filter { store.botEdits[$0.key] != nil }.count
                if n > 0 {
                    Text(Plural.changes(n)).font(.caption2.weight(.semibold)).foregroundStyle(Palette.blue)
                }
            }
            .padding(.horizontal, 4)
            VStack(spacing: 0) {
                ForEach(Array(group.items.enumerated()), id: \.element.key) { i, item in
                    if i > 0 { Divider().padding(.leading, Space.m) }
                    SettingRow(item: item, forceHelp: forceHelp)
                }
            }
            .clipShape(RoundedRectangle(cornerRadius: Radius.card, style: .continuous))   // changed-row tint follows the corners
            .card(padding: 0)
        }
    }
}

/// Coloured tile like System Settings.
struct IconTile: View {
    let symbol: String
    let tint: Color
    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 6, style: .continuous).fill(tint.gradient)
            RoundedRectangle(cornerRadius: 6, style: .continuous)
                .strokeBorder(LinearGradient(colors: [.white.opacity(0.4), .white.opacity(0)], startPoint: .top, endPoint: .bottom), lineWidth: 0.5)
            Image(systemName: symbol).font(.system(size: 11, weight: .semibold)).foregroundStyle(.white)
        }
        .frame(width: 22, height: 22)
        .accessibilityHidden(true)
    }
}

enum GroupTint {
    static func color(_ id: String) -> Color {
        let k = id.lowercased()
        let known: [(String, Color)] = [
            ("wartime", Palette.red), ("fast", Palette.red), ("charge", Palette.green), ("grid", Palette.orange),
            ("limit", Palette.orange), ("auto", .indigo), ("alert", Palette.red), ("quiet", .purple),
            ("notif", .pink), ("hub", Palette.teal), ("night", .indigo), ("battery", Palette.green),
            ("schedule", Palette.blue),
        ]
        if let c = known.first(where: { k.contains($0.0) }) { return c.1 }
        let all: [Color] = [Palette.blue, Palette.green, Palette.orange, .purple, .pink, Palette.teal, .indigo, .gray]
        return all[abs(k.unicodeScalars.reduce(0) { ($0 &* 31) &+ Int($1.value) }) % all.count]
    }
}

/// One setting: title (and help), the control for its type, reset to default, changed marker.
private struct SettingRow: View {
    @EnvironmentObject var store: Store
    let item: SettingItem
    let forceHelp: Bool
    @State private var showHelp = false
    var wide: Bool { item.kind == .text && !item.isTimeRange }

    var body: some View {
        let v = store.staged(item)
        let changed = store.botEdits[item.key] != nil
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .center, spacing: Space.s) {
                VStack(alignment: .leading, spacing: 1) {
                    HStack(spacing: 5) {
                        if changed { Circle().fill(Palette.blue).frame(width: 6, height: 6).accessibilityLabel("змінено") }
                        Text(item.title).font(.callout).fixedSize(horizontal: false, vertical: true)
                        if item.danger || item.affectsInverter {
                            Image(systemName: item.danger ? "exclamationmark.triangle.fill" : "cpu")
                                .font(.system(size: 9, weight: .semibold))
                                .foregroundStyle(item.danger ? Palette.orange : .secondary)
                                .help(item.danger ? "Обережно: впливає на роботу системи" : "Змінює налаштування інвертора")
                        }
                    }
                    if changed {
                        Text("було: \(item.format(item.value))").font(.caption2).foregroundStyle(.secondary).monospacedDigit()
                    }
                }
                .layoutPriority(1)
                Spacer(minLength: Space.s)
                if !wide { SettingControl(item: item, value: v) { store.stage(item, $0) } }
            }
            if wide {   // free text gets the full row width
                SettingControl(item: item, value: v) { store.stage(item, $0) }
            }
            if let h = item.help {
                let open = showHelp || forceHelp
                Button { withAnimation(.snappy(duration: 0.2)) { showHelp.toggle() } } label: {
                    Text(h).font(.caption).foregroundStyle(.secondary)
                        .lineLimit(open ? nil : 1).truncationMode(.tail)
                        .multilineTextAlignment(.leading)
                        .fixedSize(horizontal: false, vertical: true)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .buttonStyle(.plain)
                .help(open ? "" : h)
                .accessibilityLabel(h)
            }
            if let p = store.comboProblems[item.key] {
                Label(p, systemImage: "exclamationmark.circle.fill")
                    .font(.caption).foregroundStyle(Palette.red)
                    .fixedSize(horizontal: false, vertical: true)
            }
            HStack(spacing: Space.m) {
                if changed {   // back to the bot's current value
                    Button { store.stage(item, item.value) } label: {
                        Label("повернути \(item.format(item.value))", systemImage: "arrow.uturn.backward").font(.caption2)
                    }
                    .buttonStyle(.plain).foregroundStyle(Palette.blue)
                }
                if let d = item.def, d != v, item.sanitize(d) != nil {
                    Button { store.stage(item, d) } label: {
                        Label("за замовчуванням: \(item.format(d))", systemImage: "arrow.counterclockwise").font(.caption2)
                    }
                    .buttonStyle(.plain).foregroundStyle(Palette.blue)
                }
                if item.restart {
                    Label("бот перезапуститься", systemImage: "arrow.clockwise").font(.caption2).foregroundStyle(.tertiary)
                }
            }
        }
        .padding(.horizontal, Space.m).padding(.vertical, 9)
        .background(changed ? Palette.blue.opacity(0.08) : .clear)
        .animation(.easeInOut(duration: 0.15), value: changed)
        .contentShape(Rectangle())
        .copyable("\(item.key)=\(item.format(v))", title: "Скопіювати \(item.key)")
    }
}

/// The control for a setting's type. Every value goes through store.stage → item.sanitize.
private struct SettingControl: View {
    let item: SettingItem
    let value: SettingValue
    let set: (SettingValue) -> Void

    var body: some View {
        switch item.kind {
        case .bool:
            Toggle("", isOn: Binding(get: { value.bool ?? false }, set: { set(.bool($0)) }))
                .toggleStyle(.switch).controlSize(.small).labelsHidden()
        case .number:
            NumberControl(item: item, value: value.double, set: set)
        case .enum:
            let short = item.options.count <= 3 && item.options.allSatisfy { $0.title.count <= 9 }
            if short {
                Picker("", selection: Binding(get: { value }, set: { set($0) })) {
                    ForEach(item.options, id: \.value) { o in Text(o.title).tag(o.value) }
                }
                .pickerStyle(.segmented).labelsHidden().fixedSize().controlSize(.small)
            } else {
                Picker("", selection: Binding(get: { value }, set: { set($0) })) {
                    ForEach(item.options, id: \.value) { o in Text(o.title).tag(o.value) }
                }
                .pickerStyle(.menu).labelsHidden().fixedSize().controlSize(.small)
            }
        case .time:
            TimeControl(value: value.string, set: { set(.text($0)) })
        case .text:
            if item.isTimeRange {
                RangeControl(value: value.string ?? "", set: { set(.text($0)) })
            } else {
                TextControl(value: value.string ?? "", set: { set(.text($0)) })
            }
        }
    }
}

/// Stepper + typed field with unit; out-of-range input is clamped by sanitize (with a beep on junk).
private struct NumberControl: View {
    let item: SettingItem
    let value: Double?
    let set: (SettingValue) -> Void
    @State private var text = ""
    @FocusState private var focused: Bool

    var body: some View {
        let step = item.step ?? 1
        HStack(spacing: 4) {
            TextField("", text: $text)
                .textFieldStyle(.roundedBorder)
                .multilineTextAlignment(.trailing)
                .font(.callout.monospacedDigit())
                .frame(width: 58)
                .controlSize(.small)
                .focused($focused)
                .onSubmit(commit)
                .onChange(of: focused) { if !focused { commit() } }
            if let u = item.unit { Text(u).font(.caption).foregroundStyle(.secondary).fixedSize() }
            Stepper("", onIncrement: { nudge(step) }, onDecrement: { nudge(-step) })
                .labelsHidden().controlSize(.small)
        }
        .onAppear { text = show(value) }
        .onChange(of: value) { if !focused { text = show(value) } }
        .help(range)
    }

    var range: String {
        switch (item.min, item.max) {
        case let (lo?, hi?): return "від \(show(lo)) до \(show(hi))"
        case let (lo?, nil): return "від \(show(lo))"
        case let (nil, hi?): return "до \(show(hi))"
        default: return ""
        }
    }

    func show(_ v: Double?) -> String {
        guard let v else { return "" }
        let s = item.step ?? 1
        if s >= 1 && v == v.rounded() { return String(Int(v)) }
        let decimals = min(3, max(1, Int((-log10(s)).rounded(.up))))
        return String(format: "%.\(decimals)f", v)
    }

    func nudge(_ d: Double) { set(.number((value ?? item.min ?? 0) + d)) }

    func commit() {
        let t = text.replacingOccurrences(of: ",", with: ".").trimmingCharacters(in: .whitespaces)
        guard let d = Double(t), d.isFinite else {
            if !t.isEmpty { NSSound.beep() }
            text = show(value)
            return
        }
        set(.number(d))
        text = show(item.sanitize(.number(d))?.double ?? value)
    }
}

/// "HH:mm" as hour and minute menus (24 h).
private struct TimeControl: View {
    let value: String?
    let set: (String) -> Void

    var body: some View {
        let p = (value ?? "00:00").split(separator: ":").compactMap { Int($0) }
        let h = p.count == 2 ? p[0] : 0, m = p.count == 2 ? p[1] : 0
        HStack(spacing: 2) {
            Picker("", selection: Binding(get: { h }, set: { set(String(format: "%02d:%02d", $0, m)) })) {
                ForEach(0..<24, id: \.self) { Text(String(format: "%02d", $0)).tag($0) }
            }
            .labelsHidden().fixedSize()
            Text(":").foregroundStyle(.secondary)
            Picker("", selection: Binding(get: { m }, set: { set(String(format: "%02d:%02d", h, $0)) })) {
                ForEach(Array(stride(from: 0, to: 60, by: 5)) + (m % 5 == 0 ? [] : [m]), id: \.self) { Text(String(format: "%02d", $0)).tag($0) }
            }
            .labelsHidden().fixedSize()
        }
        .pickerStyle(.menu).controlSize(.small).monospacedDigit()
    }
}

/// "HH:MM-HH:MM" (empty = off) as two time pickers.
private struct RangeControl: View {
    let value: String
    let set: (String) -> Void

    var body: some View {
        let parts = value.split(separator: "-").map(String.init)
        if parts.count == 2 {
            HStack(spacing: 4) {
                TimeControl(value: parts[0], set: { set("\($0)-\(parts[1])") })
                Text("–").foregroundStyle(.secondary)
                TimeControl(value: parts[1], set: { set("\(parts[0])-\($0)") })
                Button { set("") } label: { Image(systemName: "xmark.circle.fill").foregroundStyle(.tertiary) }
                    .buttonStyle(.plain).help("Вимкнути").accessibilityLabel("Вимкнути")
            }
        } else {
            Button("Задати години") { set("23:00-07:00") }.controlSize(.small)
        }
    }
}

private struct TextControl: View {
    let value: String
    let set: (String) -> Void
    @State private var text = ""
    @FocusState private var focused: Bool

    var body: some View {
        TextField("", text: $text)
            .textFieldStyle(.roundedBorder).controlSize(.small)
            .font(.callout.monospacedDigit())
            .frame(maxWidth: .infinity)
            .focused($focused)
            .onSubmit { set(text) }
            .onChange(of: focused) { if !focused && text != value { set(text) } }
            .onAppear { text = value }
            .onChange(of: value) { if !focused { text = value } }
    }
}

enum Plural {
    /// 1 зміна, 2–4 зміни, 5+ змін (11–14 змін)
    static func changes(_ n: Int) -> String {
        let t = n % 100, u = n % 10
        if (11...14).contains(t) { return "\(n) змін" }
        return u == 1 ? "\(n) зміна" : (2...4).contains(u) ? "\(n) зміни" : "\(n) змін"
    }
}

/// Sticky bar under the page while edits are staged.
struct BotEditsBar: View {
    @EnvironmentObject var store: Store

    var body: some View {
        let n = store.botEdits.count
        HStack(spacing: Space.s) {
            Image(systemName: "pencil.circle.fill").foregroundStyle(Palette.blue).symbolRenderingMode(.hierarchical)
            Text(Plural.changes(n))
                .font(.callout.weight(.semibold)).monospacedDigit()
            Spacer()
            Button("Скасувати") { withAnimation(.snappy) { store.discardBotEdits() } }
                .buttonStyle(.plain).foregroundStyle(.secondary)
                .keyboardShortcut(.cancelAction)
            Button { store.applyBotEdits() } label: {
                Text("Застосувати…").font(.callout.weight(.semibold))
                    .padding(.horizontal, 14).padding(.vertical, 6)
                    .background(Capsule().fill(Palette.blue))
                    .foregroundStyle(.white)
            }
            .buttonStyle(.plain)
            .disabled(store.settingsPending || store.busy != nil || !store.comboProblems.isEmpty)
            .opacity(store.settingsPending || !store.comboProblems.isEmpty ? 0.5 : 1)
        }
        .padding(.leading, Space.l).padding(.trailing, Space.s).padding(.vertical, Space.s)
        .background(.regularMaterial, in: Capsule())
        .overlay(Capsule().strokeBorder(Color.primary.opacity(0.08), lineWidth: 0.5))
        .shadow(color: .black.opacity(0.18), radius: 14, y: 6)
        .padding(.horizontal, Space.l).padding(.bottom, Space.m)
    }
}
