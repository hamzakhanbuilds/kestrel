// swift-tools-version:5.10
// Lets the networking and state code be tested on the Mac without a Simulator: `swift test`.
import PackageDescription

let package = Package(
    name: "KestrelCore",
    platforms: [.macOS(.v14), .iOS(.v17)],
    targets: [
        .target(name: "KestrelCore", path: "Core"),
        .testTarget(name: "KestrelCoreTests", dependencies: ["KestrelCore"], path: "CoreTests"),
    ]
)
