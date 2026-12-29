import Foundation
import Network

protocol BridgeSession: AnyObject {
    func connect() async throws
    func request(_ command: String, args: [String: Any]) async throws -> BridgeResponse
    func setFrameHandler(_ handler: @escaping @Sendable (VideoFrame) -> Void)
    func setCloseHandler(_ handler: @escaping @Sendable () -> Void)
    func close()
}

final class BridgeClient: BridgeSession {
    private let endpoint: BridgeEndpoint
    private let lock = NSLock()
    private var commandConnection: ConnectionIO?
    private var videoConnection: ConnectionIO?
    private var pending: [Int: CheckedContinuation<BridgeResponse, Error>] = [:]
    private var nextID = 1
    private var frameHandler: (@Sendable (VideoFrame) -> Void)?
    private var closeHandler: (() -> Void)?
    private var didConnect = false
    private var didReportClose = false

    init(endpoint: BridgeEndpoint) {
        self.endpoint = endpoint
    }

    func connect() async throws {
        guard !didConnect else { return }
        let command = try ConnectionIO(port: endpoint.cmdPort)
        let video = try ConnectionIO(port: endpoint.videoPort)

        try await command.connect()
        try await video.connect()

        try await command.write(try BridgeProtocol.encodeCommandHello(token: endpoint.token))
        guard let welcomeLine = try await command.readLine(),
              let welcome = try? BridgeProtocol.parseEnvelope(welcomeLine),
              welcome.ok == true else {
            command.close()
            video.close()
            throw BridgeError.helloFailed("bad command welcome")
        }

        try await video.write(try BridgeProtocol.makeVideoHello(token: endpoint.token))

        commandConnection = command
        videoConnection = video
        didConnect = true

        startCommandLoop(command)
        startVideoLoop(video)
    }

    func request(_ command: String, args: [String: Any]) async throws -> BridgeResponse {
        guard let connection = commandConnection else { throw BridgeError.notConnected }

        let id: Int
        lock.lock()
        id = nextID
        nextID += 1
        lock.unlock()

        let payload = try BridgeProtocol.makeRequest(id: id, command: command, args: args)
        return try await withCheckedThrowingContinuation { continuation in
            lock.lock()
            pending[id] = continuation
            lock.unlock()

            Task { [weak self] in
                do {
                    try await connection.write(payload)
                } catch {
                    self?.failRequest(id: id, error: error)
                }
            }
        }
    }

    func setFrameHandler(_ handler: @escaping @Sendable (VideoFrame) -> Void) {
        lock.lock()
        frameHandler = handler
        lock.unlock()
    }

    func setCloseHandler(_ handler: @escaping @Sendable () -> Void) {
        lock.lock()
        closeHandler = handler
        lock.unlock()
    }

    func close() {
        lock.lock()
        let command = commandConnection
        let video = videoConnection
        commandConnection = nil
        videoConnection = nil
        lock.unlock()

        command?.close()
        video?.close()
        handleClosed()
    }

    private func startCommandLoop(_ io: ConnectionIO) {
        Task { [weak self] in
            do {
                while let line = try await io.readLine() {
                    self?.handleCommandLine(line)
                }
                self?.handleClosed()
            } catch {
                self?.handleClosed()
            }
        }
    }

    private func startVideoLoop(_ io: ConnectionIO) {
        Task { [weak self] in
            var parser = FrameParser()
            do {
                while true {
                    let chunk = try await io.readChunk()
                    if chunk.isEmpty {
                        throw BridgeError.disconnected
                    }
                    for frame in parser.append(chunk) {
                        self?.handleFrame(frame)
                    }
                }
            } catch {
                self?.handleClosed()
            }
        }
    }

    private func handleCommandLine(_ line: Data) {
        guard let envelope = try? BridgeProtocol.parseEnvelope(line) else { return }
        guard let id = envelope.id else { return }

        lock.lock()
        let continuation = pending.removeValue(forKey: id)
        lock.unlock()
        guard let continuation else { return }

        if envelope.ok == true {
            let data = envelope.data as? [String: Any]
            continuation.resume(returning: BridgeResponse(
                id: id,
                ok: true,
                data: data,
                error: nil,
                code: nil
            ))
        } else {
            continuation.resume(throwing: BridgeError.requestFailed(
                code: envelope.code,
                message: envelope.error ?? "unknown error"
            ))
        }
    }

    private func handleFrame(_ frame: VideoFrame) {
        lock.lock()
        let handler = frameHandler
        lock.unlock()
        handler?(frame)
    }

    private func failRequest(id: Int, error: Error) {
        lock.lock()
        let continuation = pending.removeValue(forKey: id)
        lock.unlock()
        continuation?.resume(throwing: error)
    }

    private func handleClosed() {
        lock.lock()
        guard !didReportClose else {
            lock.unlock()
            return
        }
        didReportClose = true
        let continuations = pending
        pending.removeAll()
        let handler = closeHandler
        lock.unlock()

        for (_, continuation) in continuations {
            continuation.resume(throwing: BridgeError.disconnected)
        }
        handler?()
    }

    private final class ConnectionIO {
        private let connection: NWConnection
        private let queue: DispatchQueue
        private var buffer = Data()
        private var readContinuation: CheckedContinuation<Data, Error>?
        private var writeContinuation: CheckedContinuation<Void, Error>?
        private var connectedContinuation: CheckedContinuation<Void, Error>?
        private var finished = false

        init(port: Int) throws {
            guard let nwPort = NWEndpoint.Port(rawValue: UInt16(port)) else {
                throw BridgeError.invalidEndpoint
            }
            connection = NWConnection(host: NWEndpoint.Host("127.0.0.1"), port: nwPort, using: .tcp)
            queue = DispatchQueue(label: "phonemirror.connection.\(UUID().uuidString)")
            connection.stateUpdateHandler = { [weak self] state in
                guard let self else { return }
                self.queue.async {
                    switch state {
                    case .ready:
                        guard !self.finished else { return }
                        self.finished = true
                        self.connectedContinuation?.resume()
                        self.connectedContinuation = nil
                    case .failed(let error):
                        self.finish(with: error)
                    case .cancelled:
                        self.finish(with: BridgeError.disconnected)
                    default:
                        break
                    }
                }
            }
        }

        private func finish(with error: Error) {
            guard !finished else { return }
            finished = true
            connectedContinuation?.resume(throwing: error)
            connectedContinuation = nil
            readContinuation?.resume(throwing: error)
            readContinuation = nil
            writeContinuation?.resume(throwing: error)
            writeContinuation = nil
        }

        func connect() async throws {
            try await withCheckedThrowingContinuation { continuation in
                connectedContinuation = continuation
                connection.start(queue: queue)
            }
        }

        func write(_ data: Data) async throws {
            try await withCheckedThrowingContinuation { continuation in
                writeContinuation = continuation
                connection.send(content: data, completion: .contentProcessed { [weak self] error in
                    guard let self else { return }
                    self.queue.async {
                        if let error {
                            self.writeContinuation?.resume(throwing: error)
                        } else {
                            self.writeContinuation?.resume()
                        }
                        self.writeContinuation = nil
                    }
                })
            }
        }

        func readChunk() async throws -> Data {
            try await withCheckedThrowingContinuation { continuation in
                readContinuation = continuation
                connection.receive(minimumIncompleteLength: 1, maximumLength: 65536) { [weak self] content, _, isComplete, error in
                    guard let self else { return }
                    self.queue.async {
                        if let error {
                            self.readContinuation?.resume(throwing: error)
                        } else if isComplete {
                            self.readContinuation?.resume(returning: Data())
                        } else {
                            self.readContinuation?.resume(returning: content ?? Data())
                        }
                        self.readContinuation = nil
                    }
                }
            }
        }

        func readLine() async throws -> Data? {
            while !buffer.contains(0x0A) {
                let chunk = try await readChunk()
                if chunk.isEmpty {
                    return nil
                }
                buffer.append(chunk)
            }
            guard let newline = buffer.firstIndex(of: 0x0A) else { return nil }
            let line = Data(buffer[buffer.startIndex..<newline])
            buffer.removeSubrange(buffer.startIndex...newline)
            return line
        }

        func readExact(_ count: Int) async throws -> Data {
            while buffer.count < count {
                let chunk = try await readChunk()
                if chunk.isEmpty {
                    throw BridgeError.disconnected
                }
                buffer.append(chunk)
            }
            let result = Data(buffer[buffer.startIndex..<(buffer.startIndex + count)])
            buffer.removeFirst(count)
            return result
        }

        func close() {
            connection.cancel()
        }
    }
}