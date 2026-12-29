import Foundation

@MainActor
final class ConnectionManager {
    enum State: Equatable {
        case disconnected
        case connecting
        case running
        case failed(String)
    }

    private let session: BridgeSession
    private var current: State = .disconnected
    private var info: [String: Any]?
    private var streamingActive = false
    private var frameHandler: ((VideoFrame) -> Void)?

    init(session: BridgeSession) {
        self.session = session
    }

    var currentState: State { current }
    var lastInfo: [String: Any]? { info }
    var isStreaming: Bool { streamingActive }

    func setFrameHandler(_ handler: @escaping @MainActor (VideoFrame) -> Void) {
        frameHandler = handler
    }

    func start() async {
        if case .failed = current {
            current = .disconnected
        }
        guard case .disconnected = current else { return }
        current = .connecting

        session.setFrameHandler { [weak self] frame in
            Task { @MainActor in self?.receive(frame) }
        }
        session.setCloseHandler { [weak self] in
            Task { @MainActor in self?.current = .failed("Bridge connection closed") }
        }

        do {
            try await session.connect()
            current = .running
        } catch {
            current = .failed(error.localizedDescription)
        }
    }

    func stop() {
        session.close()
        current = .disconnected
        streamingActive = false
        info = nil
    }

    func startStream(displayID: Int? = nil) async throws {
        var args: [String: Any] = [:]
        if let displayID {
            args["display_id"] = displayID
        }
        let response = try await session.request("start_stream", args: args)
        guard response.ok else {
            throw BridgeError.requestFailed(code: response.code, message: response.error ?? "start_stream failed")
        }
        streamingActive = true
    }

    func stopStream() async throws {
        let response = try await session.request("stop_stream", args: [:])
        guard response.ok else {
            throw BridgeError.requestFailed(code: response.code, message: response.error ?? "stop_stream failed")
        }
        streamingActive = false
    }

    func refreshStatus() async throws {
        let response = try await session.request("status", args: [:])
        guard response.ok else {
            throw BridgeError.requestFailed(code: response.code, message: response.error ?? "status failed")
        }
        info = response.data
        infoHandler?(response.data ?? [:])
    }

    func tap(x: Double, y: Double) async throws {
        try await sendInput("tap", ["x": x, "y": y])
    }

    func drag(x1: Double, y1: Double, x2: Double, y2: Double) async throws {
        try await sendInput("drag", ["x1": x1, "y1": y1, "x2": x2, "y2": y2])
    }

    func typeText(_ text: String) async throws {
        try await sendInput("type_text", ["text": text])
    }

    private func sendInput(_ command: String, _ args: [String: Any]) async throws {
        let response = try await session.request(command, args: args)
        guard response.ok else {
            throw BridgeError.requestFailed(code: response.code, message: response.error ?? "\(command) failed")
        }
    }

    func receive(_ frame: VideoFrame) {
        switch frame.type {
        case 0x02, 0x03:
            if let object = try? JSONSerialization.jsonObject(with: frame.payload),
               let dict = object as? [String: Any] {
                info = dict
                infoHandler?(dict)
            }
        default:
            frameHandler?(frame)
        }
    }
}