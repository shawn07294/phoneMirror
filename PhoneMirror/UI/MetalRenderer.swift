import MetalKit
import CoreImage
import CoreVideo
import Foundation

/// Handles the Metal rendering pipeline for video frames.
class MetalRenderer: NSObject, MTKViewDelegate {

    private var device: MTLDevice?
    private var commandQueue: MTLCommandQueue?
    private var renderPipelineState: MTLRenderPipelineState?

    // Keep track of the current frame data to render
    private var currentVideoTexture: MTLTexture?
    private var currentFrameSize: CGSize = .zero

    // Initialize with the MTKView context
    init(mtkView: MTKView) {
        self.device = mtkView.device
        super.init()
        mtkView.delegate = self

        guard let device = self.device else {
            print("MetalRenderer Error: Failed to acquire MTLDevice.")
            return
        }

        // Setup Metal resources
        self.commandQueue = device.makeCommandQueue()

        // Attempt to setup the rendering pipeline
        setupPipeline(mtkView: mtkView)
    }

    // MARK: - Setup

    private func setupPipeline(mtkView: MTKView) {
        guard let device = self.device else {
            print("MetalRenderer Setup Error: Device is nil.")
            return
        }

        // Assuming the metal library exists in the main bundle
        guard let library = try? device.makeDefaultLibrary() else {
            print("MetalRenderer Setup Error: Failed to load Metal library.")
            return
        }

        // Use required function names
        guard let vertexFunction = library.makeFunction(name: "vertexShader") else {
            print("MetalRenderer Setup Error: Missing vertex shader function 'vertexShader'")
            return
        }
        guard let fragmentFunction = library.makeFunction(name: "fragmentShader") else {
            print("MetalRenderer Setup Error: Missing fragment shader function 'fragmentShader'")
            return
        }

        let descriptor = MTLRenderPipelineDescriptor()
        descriptor.vertexFunction = vertexFunction
        descriptor.fragmentFunction = fragmentFunction
        descriptor.colorAttachments[0].pixelFormat = mtkView.colorPixelFormat

        do {
            self.renderPipelineState = try device.makeRenderPipelineState(descriptor: descriptor)
        } catch {
            print("MetalRenderer Setup Error: Failed to create render pipeline state: \(error)")
            self.renderPipelineState = nil
        }
    }

    // MARK: - MTKViewDelegate

    // Called from the view to render the next frame
    func draw(in view: MTKView) {
        guard let drawable = view.currentDrawable,
              let renderPassDescriptor = view.currentRenderPassDescriptor else {
            return
        }

        // Check if pipeline state is available
        guard let renderPipelineState = self.renderPipelineState else {
            print("MetalRenderer Draw Error: Render pipeline state is not set up.")
            return
        }

        let commandBuffer = self.commandQueue?.makeCommandBuffer()
        let renderEncoder = commandBuffer?.makeRenderCommandEncoder(descriptor: renderPassDescriptor)

        guard let renderEncoder = renderEncoder else {
            print("MetalRenderer Draw Error: Could not create render command encoder.")
            return
        }

        // 1. Set the pipeline state
        renderEncoder.setRenderPipelineState(renderPipelineState)

        // 2. Set the input texture (the decoded video frame)
        if let texture = self.currentVideoTexture {
            renderEncoder.setFragmentTexture(texture, index: 0)
            // Sampler state can often be nil if the texture is used directly via the pipeline descriptor
            // If the metal shader expects a sampler, it must be bound here.
            renderEncoder.setFragmentSamplerState(nil, index: 0)
        } else {
            // No texture to draw, just draw a fallback color
            // Assuming the shader has an input for background color
            renderEncoder.setFragmentBytes(&backgroundColor, length: MemoryLayout<CGFloat>.size, index: 0)
        }

        // 3. Draw geometry (full-screen quad)
        // Assuming we draw a full-screen quad defined by two triangles (6 vertices)
        renderEncoder.drawPrimitives(type: .triangle, vertexStart: 0, vertexCount: 6)

        // 4. End encoding and present
        renderEncoder.endEncoding()
        commandBuffer?.present(drawable)
        commandBuffer?.commit()
    }

    // Called when the drawable size changes
    func mtkView(_ view: MTKView, drawableSizeWillChange size: CGSize) {
        self.currentFrameSize = size
    }

    // MARK: - Public Frame Update

    /// Updates the renderer with a new video frame's texture.
    func updateFrame(videoFrame: VideoFrame, size: CGSize) {
        guard let texture = self.createTexture(from: videoFrame.payload, size: size) else {
            print("Renderer Error: Failed to create texture from video frame.")
            return
        }
        self.currentVideoTexture = texture
        self.currentFrameSize = size
    }

    /// Converts raw video frame payload data into a Metal texture.
    private func createTexture(from payload: Data, size: CGSize) -> MTLTexture? {
        let width = Int(size.width)
        let height = Int(size.height)

        // Create MTLTexture descriptor
        let descriptor = MTLTextureDescriptor.texture2DDescriptor(
            pixelFormat: .rgba8Unorm, // Using standard MTL format
            width: width,
            height: height,
            mipmapped: false
        )
        descriptor.usage = [.shaderRead] // Only need to read it in the shader

        guard let texture = self.device?.makeTexture(descriptor: descriptor) else {
            print("MetalRenderer Error: Failed to create MTLTexture.")
            return nil
        }

        // Copy the raw payload data into the texture's storage.
        // We assume the payload is already in the correct linear pixel format (e.g., RGBA).
        let region = MTLRegion(x: 0, y: 0, width: width, height: height, depth: 1)

        // Calculate bytes per row: width * components per pixel (4 for rgba)
        let bytesPerRow = width * 4

        texture.replace(region: region, mipmapLevel: 0, withBytes: payload.withUnsafeBytes { $0.baseAddress! }, bytesPerRow: bytesPerRow)

        return texture
    }

    // Placeholder for shader setup - assuming a simple full-screen quad draw
    private var backgroundColor: [CGFloat] = [0.0, 0.0, 0.0, 1.0]

    // Cleanup resources
    deinit {
        // All necessary resources (device, commandQueue, pipelineState)
        // are managed by ARC, but explicitly nil-ing out can help readability.
        self.renderPipelineState = nil
        self.commandQueue = nil
        self.device = nil
    }
}