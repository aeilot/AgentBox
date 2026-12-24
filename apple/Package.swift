// swift-tools-version: 6.2
import PackageDescription

let package = Package(
    name: "AgentBoxApple",
    platforms: [.macOS(.v26)],
    dependencies: [
        .package(url: "https://github.com/apple/containerization.git", exact: "0.61.0"),
        .package(url: "https://github.com/apple/swift-nio.git", exact: "2.106.1"),
    ],
    targets: [
        .executableTarget(name: "AgentBoxApple", dependencies: [
            .product(name: "ContainerizationExtras", package: "containerization"),
            .product(name: "Containerization", package: "containerization"),
            .product(name: "NIOPosix", package: "swift-nio"),
        ])
    ]
)
