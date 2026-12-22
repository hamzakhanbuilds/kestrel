// The four panels under the switch. Text from the AI is only ever shown as plain text.
import SwiftUI

private struct Level: View {
    let name, value: String
    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(name).font(.text(11)).foregroundStyle(Color.muted)
            Text(value).font(.number(14)).lineLimit(1).minimumScaleFactor(0.6)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

private struct Meta: View {
    let at: String?
    let title: String
    let model: String?
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Text(Show.time(at)).font(.number(11)).foregroundStyle(Color.muted)
            Text(title).font(.text(14, .medium))
            Spacer()
            if let model { Text(model).font(.number(10)).foregroundStyle(Color.muted).lineLimit(1) }
        }
    }
}

struct Feed: View {
    let desk: Desk
    var body: some View {
        LazyVStack(alignment: .leading, spacing: 0) {
            if desk.feed.isEmpty {
                Empty(title: "No trades yet", text: "Every look, trade and veto shows here with the model that made it. The feed starts again when the bot restarts.")
            }
            ForEach(Array(desk.feed.enumerated()), id: \.offset) { _, entry in
                VStack(alignment: .leading, spacing: 8) {
                    if let trade = entry.trade {
                        Meta(at: entry.at, title: "\(trade.side == "buy" ? "Bought" : "Sold") \(Show.amount(trade.quantity.value, digits: 8)) \(Show.symbol(trade.instrument))", model: entry.model)
                        HStack(spacing: 8) {
                            Level(name: "Entry", value: Show.price(trade.entry.value))
                            Level(name: "Stop", value: Show.price(trade.stop.value))
                            Level(name: "Target", value: Show.price(trade.target.value))
                            Level(name: "At risk \(trade.currency)", value: Show.amount(trade.risk.value))
                        }
                        Text(trade.reason).font(.text(13))
                        Text("Order \(trade.outcome).").font(.text(11)).foregroundStyle(Color.muted)
                    } else {
                        Meta(at: entry.at, title: entry.who, model: entry.model)
                        Text(entry.model.map { entry.text.replacingOccurrences(of: " (\($0))", with: "") } ?? entry.text).font(.text(13))
                    }
                }
                .padding(.vertical, 12)
                Rule()
            }
        }
    }
}

struct Positions: View {
    let desk: Desk
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if desk.positions.isEmpty {
                Empty(title: "No open positions", text: "A position appears here as soon as an order fills, with its stop.")
            }
            ForEach(desk.positions, id: \.instrument) { p in
                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        Text(Show.symbol(p.instrument)).font(.text(16, .medium))
                        Text(p.quantity.value > 0 ? "long" : "short").font(.text(12)).foregroundStyle(Color.muted)
                        Spacer()
                        Text("\(Show.signed(p.pnl?.value)) \(p.pnl == nil ? "" : desk.currency)")
                            .font(.number(16)).foregroundStyle((p.pnl?.value ?? 0) < 0 ? Color.dangerText : .ink)
                    }
                    HStack(spacing: 8) {
                        Level(name: "Size", value: Show.amount(abs(p.quantity.value), digits: 8))
                        Level(name: "Entry", value: Show.price(p.avgPrice.value))
                        Level(name: "Now", value: p.markPrice.map { Show.price($0.value) } ?? "not priced")
                        Level(name: "Stop", value: p.stopPrice.map { Show.price($0.value) } ?? "none")
                    }
                }
                .padding(.vertical, 12)
                Rule()
            }
        }
    }
}

struct Chat: View {
    let store: DeskStore
    let desk: Desk
    @State private var question = ""
    private let ideas = ["Why did you take the last trade?", "What would make you exit?", "What do you see in the market now?"]

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if desk.chat.isEmpty && !store.asking {
                Empty(title: "Ask about a trade", text: "The agent answers from the positions, the feed and current prices.")
                ForEach(ideas, id: \.self) { idea in
                    Button { send(idea) } label: { Text(idea).font(.text(14)).frame(maxWidth: .infinity, minHeight: 44, alignment: .leading) }
                    Rule()
                }
            }
            ForEach(Array(desk.chat.enumerated()), id: \.offset) { _, m in
                VStack(alignment: .leading, spacing: 4) {
                    if let model = m.model { Meta(at: m.at, title: m.who, model: model) }
                    Text(m.text).font(.text(14))
                }
                .padding(.leading, m.who == "You" ? 24 : 0)
                .overlay(alignment: .leading) { if m.who == "You" { Rectangle().fill(Color.gold).frame(width: 1).padding(.leading, 12) } }
                .padding(.vertical, 8)
            }
            if store.asking { Text("Thinking…").font(.text(13)).foregroundStyle(Color.muted).padding(.vertical, 8) }
            if let error = store.chatError { Text(error).font(.text(13)).foregroundStyle(Color.dangerText) }
            HStack {
                TextField("Ask about a trade or the market", text: $question)
                    .font(.text(15)).submitLabel(.send).onSubmit { send(question) }
                Button("Send") { send(question) }.font(.text(14, .medium)).foregroundStyle(Color.goldText)
                    .frame(minHeight: 44).disabled(store.asking || question.isEmpty)
            }
            .overlay(alignment: .bottom) { Rule() }
            Text(desk.usage.kind == "requests"
                 ? "Chat cannot trade or change limits. On the free tier Google may read what you type, so leave out personal details."
                 : "Chat cannot trade or change limits. Each answer costs a little of the daily AI budget.")
                .font(.text(11)).foregroundStyle(Color.muted).padding(.vertical, 8)
        }
    }

    private func send(_ text: String) {
        Task { if await store.ask(text), question == text { question = "" } }
    }
}

/// What the web desk leaves to `bot desk`: survival budget, AI costs, the backtest gate, learning and the journal.
struct Record: View {
    let store: DeskStore
    let desk: Desk
    @State private var code = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if let report = store.report {
                survival(report)
                Rule()
                costs(report)
                Rule()
                backtest(report)
                Rule()
                learning(report.learning)
                Rule()
                journal
            } else {
                Empty(title: "No record yet", text: "The bot did not send its report. Pull down to try again.")
            }
        }
    }

    private func heading(_ text: String) -> some View {
        Text(text).font(.text(12)).foregroundStyle(Color.muted).padding(.top, 14)
    }

    private func note(_ text: String) -> some View {
        Text(text).font(.text(11)).foregroundStyle(Color.muted).padding(.bottom, 10)
    }

    private func survival(_ r: Report) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            heading("Survival budget")
            if let budget = r.survivalBudget?.value, let left = r.survivalLeft?.value {
                Stat(title: r.shutDown ? "Shut down" : "Left", value: "\(Show.amount(left)) of \(Show.amount(budget)) \(desk.currency)",
                     loss: r.shutDown, part: max(0, budget - left), whole: budget)
                note("Trading losses and AI costs both come out of it. At zero the desk shuts down until a person resets it.")
                TextField("Authenticator code to reset", text: $code).keyboardType(.numberPad).textContentType(.oneTimeCode).modifier(Field())
                Button("Reset the budget") {
                    let typed = code
                    code = ""
                    Task { await store.resetBudget(code: typed) }
                }
                .buttonStyle(Outline()).disabled(code.count < 6 || store.busy)
                note("Resetting starts the budget and cost count again and turns auto trading OFF.")
            } else {
                note("No budget is set on the Mac, so the rule is off in paper mode and live mode stays shut.")
            }
        }
    }

    private func costs(_ r: Report) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            heading("AI cost since \(Show.day(r.since))")
            Text("$\(Show.amount(r.aiCostUsd.value, digits: 4, minimum: 2))").font(.number(22))
            note("\(r.aiCalls) requests, \(r.aiTokens) tokens. Today $\(Show.amount(r.aiCostTodayUsd.value, digits: 4, minimum: 2)).")
            ForEach(r.aiByModel.keys.sorted(), id: \.self) { model in
                if let c = r.aiByModel[model] { note("\(model): \(c.calls) requests, $\(Show.amount(c.costUsd.value, digits: 4, minimum: 2))") }
            }
        }
    }

    private func backtest(_ r: Report) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            heading("Backtest gate (needed before live)")
            if r.backtests.isEmpty { note("No model has been tested yet.") }
            ForEach(r.backtests.keys.sorted(), id: \.self) { model in
                if let b = r.backtests[model] {
                    HStack {
                        Text(model).font(.number(12))
                        Spacer()
                        Text(b.passed ? "Passed" : "Not passed").font(.text(13, .medium)).foregroundStyle(b.passed ? Color.goldText : .dangerText)
                    }
                    note("\(Show.day(b.at)). \(b.trades ?? 0) trades, result \(Show.signed(b.net?.value)) \(b.currency ?? ""), worst fall \(Show.amount(b.maxDrawdownPct?.value ?? 0))%."
                         + ((b.reasons?.isEmpty == false) ? " " + b.reasons!.joined(separator: "; ") + "." : ""))
                }
            }
            if let error = r.backtestError { Text(error).font(.text(13)).foregroundStyle(Color.dangerText) }
            Button(r.backtestRunning ? "Backtest running…" : "Run a backtest") { Task { await store.backtest() } }
                .buttonStyle(Outline()).disabled(r.backtestRunning || desk.on || store.busy)
            if let error = store.error { Text(error).font(.text(13)).foregroundStyle(Color.dangerText) }
            note("Turn auto trading OFF first. It can use up to 200 AI requests. Passing does not predict profit.")
        }
    }

    private func learning(_ l: Report.Learning) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            heading("Learning")
            Text("\(l.lessons) lessons from \(l.closedTrades) closed trades").font(.text(15))
            ForEach(Array(l.blocks.enumerated()), id: \.offset) { n, b in
                note("Block \(n + 1): \(b.trades) trades, \(b.wonPct)% won, average \(Show.signed(b.averageResult.value)) \(desk.currency)")
            }
            note((l.enoughToJudge ? "" : "Not enough trades to judge. ") + l.note)
        }
    }

    private var journal: some View {
        VStack(alignment: .leading, spacing: 0) {
            heading("Trade journal")
            if store.journal.isEmpty { note("No trades recorded yet.") }
            ForEach(Array(store.journal.enumerated()), id: \.offset) { _, t in
                VStack(alignment: .leading, spacing: 6) {
                    Meta(at: t.at, title: "\(t.side == "sell" ? "Sell" : "Buy") \(Show.symbol(t.instrument ?? ""))", model: t.model)
                    HStack(spacing: 8) {
                        Level(name: "Entry", value: t.entry.map { Show.price($0.value) } ?? "")
                        Level(name: "Stop", value: t.stop.map { Show.price($0.value) } ?? "")
                        Level(name: "Target", value: t.target.map { Show.price($0.value) } ?? "")
                        Level(name: "Result", value: t.result.map { Show.signed($0.value) } ?? "open")
                    }
                    if let reason = t.reason { Text(reason).font(.text(13)) }
                    if let exit = t.exitReason { note("Closed by \(exit).") }
                }
                .padding(.vertical, 10)
                Rule()
            }
        }
    }
}
