import XCTest
@testable import PhoneMirror

private final class FrameBox: @unchecked Sendable {
    private let lock = NSLock()
    private var stored: [VideoFrame] = []

    func append(_ frame: VideoFrame) {
        lock.lock()
        stored.append(frame)
        lock.unlock()
    }

    var frames: [VideoFrame] {
        lock.lock()
        defer { lock.unlock() }
        return stored
    }
}

final class BridgeClientIntegrationTests: XCTestCase {
    func testConnectsToFakeBridgeAndReceivesInfoFrame() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("phonemirror-bridge-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }

        let scriptURL = directory.appendingPathComponent("fake_bridge.py")
        try fakeBridgeScript.write(to: scriptURL, atomically: true, encoding: .utf8)
        let stateURL = directory.appendingPathComponent("bridge-state.json")

        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = [scriptURL.path, stateURL.path]
        try process.run()
        defer { process.terminate() }

        let endpoint = try await waitForEndpoint(at: stateURL)
        let client = BridgeClient(endpoint: endpoint)

        let frames = FrameBox()
        client.setFrameHandler { frame in
            frames.append(frame)
        }

        try await client.connect()
        let response = try await client.request("ping", args: [:])
        XCTAssertTrue(response.ok)
        XCTAssertEqual(response.data?["pong"] as? Bool, true)

        let info = try await waitForInfo(in: frames)
        XCTAssertEqual(info["streaming"] as? Bool, true)
        XCTAssertEqual(info["fps"] as? Double, 30.0)

        client.close()
    }

    private func waitForEndpoint(at url: URL) async throws -> BridgeEndpoint {
        let deadline = Date().addingTimeInterval(5)
        while Date() < deadline {
            if let data = try? Data(contentsOf: url),
               let endpoint = try? BridgeProtocol.decodeEndpoint(data) {
                return endpoint
            }
            try await Task.sleep(nanoseconds: 50_000_000)
        }
        throw BridgeError.invalidEndpoint
    }

    private func waitForInfo(in box: FrameBox) async throws -> [String: Any] {
        let deadline = Date().addingTimeInterval(5)
        while Date() < deadline {
            if let frame = box.frames.first(where: { $0.type == 0x03 }),
               let object = try? JSONSerialization.jsonObject(with: frame.payload),
               let info = object as? [String: Any] {
                return info
            }
            try await Task.sleep(nanoseconds: 50_000_000)
        }
        throw BridgeError.malformedResponse
    }
}

private let fakeBridgeScript = #"""
import asyncio, json, os, sys

state_path = sys.argv[1]
token = "test-token"

async def cmd_handler(reader, writer):
    line = await reader.readline()
    try:
        hello = json.loads(line)
    except Exception:
        writer.close()
        return
    if hello.get("hello") != token:
        writer.close()
        return

    writer.write(json.dumps({
        "ok": True,
        "data": {"hello": "phonemirror-bridge", "version": "0.1.0"}
    }).encode() + b"\n")
    await writer.drain()

    while True:
        line = await reader.readline()
        if not line:
            break
        try:
            request = json.loads(line)
        except Exception:
            continue
        response = {
            "id": request.get("id"),
            "ok": True,
            "data": {"pong": True, "cmd": request.get("cmd")},
        }
        writer.write(json.dumps(response).encode() + b"\n")
        await writer.drain()

async def video_handler(reader, writer):
    header = await reader.readexactly(5)
    length = int.from_bytes(header[:4], "big")
    if header[4] != 0xFF:
        writer.close()
        return
    payload = await reader.readexactly(length)
    hello = json.loads(payload)
    if hello.get("token") != token:
        writer.close()
        return

    info = json.dumps({
        "streaming": True,
        "fps": 30.0,
        "width": 1170,
        "height": 2532,
    }).encode()
    writer.write(len(info).to_bytes(4, "big") + bytes([0x03]) + info)
    await writer.drain()

    while True:
        await reader.read(65536)

async def main():
    cmd_server = await asyncio.start_server(cmd_handler, "127.0.0.1", 0)
    video_server = await asyncio.start_server(video_handler, "127.0.0.1", 0)
    state = {
        "cmdPort": cmd_server.sockets[0].getsockname()[1],
        "videoPort": video_server.sockets[0].getsockname()[1],
        "token": token,
        "pid": os.getpid(),
        "version": "0.1.0",
    }
    with open(state_path, "w") as f:
        json.dump(state, f)
    await asyncio.Event().wait()

asyncio.run(main())
"""#