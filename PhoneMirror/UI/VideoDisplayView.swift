import SwiftUI
import Combine
import AppKit

// MARK: - ConnectionManagerWrapper (ObservableObject)

final class ConnectionManagerWrapper: ObservableObject {
    @Published var currentState: ConnectionManager.State = .disconnected
    @Published var lastInfo: [String: Any]? = nil
    @Published var videoFrame: VideoFrame? = nil

    private let manager: ConnectionManager

    init(manager: ConnectionManager) {
        self.manager = manager

        // Set up info handler
        manager.setInfoHandler { [weak self] info in
            Task { @MainActor in
                self?.lastInfo = info
            }
        }

        // Set up frame handler for video streaming
        manager.setFrameHandler { [weak self] frame in
            Task { @MainActor in
                self?.videoFrame = frame
            }
        }
    }

    func start() async { await manager.start() }
    func stop() async { manager.stop() }
    func startStream() async throws { try await manager.startStream() }
    func stopStream() async throws { try await manager.stopStream() }
    func refreshStatus() async throws { try await manager.refreshStatus() }
    func tap(x: Double, y: Double) async throws { try await manager.tap(x: x, y: y) }
    func drag(x1: Double, y1: Double, x2: Double, y2: Double) async throws {
        try await manager.drag(x1: x1, y1: y1, x2: x2, y2: y2)
    }
    func typeText(_ text: String) async throws { try await manager.typeText(text) }
}

// MARK: - MetalVideoView (NSViewRepresentable)

struct MetalVideoView: NSViewRepresentable {
    @Binding var videoFrame: VideoFrame?

    func makeNSView(context: Context) -> MTKView {
        let mtkView = MTKView()
        let renderer = MetalRenderer(mtkView: mtkView)
        context.coordinator.renderer = renderer
        mtkView.delegate = renderer
        return mtkView
    }

    func updateNSView(_ nsView: MTKView, context: Context) {
        guard let videoFrame = videoFrame else { return }
        context.coordinator.renderer?.updateFrame(videoFrame: videoFrame, size: nsView.drawableSize)
    }

    func makeCoordinator() -> Coordinator {
        Coordinator()
    }

    class Coordinator: NSObject {
        var renderer: MetalRenderer?
    }
}

// MARK: - VideoDisplayView (View)

struct VideoDisplayView: View {
    @ObservedObject var connectionManager: ConnectionManagerWrapper
    let coordinateMapper: CoordinateMapper

    var body: some View {
        VStack(spacing: 0) {
            MetalVideoView(videoFrame: $connectionManager.videoFrame)
                .frame(minWidth: 0, minHeight: 0)
                .background(Color.black)

            // Input handling area
            Color.clear
                .frame(height: 50)
                .contentShape(Rectangle())
                .onTapGesture { location in
                    handleTap(at: location)
                }
        }
        .onAppear {
            Task {
                await connectionManager.start()
                if case .running = connectionManager.currentState {
                    try? await connectionManager.startStream()
                }
            }
        }
    }

    private func handleTap(at location: CGPoint) {
        guard connectionManager.currentState == .running else { return }

        let viewSize = CGSize(width: 300, height: 400) // Approximate device size
        let mappedPoint = coordinateMapper.fraction(for: location)

        Task {
            do {
                try await connectionManager.tap(x: mappedPoint.x, y: mappedPoint.y)
            } catch {
                print("Error sending tap: \(error)")
            }
        }
    }
}