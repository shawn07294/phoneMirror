import Foundation

struct BridgeEndpoint: Decodable, Equatable {
    let cmdPort: Int
    let videoPort: Int
    let token: String
    let pid: Int
    let version: String?
}

enum BridgeError: Error, LocalizedError {
    case invalidEndpoint
    case helloFailed(String)
    case notConnected
    case requestFailed(code: String?, message: String)
    case malformedResponse
    case disconnected

    var errorDescription: String? {
        switch self {
        case .invalidEndpoint:
            return "Bridge state file is missing or malformed."
        case .helloFailed(let detail):
            return "Bridge handshake failed: \(detail)"
        case .notConnected:
            return "Bridge is not connected."
        case .requestFailed(let code, let message):
            let prefix = code.map { "\($0): " } ?? ""
            return "Bridge error \(prefix)\(message)"
        case .malformedResponse:
            return "Received a malformed bridge response."
        case .disconnected:
            return "Bridge connection closed."
        }
    }
}

struct BridgeResponse {
    let id: Int
    let ok: Bool
    let data: [String: Any]?
    let error: String?
    let code: String?
}

struct BridgeEnvelope {
    let id: Int?
    let ok: Bool?
    let data: Any?
    let error: String?
    let code: String?
    let event: String?
}

enum BridgeProtocol {
    static func decodeEndpoint(_ data: Data) throws -> BridgeEndpoint {
        guard let object = try? JSONSerialization.jsonObject(with: data),
              let dict = object as? [String: Any],
              let cmdPort = dict["cmdPort"] as? Int,
              let videoPort = dict["videoPort"] as? Int,
              let token = dict["token"] as? String,
              let pid = dict["pid"] as? Int else {
            throw BridgeError.invalidEndpoint
        }
        return BridgeEndpoint(
            cmdPort: cmdPort,
            videoPort: videoPort,
            token: token,
            pid: pid,
            version: dict["version"] as? String
        )
    }

    static func encodeCommandHello(token: String) throws -> Data {
        try jsonLine(["hello": token])
    }

    static func makeRequest(id: Int, command: String, args: [String: Any]) throws -> Data {
        var object: [String: Any] = ["id": id, "cmd": command]
        if !args.isEmpty {
            object["args"] = args
        }
        return try jsonLine(object)
    }

    static func parseEnvelope(_ data: Data) throws -> BridgeEnvelope {
        guard let object = try? JSONSerialization.jsonObject(with: data),
              let dict = object as? [String: Any] else {
            throw BridgeError.malformedResponse
        }
        return BridgeEnvelope(
            id: dict["id"] as? Int,
            ok: dict["ok"] as? Bool,
            data: dict["data"],
            error: dict["error"] as? String,
            code: dict["code"] as? String,
            event: dict["event"] as? String
        )
    }

    static func makeVideoHello(token: String) throws -> Data {
        let payload = try JSONSerialization.data(withJSONObject: ["token": token])
        return encodeFrame(type: 0xFF, payload: payload)
    }

    static func encodeFrame(type: UInt8, payload: Data) -> Data {
        var out = Data()
        out.reserveCapacity(5 + payload.count)
        let length = UInt32(payload.count)
        out.append(UInt8((length >> 24) & 0xFF))
        out.append(UInt8((length >> 16) & 0xFF))
        out.append(UInt8((length >> 8) & 0xFF))
        out.append(UInt8(length & 0xFF))
        out.append(type)
        out.append(payload)
        return out
    }

    private static func jsonLine(_ object: [String: Any]) throws -> Data {
        var data = try JSONSerialization.data(withJSONObject: object)
        data.append(0x0A)
        return data
    }
}

extension BridgeEndpoint {
    static func loadDefault() -> BridgeEndpoint? {
        var candidates: [URL] = []
        if let path = ProcessInfo.processInfo.environment["PHONEMIRROR_STATE"] {
            candidates.append(URL(fileURLWithPath: path))
        }
        candidates.append(URL(fileURLWithPath: NSHomeDirectory() + "/PhoneMirror/bridge-state.json"))
        candidates.append(URL(fileURLWithPath: "bridge-state.json"))

        for url in candidates {
            if let data = try? Data(contentsOf: url),
               let endpoint = try? BridgeProtocol.decodeEndpoint(data) {
                return endpoint
            }
        }
        return nil
    }
}