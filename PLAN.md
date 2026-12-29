# PhoneMirror Project Plan

## Project Goal Summary
The objective of PhoneMirror is to create a macOS application that mirrors a live iOS device screen (via the Sidecar/bridge) and allows for remote interaction (touch, input). The system uses a dedicated Python sidecar bridge to handle low-level TCP/video streaming (HEVC NALU framing) and exposes high-level commands (tap, drag, type_text) to the Swift macOS front-end.

## Current Implementation Status

✅ **Core Architecture & Configuration:**
*   `project.yml`: Defines the project structure, targets, and build settings.
*   `Sidecar/bridge.py`: Provides the critical communication bridge. It handles raw HEVC/NALU framing (0x00, 0x01), configuration (0x02), and exposes input/control commands (tap, drag, type_text) over TCP.

✅ **Input/Coordinate Mapping:**
*   `PhoneMirror/Input/CoordinateMapper.swift`: Implements the necessary geometric logic to map screen coordinates from the host macOS view size to normalized device-fraction coordinates (0 to 1), correctly accounting for letterboxing/pillarboxing.

✅ **Transport Layer Parsing:**
*   `PhoneMirror/Transport/FrameParser.swift`: Implements the stateful parser necessary to reliably extract complete `VideoFrame` payloads from streaming chunks, handling the specific 5-byte header format (Length + Type).
*   `Tests/PhoneMirrorTests/FrameParserTests.swift`: Contains unit tests verifying the parser's robustness against chunk splitting and header corruption.

## Missing Components (Gaps)
The current implementation is highly infrastructural (transport, parsing, input mapping) but lacks the high-level integration and UI necessary for a functioning application.

*   **Application Entry Point & Lifecycle:** The main `PhoneMirror/App` target and overall app lifecycle management are missing.
*   **UI View/Display Logic:** The `PhoneMirror/UI` directory is empty. The main view controller or view responsible for displaying the live video feed and handling user interaction is missing.
*   **Capture/Streaming Initialization:** The `PhoneMirror/Capture` directory is empty. Logic to initialize the video stream on the bridge (e.g., calling `start_stream`) and handle the initial connection state is missing.
*   **Core State Management:** The `PhoneMirror/Core` directory is empty. A central manager (e.g., `PhoneMirrorService`) is needed to orchestrate:
    1.  Connection to `bridge.py`.
    2.  Sending initial configuration commands (e.g., `pair`, `device_info`).
    3.  Receiving and processing video frames through `FrameParser`.
    4.  Interacting with the UI layer.
*   **Input Handling:** While `CoordinateMapper` exists, the logic to translate user input events (e.g., `mouseDown` in SwiftUI/AppKit) into structured commands and send them via the bridge (`tap`, `drag`) is missing.

## Proposed Work Plan & Phases

**Phase 1: Core Integration & Connection (High Priority)**
*   Implement `PhoneMirror/Core` logic: Create a `ConnectionManager` service responsible for establishing the connection to `bridge.py`, sending initial handshakes, and managing the overall streaming state.
*   Refactor `PhoneMirror/App` target: Set up the primary macOS `App` structure and initialize the `ConnectionManager`.

**Phase 2: UI Implementation (High Priority)**
*   Develop the main view in `PhoneMirror/UI`: A view controller/view that will house the `MTKView` (or equivalent) for video display.
*   Wire up `CoordinateMapper`: Use the mapper within the view's coordinate translation layer to display correctly sized and positioned video frames.
*   Implement Basic Input Handlers: Connect mouse/touch event handlers in the view to the `ConnectionManager` to send simple commands (e.g., tap).

**Phase 3: Advanced Streaming & Interaction (Medium Priority)**
*   Implement `Capture` logic: Write the service that starts the video stream via the bridge's command channel.
*   Handle Real-time Data Flow: Integrate `FrameParser` into the `ConnectionManager`'s data pipeline, ensuring decoded frames are efficiently passed to the UI for display.
*   Full Input Set: Implement advanced input methods (e.g., `type_text` command) triggered by UI elements (like a virtual keyboard overlay).

## Completion Status
- Initial project setup and resource reading: ✅
- Coordinate mapping logic: ✅
- Video frame parsing logic: ✅
- Sidecar bridge definition: ✅
- Core bridge client and connection manager: ✅ (unit + fake-bridge integration)
- Minimal app shell (SwiftUI window, Connect/Start/Stop): ✅
- Video display, input wiring, and capture streaming: ❌ (Phases 2-3)