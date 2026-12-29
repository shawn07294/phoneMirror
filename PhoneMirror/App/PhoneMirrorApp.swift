import SwiftUI

@main
struct PhoneMirrorApp: App {
    @StateObject private var model = AppModel()

    var body: some Scene {
        WindowGroup {
            ContentView(model: model)
        }
    }
}

@MainActor
final class AppModel: ObservableObject {
    @Published private(set) var stateText = "Disconnected"
    @Published private(set) var detail = "Waiting for a bridge state file."
    @Published private(set) var info: [String: Any]?

    private let manager: ConnectionManager?

    init() {
        guard let endpoint = BridgeEndpoint.loadDefault() else {
            self.manager = nil
            return
        }

        let client = BridgeClient(endpoint: endpoint)
        let manager = ConnectionManager(session: client)
        self.manager = manager

        manager.setInfoHandler { [weak self] info in
            self?.info = info
        }
        client.setCloseHandler { [weak self] in
            Task { @MainActor in
                self?.stateText = "Disconnected"
                self?.detail = "Bridge connection closed."
            }
        }
    }

    func connect() async {
        guard let manager else {
            stateText = "Disconnected"
            detail = "No bridge state file found. Set PHONEMIRROR_STATE or place bridge-state.json in ~/PhoneMirror."
            return
        }

        stateText = "Connecting"
        detail = "Connecting to bridge..."
        await manager.start()

        switch manager.currentState {
        case .running:
            stateText = "Running"
            detail = "Connected to bridge."
        case .failed(let message):
            stateText = "Failed"
            detail = message
        case .connecting:
            stateText = "Connecting"
            detail = "Still connecting."
        case .disconnected:
            stateText = "Disconnected"
            detail = "Disconnected."
        }
    }

    func startStream() async {
        guard let manager else { return }
        do {
            try await manager.startStream()
            stateText = "Streaming"
            detail = "Video stream started."
        } catch {
            stateText = "Failed"
            detail = error.localizedDescription
        }
    }

    func stopStream() async {
        guard let manager else { return }
        do {
            try await manager.stopStream()
            stateText = "Running"
            detail = "Video stream stopped."
        } catch {
            stateText = "Failed"
            detail = error.localizedDescription
        }
    }
}

struct ContentView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("PhoneMirror")
                .font(.largeTitle.bold())

            Text(model.stateText)
                .font(.title3)

            Text(model.detail)
                .foregroundStyle(.secondary)

            if let info = model.info {
                Text("UDID: \(info["udid"] as? String ?? "-")")
                Text("Streaming: \((info["streaming"] as? Bool) ?? false ? "yes" : "no")")
                Text("Resolution: \(info["width"] as? Int ?? 0) x \(info["height"] as? Int ?? 0)")
            }

            HStack {
                Button("Connect") {
                    Task { await model.connect() }
                }
                Button("Start Stream") {
                    Task { await model.startStream() }
                }
                Button("Stop Stream") {
                    Task { await model.stopStream() }
                }
            }
        }
        .padding(24)
        .frame(minWidth: 440, minHeight: 280)
    }
}