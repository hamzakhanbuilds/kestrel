import SwiftUI

private struct Masthead: View {
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Image("Mark").resizable().frame(width: 40, height: 40).accessibilityHidden(true)
            Text("KESTREL").font(.text(22)).tracking(5)
        }
    }
}

struct SetUp: View {
    @Binding var server: String
    @State private var typed = ""
    @State private var wrong = false

    var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            Masthead()
            Text("Enter the private address of the Mac that runs your bot. It works only while this phone is connected to Tailscale.")
                .font(.text(14)).foregroundStyle(Color.muted)
            TextField("your-mac.tailnet.ts.net:8444", text: $typed)
                .textInputAutocapitalization(.never).autocorrectionDisabled().keyboardType(.URL)
                .modifier(Field())
            if wrong { Text("Use an https address.").font(.text(13)).foregroundStyle(Color.dangerText) }
            Button("Continue") {
                if ServerAddress.url(from: typed) == nil { wrong = true } else { server = typed }
            }
            .buttonStyle(Outline(color: .gold, fill: .gold, label: .onGold))
            Spacer()
            Text(Signing.summary).font(.text(12)).foregroundStyle(Color.muted)
        }
        .padding(24)
    }
}

struct SignIn: View {
    let store: DeskStore
    @Binding var server: String
    @State private var user = ""
    @State private var password = ""
    @State private var code = ""

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                Masthead()
                Text("Sign in with your dashboard login and a code from your authenticator app.")
                    .font(.text(14)).foregroundStyle(Color.muted)
                TextField("User", text: $user)
                    .textContentType(.username).textInputAutocapitalization(.never).autocorrectionDisabled().modifier(Field())
                SecureField("Password", text: $password).textContentType(.password).modifier(Field())
                TextField("6-digit code", text: $code).textContentType(.oneTimeCode).keyboardType(.numberPad).modifier(Field())
                if let error = store.error { Text(error).font(.text(13)).foregroundStyle(Color.dangerText) }
                Button(store.busy ? "Signing in…" : "Sign in") {
                    let (u, p, c) = (user, password, code)
                    code = ""
                    Task { await store.login(user: u, password: p, code: c) }
                }
                .buttonStyle(Outline(color: .gold, fill: .gold, label: .onGold))
                .disabled(store.busy || user.isEmpty || password.isEmpty || code.count < 6)
                Text("The Mac ends a session after 15 minutes away. To stop trading without signing in, use Kill on the Mac.")
                    .font(.text(12)).foregroundStyle(Color.muted)
                Button("Change address") { server = "" }.font(.text(13)).foregroundStyle(Color.goldText).frame(minHeight: 44)
                Text(Signing.summary).font(.text(12)).foregroundStyle(Signing.soon ? Color.dangerText : Color.muted)
            }
            .padding(24)
        }
    }
}

struct Settings: View {
    let store: DeskStore
    @Binding var server: String
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text("This phone").font(.text(20))
            VStack(alignment: .leading, spacing: 4) {
                Text("Bot address").font(.text(12)).foregroundStyle(Color.muted)
                Text(server).font(.number(14))
            }
            Text(Signing.summary).font(.text(13)).foregroundStyle(Signing.soon ? Color.dangerText : Color.ink)
            Text("Free Apple signing lasts 7 days. Reinstall from the Mac each week. If the app stops opening, the bot is not affected: ON, OFF and Kill are still on the Mac's desk screen.")
                .font(.text(12)).foregroundStyle(Color.muted)
            Button("Sign out") { Task { await store.logout(); dismiss() } }.buttonStyle(Outline())
            Button("Change address") { server = ""; dismiss() }.buttonStyle(Outline())
            Spacer()
        }
        .padding(24)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.surface)
        .foregroundStyle(Color.ink)
        .presentationDetents([.medium, .large])
    }
}
