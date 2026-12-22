// One screen, in the order of the web desk: Kill and the account on top, the switch, then what the AI did.
import SwiftUI

enum Tab: String, CaseIterable { case trades = "Trades", positions = "Positions", chat = "Chat", record = "Record" }

struct DeskView: View {
    let store: DeskStore
    var openSettings: () -> Void
    @State private var tab = DeskView.firstTab
    @State private var killing = false

    private static var firstTab: Tab {
        #if DEBUG
        if let name = ProcessInfo.processInfo.environment["KESTREL_TAB"], let tab = Tab(rawValue: name) { return tab }
        #endif
        return .trades
    }

    var body: some View {
        VStack(spacing: 0) {
            header
            Rule()
            if let alarm = store.alarm {
                VStack(alignment: .leading, spacing: 8) {
                    Text(alarm).font(.text(14, .medium))
                    Button("I have checked") { store.alarm = nil }.buttonStyle(Outline(color: .ink))
                }
                .padding(16).frame(maxWidth: .infinity, alignment: .leading).background(Color.danger)
            }
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(spacing: 0) {
                        if let desk = store.desk, let pnl = store.pnl {
                            Stats(desk: desk, pnl: pnl)
                            Rule()
                            Switch(store: store, desk: desk)
                            Rule()
                            Models(store: store, desk: desk)
                            Rule()
                            tabs(desk).id("tabs")
                            Rule()
                            switch tab {
                            case .trades: Feed(desk: desk)
                            case .positions: Positions(desk: desk)
                            case .chat: Chat(store: store, desk: desk)
                            case .record: Record(store: store, desk: desk)
                            }
                            Rule()
                            Text(desk.mode == "live" ? "Real money. You can lose it. Profit is never guaranteed."
                                 : "Practice money only. Profit is never guaranteed.")
                                .font(.text(11)).foregroundStyle(Color.muted).padding(.vertical, 12)
                        } else {
                            unavailable
                        }
                    }
                    .padding(.horizontal, 16)
                }
                .scrollDismissesKeyboard(.interactively)
                .refreshable { await store.refresh(force: true) }
                #if DEBUG
                .task(id: store.report != nil) {
                    guard ProcessInfo.processInfo.environment["KESTREL_SCROLL"] != nil, store.report != nil else { return }
                    try? await Task.sleep(for: .seconds(1))
                    proxy.scrollTo("tabs", anchor: .top)
                }
                #endif
            }
        }
        .confirmationDialog("Stop trading", isPresented: $killing, titleVisibility: .visible) {
            Button("Freeze") { Task { await store.kill(flatten: false) } }
            Button("Close everything", role: .destructive) { Task { await store.kill(flatten: true) } }
            Button("Keep running", role: .cancel) {}
        } message: {
            Text("Freeze stops new orders and keeps your positions. Close everything also sells or buys back every open position.")
        }
    }

    private var mode: (String, Color) {
        guard let desk = store.desk else {
            switch store.phase {
            case .notSetUp: return ("Not set up", .muted)
            case .offline: return ("Not connected", .dangerText)
            default: return ("Connecting", .muted)
            }
        }
        if desk.killSwitch != "armed" { return ("Stopped", .dangerText) }
        return desk.mode == "live" ? ("Live mode", .dangerText) : ("Paper mode", .muted)
    }

    private var header: some View {
        HStack(spacing: 10) {
            Button(action: openSettings) {
                Image("Mark").resizable().frame(width: 26, height: 26).frame(width: 36, height: 44)
            }
            .accessibilityLabel("Settings")
            VStack(alignment: .leading, spacing: 0) {
                Text("KESTREL").font(.text(15)).tracking(3)
                HStack(spacing: 5) {
                    Circle().fill(mode.1 == .muted ? Color.gold : mode.1).frame(width: 5, height: 5)
                    Text(mode.0).font(.text(11)).foregroundStyle(mode.1)
                    if let at = store.updated { Text(at, format: .dateTime.hour().minute().second()).font(.number(10)).foregroundStyle(Color.muted) }
                }
                .lineLimit(1)
            }
            Spacer()
            if store.desk?.armed == true {
                Button("Disarm") { Task { await store.disarm() } }.buttonStyle(Outline())
            }
            Button("Kill") { killing = true }.buttonStyle(Outline(color: .danger, label: .dangerText))
        }
        .padding(.horizontal, 16).padding(.vertical, 8)
    }

    @ViewBuilder private var unavailable: some View {
        VStack(alignment: .leading, spacing: 12) {
            switch store.phase {
            case .notSetUp:
                Empty(title: "Not set up", text: "The Hamza desk is off on the Mac. Add an AI key, turn on ai and ai.hamza, then restart the bot.")
            case .offline(let why):
                Empty(title: "Not connected", text: why)
                Button("Turn auto trading OFF") { Task { await store.turnOff() } }.buttonStyle(Outline())
            default:
                ProgressView().padding(.top, 40).frame(maxWidth: .infinity)
            }
        }
    }

    private func tabs(_ desk: Desk) -> some View {
        HStack(spacing: 0) {
            ForEach(Tab.allCases, id: \.self) { item in
                Button { tab = item } label: {
                    Text(item == .positions ? "Positions \(desk.positions.count)" : item.rawValue)
                        .font(.text(13)).foregroundStyle(tab == item ? Color.ink : .muted)
                        .frame(maxWidth: .infinity, minHeight: 44)
                        .overlay(alignment: .bottom) { if tab == item { Rectangle().fill(Color.gold).frame(height: 1) } }
                }
                .accessibilityAddTraits(tab == item ? .isSelected : [])
            }
        }
    }
}
