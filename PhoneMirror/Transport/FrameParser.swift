import Foundation

/// Frame types on the sidecar bridge's video channel.
enum VideoFrameType: UInt8 {
    case keyAU = 0x00
    case deltaAU = 0x01
    case config = 0x02
    case info = 0x03
    case hello = 0xFF
}

/// One parsed video-channel frame: [4-byte BE length][1-byte type][payload].
struct VideoFrame: Equatable {
    let type: UInt8
    let payload: Data
}

/// Incremental parser for the bridge's video-channel framing.
///
/// Feed arbitrary TCP read chunks in; get complete frames out. A frame
/// longer than `maxFrameLength` means the stream desynchronized (or the
/// peer is broken) — the buffer is dropped and the caller resyncs on the
/// next config/keyframe pair.
struct FrameParser {
    static let maxFrameLength = 32 * 1024 * 1024

    private var buffer = Data()

    mutating func append(_ data: Data) -> [VideoFrame] {
        buffer.append(data)
        var frames: [VideoFrame] = []
        while buffer.count >= 5 {
            let length = Self.readLength(buffer, at: 0)
            if length < 1 {
                // Zero-length frame: skip the header and keep streaming.
                buffer.removeFirst(5)
                continue
            }
            if length > Self.maxFrameLength {
                // Desynchronized: drop the whole buffer and resync on the next
                // config/keyframe the device pushes.
                buffer.removeAll(keepingCapacity: true)
                return frames
            }
            guard buffer.count >= 5 + length else { break }
            let type = buffer[buffer.startIndex + 4]
            let payload = buffer.subdata(in: (buffer.startIndex + 5)..<(buffer.startIndex + 5 + length))
            buffer.removeFirst(5 + length)
            frames.append(VideoFrame(type: type, payload: payload))
        }
        return frames
    }

    mutating func reset() {
        buffer.removeAll(keepingCapacity: true)
    }

    private static func readLength(_ data: Data, at offset: Int) -> Int {
        let start = data.startIndex
        return (Int(data[start + offset]) << 24)
            | (Int(data[start + offset + 1]) << 16)
            | (Int(data[start + offset + 2]) << 8)
            | Int(data[start + offset + 3])
    }
}

/// Helpers for access-unit payloads (length-prefixed NALUs, lengthSizeMinusOne=3).
enum AccessUnit {
    /// Splits an access unit into its NAL units. Returns what it could parse;
    /// a truncated tail is dropped.
    static func nalUnits(in au: Data) -> [Data] {
        var result: [Data] = []
        var offset = 0
        let start = au.startIndex
        while offset + 4 <= au.count {
            let length = (Int(au[start + offset]) << 24)
                | (Int(au[start + offset + 1]) << 16)
                | (Int(au[start + offset + 2]) << 8)
                | Int(au[start + offset + 3])
            offset += 4
            guard length > 0, offset + length <= au.count else { break }
            result.append(au.subdata(in: (start + offset)..<(start + offset + length)))
            offset += length
        }
        return result
    }

    /// HEVC NAL unit type from the NAL header (2-byte header, skipping
    /// any Annex-B start code). The type lives in the low six bits of the
    /// first header byte.
    static func nalType(_ nal: Data) -> Int {
        guard nal.count >= 2 else { return -1 }
        var idx = nal.startIndex
        let end = nal.endIndex
        while idx + 3 < end,
              nal[idx] == 0, nal[idx + 1] == 0, nal[idx + 2] == 0, nal[idx + 3] == 1 {
            idx += 4
        }
        while idx + 2 < end,
              nal[idx] == 0, nal[idx + 1] == 0, nal[idx + 2] == 1 {
            idx += 3
        }
        guard end - idx >= 2 else { return -1 }
        return Int((nal[idx] >> 1) & 0x3F)
    }
}