import CoreGraphics

/// Maps points in the mirror view's coordinate space to normalized device
/// fractions (0...1 in both axes, origin top-left — the same space the
/// bridge's `tap`/`drag`/`touch` commands expect).
///
/// The view letterboxes the phone frame: `frameRect(in:)` computes the
/// largest aspect-correct rect centered in the view, and points are mapped
/// through it, then clamped.
struct CoordinateMapper: Equatable {
    var viewSize: CGSize
    /// Width / height of the displayed phone frame.
    var frameAspect: CGFloat

    func fraction(for point: CGPoint) -> CGPoint {
        let rect = frameRect(in: viewSize)
        guard rect.width > 0, rect.height > 0 else {
            return CGPoint(x: 0.5, y: 0.5)
        }
        let x = (point.x - rect.minX) / rect.width
        let y = (point.y - rect.minY) / rect.height
        return CGPoint(x: min(max(x, 0), 1), y: min(max(y, 0), 1))
    }

    func frameRect(in size: CGSize) -> CGRect {
        guard size.width > 0, size.height > 0, frameAspect > 0 else { return .zero }
        let viewAspect = size.width / size.height
        if viewAspect > frameAspect {
            // View wider than the frame: pillarbox left/right.
            let width = size.height * frameAspect
            return CGRect(x: (size.width - width) / 2, y: 0, width: width, height: size.height)
        } else {
            // View taller than the frame: letterbox top/bottom.
            let height = size.width / frameAspect
            return CGRect(x: 0, y: (size.height - height) / 2, width: size.width, height: height)
        }
    }
}