// Talks to the dashboard on the Mac exactly as the /hamza page does: sign-in cookie plus CSRF token.
// No Origin header is sent, so the server's same-origin rule is not loosened.
import Foundation

public struct APIError: LocalizedError, Sendable, Equatable {
    /// 0 means the Mac did not answer.
    public let status: Int
    public let message: String
    public var errorDescription: String? { message }
    public init(status: Int, message: String) { self.status = status; self.message = message }
}

public struct Credential: Codable, Sendable, Equatable {
    public var cookie: String  // "bot_session=…"
    public var csrf: String
}

public enum ServerAddress {
    /// HTTPS only. Plain HTTP is allowed to this computer alone, for testing in the Simulator.
    public static func url(from text: String) -> URL? {
        var text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if text.isEmpty { return nil }
        if !text.contains("://") { text = "https://" + text }
        guard var parts = URLComponents(string: text), let host = parts.host, !host.isEmpty,
              parts.user == nil, parts.password == nil else { return nil }
        let loopback = host == "127.0.0.1" || host == "localhost"
        guard parts.scheme == "https" || (parts.scheme == "http" && loopback) else { return nil }
        parts.path = ""; parts.query = nil; parts.fragment = nil
        return parts.url
    }
}

private final class NoRedirects: NSObject, URLSessionTaskDelegate, Sendable {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)  // the sign-in cookie never follows a redirect elsewhere
    }
}

public final class Client: Sendable {
    public let base: URL
    private let session: URLSession

    public init(base: URL) {
        self.base = base
        let config = URLSessionConfiguration.ephemeral
        config.httpShouldSetCookies = false
        config.httpCookieStorage = nil
        config.urlCache = nil
        config.waitsForConnectivity = false
        session = URLSession(configuration: config, delegate: NoRedirects(), delegateQueue: nil)
    }

    private func send(_ path: String, body: [String: String]?, credential: Credential?, timeout: TimeInterval)
        async throws -> (Data, HTTPURLResponse) {
        var request = URLRequest(url: base.appendingPathComponent(path), timeoutInterval: timeout)
        if let body {
            request.httpMethod = "POST"
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONEncoder().encode(body)
            if let csrf = credential?.csrf { request.setValue(csrf, forHTTPHeaderField: "X-CSRF-Token") }
        }
        if let cookie = credential?.cookie { request.setValue(cookie, forHTTPHeaderField: "Cookie") }
        let data: Data, response: URLResponse
        do {
            (data, response) = try await session.data(for: request)
        } catch {
            throw APIError(status: 0, message: "The bot is not answering. Check the Mac is on and Tailscale is connected.")
        }
        guard let http = response as? HTTPURLResponse else { throw APIError(status: 0, message: "Not a web answer.") }
        guard (200..<300).contains(http.statusCode) else {
            let detail = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["detail"] as? String
            throw APIError(status: http.statusCode, message: detail ?? "That did not work.")
        }
        return (data, http)
    }

    public func login(user: String, password: String, code: String) async throws -> Credential {
        let (data, http) = try await send("api/login", body: ["user": user, "password": password, "code": code],
                                          credential: nil, timeout: 20)
        let info = try Wire.decode(SessionInfo.self, from: data)
        guard let csrf = info.csrf,
              let cookie = http.value(forHTTPHeaderField: "Set-Cookie")?.split(separator: ";").first
        else { throw APIError(status: http.statusCode, message: "The Mac did not start a session.") }
        return Credential(cookie: String(cookie), csrf: csrf)
    }

    public func get<T: Decodable & Sendable>(_ type: T.Type, _ path: String, _ credential: Credential) async throws -> T {
        let (data, _) = try await send(path, body: nil, credential: credential, timeout: 12)
        do { return try Wire.decode(T.self, from: data) } catch {
            throw APIError(status: 200, message: "The bot's answer could not be read. The app and the bot may be different versions.")
        }
    }

    @discardableResult
    public func post(_ path: String, _ body: [String: String] = [:], _ credential: Credential,
                     timeout: TimeInterval = 30) async throws -> Data {
        try await send(path, body: body, credential: credential, timeout: timeout).0
    }
}
