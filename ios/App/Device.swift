// What belongs to this phone: the Keychain session, the server address and when the signed install runs out.
import Foundation
import Security
import UserNotifications

/// Only the session cookie and CSRF token are kept, never the password or a code. The item stays on this phone.
struct Keychain: CredentialKeeping {
    private var query: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "kestrel.session",
         kSecAttrAccount as String: "desk"]
    }

    func load() -> Credential? {
        var find = query
        find[kSecReturnData as String] = true
        var found: CFTypeRef?
        guard SecItemCopyMatching(find as CFDictionary, &found) == errSecSuccess, let data = found as? Data else { return nil }
        return try? JSONDecoder().decode(Credential.self, from: data)
    }

    func save(_ credential: Credential?) {
        SecItemDelete(query as CFDictionary)
        guard let credential, let data = try? JSONEncoder().encode(credential) else { return }
        var add = query
        add[kSecValueData as String] = data
        add[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        SecItemAdd(add as CFDictionary, nil)
    }
}

enum Signing {
    /// Read from the profile Apple's signing put inside the app. There is none in the Simulator.
    static let expires: Date? = {
        guard let url = Bundle.main.url(forResource: "embedded", withExtension: "mobileprovision"),
              let data = try? Data(contentsOf: url),
              let start = data.range(of: Data("<?xml".utf8)),
              let end = data.range(of: Data("</plist>".utf8)),
              let plist = try? PropertyListSerialization.propertyList(from: data[start.lowerBound..<end.upperBound], format: nil),
              let profile = plist as? [String: Any]
        else { return nil }
        return profile["ExpirationDate"] as? Date
    }()

    static var summary: String {
        guard let expires else { return "Install expiry: not known on this build." }
        return "This install stops opening on \(expires.formatted(.dateTime.weekday(.wide).day().month().hour().minute()))."
    }

    static var soon: Bool { expires.map { $0.timeIntervalSinceNow < 2 * 86_400 } ?? false }

    /// A reminder on the phone itself the day before. Local notifications need no paid account.
    static func remind() async {
        guard let expires, expires.timeIntervalSinceNow > 86_400 else { return }
        let centre = UNUserNotificationCenter.current()
        guard (try? await centre.requestAuthorization(options: [.alert, .sound])) == true else { return }
        let content = UNMutableNotificationContent()
        content.title = "Reinstall Kestrel"
        content.body = "This app stops opening tomorrow. Reinstall it from the Mac. The bot itself keeps running."
        let when = Calendar.current.dateComponents([.year, .month, .day, .hour, .minute], from: expires.addingTimeInterval(-86_400))
        try? await centre.add(UNNotificationRequest(identifier: "expiry", content: content,
                                                    trigger: UNCalendarNotificationTrigger(dateMatching: when, repeats: false)))
    }
}
