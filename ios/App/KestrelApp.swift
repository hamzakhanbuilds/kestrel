import SwiftUI

@main
struct KestrelApp: App {
    var body: some Scene {
        WindowGroup { Root().preferredColorScheme(.dark) }
    }
}

struct Root: View {
    @State private var store = DeskStore(keeper: Keychain())
    @AppStorage("server") private var server = ""
    @Environment(\.scenePhase) private var scene
    @State private var settings = false

    var body: some View {
        ZStack {
            Color.bg.ignoresSafeArea()
            switch store.phase {
            case .needsAddress: SetUp(server: $server)
            case .signedOut: SignIn(store: store, server: $server)
            default: DeskView(store: store, openSettings: { settings = true })
            }
        }
        .foregroundStyle(Color.ink)
        .tint(.gold)
        .sheet(isPresented: $settings) { Settings(store: store, server: $server) }
        .onChange(of: server, initial: true) { store.use(server: ServerAddress.url(from: server)) }
        .task(id: scene == .active) {
            guard scene == .active else { return }
            while !Task.isCancelled {
                await store.refresh()
                try? await Task.sleep(for: .seconds(5))
            }
        }
        .task { await start() }
    }

    private func start() async {
        #if DEBUG
        // Screenshots and tests only: signs in to the throwaway server on this computer (ios/dev/demo_server.py).
        if let demo = ProcessInfo.processInfo.environment["KESTREL_DEMO"], let url = ServerAddress.url(from: demo),
           url.host == "127.0.0.1" {
            await Demo.run(store: store, url: url) { server = demo }
            return
        }
        #endif
        await Signing.remind()
    }
}

#if DEBUG
enum Demo {
    @MainActor static func run(store: DeskStore, url: URL, adopt: () -> Void) async {
        func value(_ path: String) async -> String {
            let data = try? await URLSession.shared.data(from: url.appendingPathComponent(path)).0
            return data.flatMap { try? JSONDecoder().decode([String: String].self, from: $0) }?["value"] ?? ""
        }
        let what = ProcessInfo.processInfo.environment["KESTREL_DEMO_STATE"] ?? "trading"
        adopt()
        store.use(server: url)
        if what == "signin" { await store.logout(); return }
        await store.login(user: "owner", password: await value("demo/password"), code: await value("demo/code"))
        if store.desk?.on != true {  // only the first launch trades and asks
            await store.turnOn()
            _ = await value("demo/look")
            _ = await store.ask("Why did you take the last trade?")
        }
        await store.refresh(force: true)
        await store.refreshReport()
    }
}
#endif
