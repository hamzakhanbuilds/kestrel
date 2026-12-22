// The account figures, the big ON/OFF switch and the model picker.
import SwiftUI

struct Stats: View {
    let desk: Desk
    let pnl: Pnl

    var body: some View {
        let today = desk.openPnl.map { pnl.realizedToday.value + $0.value }
        VStack(alignment: .leading, spacing: 0) {
            Stat(title: "Equity", value: pnl.equity.map { Show.amount($0.value) } ?? "unavailable", size: 38,
                 sub: pnl.equity == nil ? "The broker did not answer." : pnl.currency + (pnl.partial ? ", not every account answered" : ""))
            Rule()
            HStack(alignment: .top, spacing: 16) {
                Stat(title: "Today", value: Show.signed(today), loss: (today ?? 0) < 0,
                     sub: "closed \(Show.signed(pnl.realizedToday.value))\nopen \(Show.signed(desk.openPnl?.value))")
                risk
            }
            Rule()
            use
        }
    }

    private var risk: some View {
        let limit = desk.engineDailyLossPct.value
        let start = desk.dayStartEquity?.value
        let known = pnl.equity != nil && !pnl.partial
        var lost: Decimal = 0
        if let start, start != 0, let equity = pnl.equity?.value, known { lost = max(0, (start - equity) / start * 100) }
        let value = !known ? "unavailable" : "\(Show.amount(lost))% of \(Show.amount(limit))%"
        let sub = !known ? "Needs every account's equity"
            : start.map { "Stops at \(Show.amount($0 * limit / 100)) \(desk.currency) down" } ?? "No loss counted yet"
        return Stat(title: "Risk budget used", value: value, sub: sub, part: lost, whole: limit)
    }

    private var use: some View {
        let u = desk.usage
        if u.kind == "requests" {
            return Stat(title: "Free requests today", value: "\(Show.amount(u.used.value)) of ~\(Show.amount(u.limit.value))",
                        sub: u.refused == true ? "Used up. No new trades." : "\(u.chat ?? 0) chat, limit estimated",
                        part: u.used.value, whole: u.limit.value)
        }
        return Stat(title: "AI spend today", value: "$\(Show.amount(u.used.value, minimum: 2)) of $\(Show.amount(u.limit.value))",
                    sub: "New looks stop at 80%", part: u.used.value, whole: u.limit.value)
    }
}

struct Stat: View {
    let title, value: String
    var size: CGFloat = 19
    var loss = false
    var sub = ""
    var part: Decimal? = nil
    var whole: Decimal = 0

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title).font(.text(12)).foregroundStyle(Color.muted)
            Text(value).font(.number(size)).foregroundStyle(loss ? Color.dangerText : .ink)
                .lineLimit(1).minimumScaleFactor(0.6)
            if let part {
                let share = whole > 0 ? min(1, NSDecimalNumber(decimal: part / whole).doubleValue) : 0
                GeometryReader { box in
                    ZStack(alignment: .leading) {
                        Color.line
                        (share >= 0.8 ? Color.dangerText : .gold).frame(width: box.size.width * share)
                    }
                }
                .frame(height: 2).accessibilityHidden(true)
            }
            if !sub.isEmpty { Text(sub).font(.text(11)).foregroundStyle(Color.muted) }
        }
        .padding(.vertical, 10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .combine)
    }
}

struct Switch: View {
    let store: DeskStore
    let desk: Desk
    @State private var code = ""

    var body: some View {
        let live = desk.mode == "live"
        let money = live ? "real money" : "practice money"
        let rules = "Stops for the day at a \(Show.amount(desk.dailyLossLimitPct.value))% loss or after \(desk.maxLossesInARow) losses in a row. The Risk Engine can veto any trade."
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text(desk.on ? "Auto trading is ON" : "Auto trading is OFF").font(.text(22))
                Spacer()
                Circle().fill(desk.on ? Color.gold : .clear).stroke(desk.on ? Color.gold : .muted).frame(width: 8, height: 8)
                    .accessibilityHidden(true)
            }
            if desk.needsArming {
                Text("ON lets the AI trade real money without asking you each time. \(rules) Open positions and price gaps can lose more than that.")
                    .font(.text(13)).foregroundStyle(Color.dangerText)
                TextField("6-digit code from your authenticator", text: $code)
                    .keyboardType(.numberPad).textContentType(.oneTimeCode).modifier(Field())
            }
            HStack(spacing: 0) {
                side("OFF", lit: !desk.on, fill: .surface2, label: .ink) { if desk.on { Task { await store.turnOff() } } }
                side("ON", lit: desk.on, fill: .gold, label: .onGold) {
                    guard !desk.on else { return }
                    if desk.needsArming {
                        let typed = code
                        code = ""
                        Task { await store.arm(code: typed) }
                    } else {
                        Task { await store.turnOn() }
                    }
                }
                .disabled(desk.blocked != nil || store.busy || (desk.needsArming && code.count < 6))
                .opacity(desk.blocked != nil ? 0.45 : 1)
            }
            .padding(3).overlay(Capsule().stroke(Color.line))
            if let blocked = desk.blocked {
                Text("It cannot be switched on: \(blocked).").font(.text(13)).foregroundStyle(Color.muted)
            } else if desk.on {
                Text("Looking at \(desk.instruments.map(Show.symbol).joined(separator: ", ")) every \(desk.everyMinutes) minutes and trading \(money) on its own. \(rules)")
                    .font(.text(13)).foregroundStyle(Color.muted)
                Text("OFF stops new trades at once. Open positions keep their stops and targets.").font(.text(11)).foregroundStyle(Color.muted)
            } else {
                Text(desk.needsArming ? "Type your code, then press ON." : "When ON, the AI trades \(money) on its own. \(rules)")
                    .font(.text(13)).foregroundStyle(Color.muted)
            }
            if let error = store.error { Text(error).font(.text(13)).foregroundStyle(Color.dangerText) }
        }
        .padding(.vertical, 16)
        .sensoryFeedback(.impact, trigger: desk.on)
    }

    private func side(_ name: String, lit: Bool, fill: Color, label: Color, press: @escaping () -> Void) -> some View {
        Button(action: press) {
            Text(name).font(.text(12, .medium)).tracking(3)
                .foregroundStyle(lit ? label : .muted)
                .frame(maxWidth: .infinity, minHeight: 44)
                .background(lit ? fill : .clear, in: Capsule())
                .contentShape(Capsule())
        }
        .accessibilityAddTraits(lit ? .isSelected : [])
    }
}

struct Models: View {
    let store: DeskStore
    let desk: Desk

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text("Model").font(.text(12)).foregroundStyle(Color.muted).padding(.vertical, 10)
            ForEach(desk.brains) { brain in
                let picked = brain.key == desk.brain
                Button { if !picked { Task { await store.pick(brain: brain.key) } } } label: {
                    HStack(spacing: 12) {
                        Circle().stroke(picked ? Color.gold : .muted, lineWidth: picked ? 3 : 1).frame(width: 9, height: 9)
                        VStack(alignment: .leading) {
                            Text(brain.label).font(.text(14, .medium))
                            Text(!brain.available ? (brain.missing ?? "Not set up") : picked || !desk.on ? brain.model : "Turn OFF to change")
                                .font(.text(11)).foregroundStyle(Color.muted)
                        }
                        Spacer()
                    }
                    .frame(minHeight: 44).contentShape(Rectangle())
                }
                .disabled(!brain.available || (desk.on && !picked) || store.busy)
                .accessibilityAddTraits(picked ? .isSelected : [])
            }
        }
        .padding(.bottom, 10)
    }
}
