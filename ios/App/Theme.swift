// The approved graphite and gold of the /hamza screen (values from bot/interfaces/static/tokens.css, data-desk grade).
import SwiftUI

extension Color {
    init(hex: UInt32) {
        self.init(.sRGB, red: Double((hex >> 16) & 0xFF) / 255, green: Double((hex >> 8) & 0xFF) / 255, blue: Double(hex & 0xFF) / 255)
    }
    static let bg = Color(hex: 0x0C0C0E)
    static let surface = Color(hex: 0x131316)
    static let surface2 = Color(hex: 0x1C1C20)
    static let line = Color(hex: 0x2A2A2F)
    static let ink = Color(hex: 0xF1ECE1)
    static let muted = Color(hex: 0x9D978B)
    static let gold = Color(hex: 0xCDB176)
    static let goldText = Color(hex: 0xDEC68F)
    static let onGold = Color(hex: 0x17130A)
    static let danger = Color(hex: 0x8F2D2A)
    static let dangerText = Color(hex: 0xEA8F83)
}

extension Font {
    static func text(_ size: CGFloat, _ weight: Font.Weight = .regular) -> Font {
        .custom(weight == .light ? "AvenirNext-UltraLight" : weight == .regular ? "AvenirNext-Regular" : "AvenirNext-Medium",
                size: size, relativeTo: .body)
    }
    static func number(_ size: CGFloat) -> Font { .system(size: size, weight: .light, design: .monospaced) }
}

enum Show {
    static func amount(_ value: Decimal, digits: Int = 2, minimum: Int = 0) -> String {
        value.formatted(.number.precision(.fractionLength(minimum...max(minimum, digits))).locale(Locale(identifier: "en_US")))
    }
    static func price(_ value: Decimal) -> String { amount(value, digits: abs(value) < 10 ? 5 : 2) }
    static func signed(_ value: Decimal?) -> String {
        guard let value else { return "not priced" }
        return (value < 0 ? "−" : "+") + amount(abs(value), digits: 2, minimum: 2)
    }
    static func symbol(_ key: String) -> String { key.split(separator: ":").last.map(String.init) ?? key }
    static func time(_ iso: String?) -> String {
        Wire.date(iso)?.formatted(.dateTime.hour(.twoDigits(amPM: .omitted)).minute(.twoDigits)) ?? ""
    }
    static func day(_ iso: String?) -> String { Wire.date(iso)?.formatted(.dateTime.day().month().hour().minute()) ?? "" }
}

struct Rule: View {
    var body: some View { Rectangle().fill(Color.line).frame(height: 1) }
}

struct Empty: View {
    let title, text: String
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title).font(.text(18)).foregroundStyle(Color.ink)
            Text(text).font(.text(13)).foregroundStyle(Color.muted)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.vertical, 16)
    }
}

/// A full-width button with a hairline edge, at least 44 points tall.
struct Outline: ButtonStyle {
    var color: Color = .line
    var fill: Color = .clear
    var label: Color = .ink
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.text(14, .medium))
            .foregroundStyle(label)
            .padding(.horizontal, 16)
            .frame(minHeight: 44)
            .background(fill, in: RoundedRectangle(cornerRadius: 4))
            .overlay(RoundedRectangle(cornerRadius: 4).stroke(color))
            .opacity(configuration.isPressed ? 0.6 : 1)
            .contentShape(Rectangle())
    }
}

struct Field: ViewModifier {
    func body(content: Content) -> some View {
        content
            .font(.text(16))
            .foregroundStyle(Color.ink)
            .tint(.gold)
            .frame(minHeight: 44)
            .overlay(alignment: .bottom) { Rule() }
    }
}
