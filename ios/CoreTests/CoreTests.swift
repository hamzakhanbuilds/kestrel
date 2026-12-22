import XCTest
@testable import KestrelCore

private final class Memory: CredentialKeeping, @unchecked Sendable {
    var held: Credential?
    func load() -> Credential? { held }
    func save(_ credential: Credential?) { held = credential }
}

final class CoreTests: XCTestCase {
    func testOnlyHttpsExceptToThisComputer() {
        XCTAssertEqual(ServerAddress.url(from: "mac.example.ts.net:8444")?.absoluteString, "https://mac.example.ts.net:8444")
        XCTAssertEqual(ServerAddress.url(from: "http://127.0.0.1:8799/x?y")?.absoluteString, "http://127.0.0.1:8799")
        XCTAssertNil(ServerAddress.url(from: "http://192.168.1.5:8443"))
        XCTAssertNil(ServerAddress.url(from: "http://mac.example.ts.net"))
        XCTAssertNil(ServerAddress.url(from: "https://a:b@host"))
        XCTAssertNil(ServerAddress.url(from: "  "))
    }

    func testMoneyIsReadExactlyAndTimesWithMicroseconds() throws {
        let n = try Wire.decode([Num].self, from: Data(#"["100000.10", 3]"#.utf8))
        XCTAssertEqual(n[0].value, Decimal(string: "100000.10"))
        XCTAssertNotNil(Wire.date("2026-10-01T15:00:00.123456+00:00"))
        XCTAssertNotNil(Wire.date("2026-10-01T15:00:00+00:00"))
    }

    /// Against a throwaway server with simulated brokers (ios/dev/demo_server.py). Skipped without one.
    @MainActor func testAgainstARunningDesk() async throws {
        guard let address = ProcessInfo.processInfo.environment["KESTREL_DEMO"],
              let url = ServerAddress.url(from: address) else { throw XCTSkip("no demo server") }
        func demo(_ path: String) async throws -> String {
            let (data, _) = try await URLSession.shared.data(from: url.appendingPathComponent(path))
            return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: String])["value"]!
        }
        let memory = Memory()
        let store = DeskStore(keeper: memory)
        store.use(server: url)
        XCTAssertEqual(store.phase, .signedOut)

        await store.login(user: "owner", password: "wrong", code: "000000")
        XCTAssertNotNil(store.error)
        XCTAssertNil(memory.held)

        let password = try await demo("demo/password")
        await store.login(user: "owner", password: password, code: try await demo("demo/code"))
        XCTAssertEqual(store.phase, .ready, store.error ?? "")
        XCTAssertNotNil(memory.held)
        XCTAssertNotNil(store.pnl?.equity)
        XCTAssertNotNil(store.report)

        XCTAssertEqual(store.desk?.on, false)
        await store.turnOn()
        XCTAssertEqual(store.desk?.on, true, store.error ?? "")
        _ = try await demo("demo/look")
        await store.refresh(force: true)
        XCTAssertEqual(store.desk?.positions.first?.instrument, "XNAS:AAPL")
        XCTAssertNotNil(store.desk?.feed.first { $0.trade != nil })
        await store.refreshReport()
        XCTAssertEqual(store.journal.first?.instrument, "XNAS:AAPL")

        let asked = await store.ask("Why that trade?")
        XCTAssertTrue(asked, store.chatError ?? "")
        XCTAssertEqual(store.desk?.chat.last?.who, "Agent")

        await store.turnOff()
        XCTAssertEqual(store.desk?.on, false)
        XCTAssertNil(store.alarm)

        await store.arm(code: "000000")  // paper: nothing to arm
        XCTAssertNotNil(store.error)

        await store.kill(flatten: false)
        XCTAssertNil(store.alarm, store.alarm ?? "")
        XCTAssertNotEqual(store.desk?.killSwitch, "armed")
        await store.turnOn()
        XCTAssertEqual(store.desk?.on, false)

        await store.logout()
        XCTAssertNil(memory.held)
        await store.kill(flatten: false)
        XCTAssertNotNil(store.alarm)
    }
}
