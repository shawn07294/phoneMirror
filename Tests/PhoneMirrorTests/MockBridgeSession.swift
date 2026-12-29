import XCTest
@testable import PhoneMirror

final class MockBridgeSession: BridgeSession {
    private let lock = NSLock()
    private var storedRequests: [(command: String, args: [String: Any])] = []
    private var storedFrameHandler: ((@Sendable (VideoFrame) -> Void))?
    private var storedCloseHandler: (() -> Void)?

    var connectError: Error?
    var responses: [String: BridgeResponse] = [:]

    var requests: [(command: String, args: [String: Any])] {
        lock.lock()
        defer { lock.unlock() }
        return storedRequests
    }

    func connect() async throws {
        if let connectError {
            throw connectError
        }
    }

    func request(_ command: String, args: [String: Any]) async throws -> BridgeResponse {
        lock.lock()
        storedRequests.append((command, args))
        lock.unlock()

        if let response = responses[command] {
            return response
        }
        return BridgeResponse(id: 0, ok: true, data: nil, error: nil, code: nil)
    }

    func setFrameHandler(_ handler: @escaping @Sendable (VideoFrame) -> Void) {
        lock.lock()
        storedFrameHandler = handler
        lock.unlock()
    }

    func setCloseHandler(_ handler: @escaping @Sendable () -> Void) {
        lock.lock()
        storedCloseHandler = handler
        lock.unlock()
    }

    func close() {
        lock.lock()
        let handler = storedCloseHandler
        lock.unlock()
        handler?()
    }

    func emit(_ frame: VideoFrame) {
        lock.lock()
        let handler = storedFrameHandler
        lock.unlock()
        handler?(frame)
    }
}