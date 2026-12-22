// The shapes the Mac's dashboard answers with. The server sends money as text, so it is read as Decimal, never Double.
import Foundation

public struct Num: Decodable, Sendable, Equatable {
    public let value: Decimal
    public init(_ value: Decimal) { self.value = value }
    public init(from decoder: Decoder) throws {
        let box = try decoder.singleValueContainer()
        if let text = try? box.decode(String.self) {
            guard let value = Decimal(string: text, locale: Locale(identifier: "en_US_POSIX")) else {
                throw DecodingError.dataCorruptedError(in: box, debugDescription: "not a number: \(text)")
            }
            self.value = value
        } else {
            value = try box.decode(Decimal.self)
        }
    }
}

public struct Desk: Decodable, Sendable {
    public struct Brain: Decodable, Sendable, Identifiable {
        public let key, label, model: String
        public let available: Bool
        public let missing: String?
        public var id: String { key }
    }
    public struct Usage: Decodable, Sendable {
        public let kind: String
        public let used, limit: Num
        public let chat: Int?
        public let refused: Bool?
    }
    public struct Message: Decodable, Sendable {
        public let at: String?
        public let who, text: String
        public let model: String?
    }
    public struct Trade: Decodable, Sendable {
        public let side, instrument, outcome, currency, reason: String
        public let quantity, entry, stop, target, risk: Num
    }
    public struct Entry: Decodable, Sendable {
        public let at: String
        public let who, text: String
        public let model: String?
        public let trade: Trade?
    }
    public struct Position: Decodable, Sendable {
        public let instrument: String
        public let quantity, avgPrice: Num
        public let markPrice, stopPrice, pnl: Num?
    }

    public let mode, brain, killSwitch, currency: String
    public let brains: [Brain]
    public let usage: Usage
    public let chat: [Message]
    public let dayStartEquity, openPnl: Num?
    public let engineDailyLossPct, dailyLossLimitPct: Num
    public let on, armed, needsArming: Bool
    public let blocked: String?
    public let maxLossesInARow, everyMinutes: Int
    public let instruments: [String]
    public let feed: [Entry]
    public let positions: [Position]
}

public struct Pnl: Decodable, Sendable {
    public let currency: String
    public let equity: Num?
    public let realizedToday: Num
    public let partial: Bool
}

public struct Report: Decodable, Sendable {
    public struct ModelCost: Decodable, Sendable {
        public let calls, tokens: Int
        public let costUsd: Num
    }
    public struct Block: Decodable, Sendable {
        public let trades, wonPct: Int
        public let averageResult: Num
    }
    public struct Learning: Decodable, Sendable {
        public let lessons, closedTrades: Int
        public let enoughToJudge: Bool
        public let blocks: [Block]
        public let note: String
    }
    public struct Backtest: Decodable, Sendable {
        public let at: String
        public let passed: Bool
        public let trades: Int?
        public let net: Num?
        public let currency: String?
        public let maxDrawdownPct: Num?
        public let reasons: [String]?
    }
    public let survivalBudget, survivalLeft: Num?
    public let shutDown: Bool
    public let since: String
    public let aiCalls, aiTokens: Int
    public let aiCostUsd, aiCostTodayUsd: Num
    public let aiByModel: [String: ModelCost]
    public let learning: Learning
    public let backtests: [String: Backtest]
    public let backtestRunning: Bool
    public let backtestError: String?
}

public struct JournalEntry: Decodable, Sendable {
    public let at: String
    public let instrument, side, model, reason: String?
    public let entry, stop, target: Num?
    public let closedAt, exitReason: String?
    public let result: Num?
}

public struct KillReport: Decodable, Sendable {
    public struct Outcome: Decodable, Sendable {
        public let status: String
    }
    public let action: String
    public let accounts: [String: Outcome]
    /// Accounts the freeze or close did not finish on. These need a person to look.
    public var unfinished: [String] { accounts.filter { $0.value.status != "done" }.keys.sorted() }
}

public struct SessionInfo: Decodable, Sendable {
    public let authenticated: Bool
    public let csrf: String?
    public let user: String?
}

public enum Wire {
    public static func decode<T: Decodable>(_ type: T.Type, from data: Data) throws -> T {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(type, from: data)
    }

    /// The server writes times like 2026-10-01T15:00:00.123456+00:00.
    public static func date(_ text: String?) -> Date? {
        guard var text else { return nil }
        if let dot = text.firstIndex(of: ".") {
            let end = text[text.index(after: dot)...].firstIndex { !$0.isNumber } ?? text.endIndex
            text.removeSubrange(dot..<end)
        }
        return ISO8601DateFormatter().date(from: text)
    }
}
