import XCTest
@testable import PhoneMirror

final class BridgeProtocolTests: XCTestCase {
    func testDecodeEndpoint() throws {
        let json = #"{"cmdPort":1234,"videoPort":5678,"token":"secret","pid":42,"version":"0.1.0"}"#
        let endpoint = try BridgeProtocol.decodeEndpoint(Data(json.utf8))

        XCTAssertEqual(endpoint.cmdPort, 1234)
        XCTAssertEqual(endpoint.videoPort, 5678)
        XCTAssertEqual(endpoint.token, "secret")
        XCTAssertEqual(endpoint.pid, 42)
        XCTAssertEqual(endpoint.version, "0.1.0")
    }

    func testRequestLineContainsIdCommandAndArgs() throws {
        let data = try BridgeProtocol.makeRequest(
            id: 7,
            command: "tap",
            args: ["x": 0.5, "y": 0.25]
        )
        let line = try XCTUnwrap(String(data: data, encoding: .utf8))
        XCTAssertTrue(line.hasSuffix("\n"))

        let body = Data(line.trimmingCharacters(in: .newlines).utf8)
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: body) as? [String: Any])
        XCTAssertEqual(object["id"] as? Int, 7)
        XCTAssertEqual(object["cmd"] as? String, "tap")
        let args = try XCTUnwrap(object["args"] as? [String: Any])
        XCTAssertEqual(args["x"] as? Double, 0.5)
        XCTAssertEqual(args["y"] as? Double, 0.25)
    }

    func testVideoHelloHasFrameHeaderAndToken() throws {
        let data = try BridgeProtocol.makeVideoHello(token: "secret")
        XCTAssertGreaterThan(data.count, 5)

        let length = UInt32(data[data.startIndex]) << 24
            | UInt32(data[data.startIndex + 1]) << 16
            | UInt32(data[data.startIndex + 2]) << 8
            | UInt32(data[data.startIndex + 3])
        XCTAssertEqual(Int(length), data.count - 5)
        XCTAssertEqual(data[data.startIndex + 4], 0xFF)

        let payloadStart = data.startIndex + 5
        let payload = Data(data[payloadStart...])
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: payload) as? [String: Any])
        XCTAssertEqual(object["token"] as? String, "secret")
    }

    func testParseEnvelopeReadsResponseData() throws {
        let json = #"{"id":3,"ok":true,"data":{"a":1},"event":null}"#
        let envelope = try BridgeProtocol.parseEnvelope(Data(json.utf8))

        XCTAssertEqual(envelope.id, 3)
        XCTAssertEqual(envelope.ok, true)
        XCTAssertEqual((envelope.data as? [String: Any])?["a"] as? Int, 1)
    }
}