// swift-tools-version:5.9
import PackageDescription

let package = Package(
    name: "DeyeEnergy",
    platforms: [.macOS(.v14)],
    targets: [
        .executableTarget(name: "DeyeEnergy", path: "Sources/DeyeEnergy")
    ]
)
