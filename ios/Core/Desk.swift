// What the screen knows and what a person can press. The same rules as /hamza: nothing here decides anything;
// the Mac does. When the Mac cannot be read, old numbers are cleared so nothing stale looks current.
import Foundation
import Observation

public protocol CredentialKeeping: Sendable {
    func load() -> Credential?
    func save(_ credential: Credential?)
}

@MainActor @Observable
public final class DeskStore {
    public enum Phase: Equatable, Sendable {
        case needsAddress, signedOut, connecting, ready, notSetUp
        case offline(String)
    }

    public private(set) var phase: Phase = .needsAddress
    public private(set) var desk: Desk?
    public private(set) var pnl: Pnl?
    public private(set) var report: Report?
    public private(set) var journal: [JournalEntry] = []
    public private(set) var updated: Date?
    public private(set) var busy = false
    public private(set) var asking = false
    public var error: String?
    public var chatError: String?
    /// Set when Kill or OFF did not go through; stays until a person dismisses it.
    public var alarm: String?

    private var client: Client?
    private var credential: Credential?
    private let keeper: CredentialKeeping
    private var backOffUntil = Date.distantPast
    private var lastReport = Date.distantPast
    private var stops = 0  // OFF or Kill in flight

    public init(keeper: CredentialKeeping) {
        self.keeper = keeper
    }

    public var signedIn: Bool { credential != nil }

    public func use(server: URL?) {
        guard let server else { client = nil; clear(); phase = .needsAddress; return }
        if let old = client?.base, old != server { forget() }
        client = Client(base: server)
        credential = keeper.load()
        phase = credential == nil ? .signedOut : .connecting
    }

    public func login(user: String, password: String, code: String) async {
        guard let client else { return }
        error = nil; busy = true
        defer { busy = false }
        do {
            let new = try await client.login(user: user, password: password, code: code)
            credential = new
            keeper.save(new)
            phase = .connecting
            await refresh()
        } catch {
            self.error = error.localizedDescription
        }
    }

    public func logout() async {
        if let client, let credential { _ = try? await client.post("api/logout", [:], credential) }
        forget()
        phase = client == nil ? .needsAddress : .signedOut
    }

    private func forget() {
        credential = nil
        keeper.save(nil)
        clear()
    }

    private func clear() {
        desk = nil; pnl = nil; report = nil; journal = []; updated = nil
        lastReport = .distantPast
    }

    private func signedOutByServer() {
        forget()
        phase = .signedOut
        error = "The Mac ended this session. Sign in again with a new code."
    }

    /// One poll. The server allows 60 requests a minute from an address, shared with the Mac's own browser,
    /// so this stays well under it and backs off when told to.
    public func refresh(force: Bool = false) async {
        guard let client, let credential, stops == 0, force || Date() >= backOffUntil else { return }
        do {
            async let d = client.get(Desk.self, "api/hamza", credential)
            async let p = client.get(Pnl.self, "api/pnl", credential)
            let (desk, pnl) = try await (d, p)
            guard self.credential == credential else { return }
            self.desk = desk
            self.pnl = pnl
            updated = Date()
            phase = .ready
            if Date().timeIntervalSince(lastReport) > 60 { await refreshReport() }
        } catch {
            guard self.credential == credential else { return }
            failed(error)
        }
    }

    public func refreshReport() async {
        guard let client, let credential else { return }
        lastReport = Date()
        do {
            report = try await client.get(Report.self, "api/hamza/report", credential)
            journal = try await client.get([JournalEntry].self, "api/hamza/journal", credential)
        } catch {
            report = nil; journal = []
        }
    }

    private func failed(_ error: Error) {
        let api = error as? APIError ?? APIError(status: 0, message: error.localizedDescription)
        switch api.status {
        case 401: signedOutByServer()
        case 501: clear(); phase = .notSetUp
        case 429:
            backOffUntil = Date().addingTimeInterval(30)
            clear(); phase = .offline("Too many requests. Trying again in 30 seconds.")
        default: clear(); phase = .offline(api.message)
        }
    }

    private func act(_ path: String, _ body: [String: String] = [:], timeout: TimeInterval = 30) async {
        guard let client, let credential, !busy else { return }
        busy = true; error = nil
        do { try await client.post(path, body, credential, timeout: timeout) }
        catch let failure as APIError where failure.status == 401 { signedOutByServer() }
        catch { self.error = error.localizedDescription }
        busy = false
        await refresh(force: true)
    }

    public func turnOn() async { await act("api/hamza/on") }
    public func arm(code: String) async { await act("api/hamza/arm", ["code": code]) }
    public func pick(brain: String) async { await act("api/hamza/brain", ["brain": brain]) }
    public func backtest() async { await act("api/hamza/backtest"); await refreshReport() }
    public func resetBudget(code: String) async { await act("api/hamza/reset", ["code": code]); await refreshReport() }

    /// OFF, disarm and Kill never wait for another request.
    public func turnOff() async { await stop("api/hamza/off", "OFF did not go through") }
    public func disarm() async { await stop("api/hamza/disarm", "Disarm did not go through") }

    private func stop(_ path: String, _ failure: String) async {
        guard let client, let credential else {
            alarm = "\(failure): you are signed out. Use Kill on the Mac."
            return
        }
        error = nil; stops += 1
        do { try await client.post(path, [:], credential, timeout: 15) }
        catch { alarm = "\(failure). \(error.localizedDescription) Use Kill, or stop it on the Mac." }
        stops -= 1
        await refresh(force: true)
    }

    public func kill(flatten: Bool) async {
        guard let client, let credential else {
            alarm = "Kill did not go through: you are signed out. Use the Mac's dashboard or `bot kill` now."
            return
        }
        alarm = nil; stops += 1
        do {
            let data = try await client.post("api/kill", ["scope": "all", "action": flatten ? "flatten" : "freeze",
                                                          "reason": "Kill on the iPhone"], credential, timeout: 60)
            if let report = try? Wire.decode(KillReport.self, from: data), !report.unfinished.isEmpty {
                alarm = "Not finished on: \(report.unfinished.joined(separator: ", ")). Check those accounts now."
            } else if (try? Wire.decode(KillReport.self, from: data)) == nil {
                alarm = "Kill was sent but the answer could not be read. Check the Mac's dashboard."
            }
        } catch {
            alarm = "Kill did not go through. \(error.localizedDescription) Use the Mac's dashboard or `bot kill` now."
        }
        stops -= 1
        await refresh(force: true)
    }

    public func ask(_ text: String) async -> Bool {
        let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let client, let credential, !asking, !text.isEmpty else { return false }
        asking = true; chatError = nil
        defer { asking = false }
        do {
            try await client.post("api/hamza/chat", ["text": String(text.prefix(500))], credential, timeout: 150)
            await refresh(force: true)
            return true
        } catch {
            chatError = error.localizedDescription
            return false
        }
    }
}
