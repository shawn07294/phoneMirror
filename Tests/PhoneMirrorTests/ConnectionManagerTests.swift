import XCTest
@testable import PhoneMirror

@MainActor
final class ConnectionManagerTests: XCTestCase {
    func testStartConnectsAndReceivesInfo() async throws {
        let mock = MockBridgeSession()
        let manager = ConnectionManager(session: mock)

        await manager.start()
        XCTAssertEqual(manager.currentState, .running)

        let payload: [String: Any] = [
            "streaming": true,
            "fps": 30.0,
            "width": 1170,
            "height": 2532,
        ]
        let data = try JSONSerialization.data(withJSONObject: payload)
        mock.emit(VideoFrame(type: 0x03, payload: data))
        try await Task.sleep(nanoseconds: 100_000_000)

        XCTAssertEqual(manager.lastInfo?["streaming"] as? Bool, true)
        XCTAssertEqual(manager.lastInfo?["fps"] as? Double, 30.0)
        XCTAssertEqual(manager.lastInfo?["width"] as? Int, 1170)
    }

    func testStartStreamSendsCommand() async throws {
        let mock = MockBridgeSession()
        mock.responses["start_stream"] = BridgeResponse(
            id: 0,
            ok: true,
            data: ["display_id": 1],
            error: nil,
            code: nil
        )

        let manager = ConnectionManager(session: mock)
        await manager.start()
        try await manager.startStream()

        XCTAssertTrue(manager.isStreaming)
        let request = try XCTUnwrap(mock.requests.first { $0.command == "start_stream" })
        XCTAssertTrue(request.args.isEmpty)
    }

    func testFailedCommandThrows() async throws {
        let mock = MockBridgeSession()
        mock.responses["start_stream"] = BridgeResponse(
            id: 0,
            ok: false,
            data: nil,
            error: "not ready",
            code: "not_ready"
        )

        let manager = ConnectionManager(session: mock)
        await manager.start()

        do {
            try await manager.startStream()
            XCTFail("expected start_stream to fail")
        } catch let error as BridgeError {
            guard case .requestFailed(let code, let message) = error else {
                return XCTFail("wrong error type: \(error)")
            }
            XCTAssertEqual(code, "not_ready")
            XCTAssertEqual(message, "not ready")
        }
    }

    func testStopStreamClearsFlag() async throws {
        let mock = MockBridgeSession()
        mock.responses["start_stream"] = BridgeResponse(id: 0, ok: true, data: [:], error: nil, code: nil)
        mock.responses["stop_stream"] = BridgeResponse(id: 0, ok: true, data: [:], error: nil, code: nil)

        let manager = ConnectionManager(session: mock)
        await manager.start()
        try await manager.startStream()
        try await manager.stopStream()

        XCTAssertFalse(manager.isStreaming)
    }
}