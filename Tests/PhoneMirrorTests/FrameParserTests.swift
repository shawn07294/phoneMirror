import XCTest
@testable import PhoneMirror

final class FrameParserTests: XCTestCase {
    private func frame(_ type: UInt8, _ payload: [UInt8]) -> [UInt8] {
        var out: [UInt8] = []
        let len = payload.count
        out.append(UInt8((len >> 24) & 0xFF))
        out.append(UInt8((len >> 16) & 0xFF))
        out.append(UInt8((len >> 8) & 0xFF))
        out.append(UInt8(len & 0xFF))
        out.append(type)
        out.append(contentsOf: payload)
        return out
    }

    func testSplitAcrossChunks() {
        let bytes = frame(0x00, [1, 2, 3]) + frame(0x02, [9, 9])
        var parser = FrameParser()
        XCTAssertEqual(parser.append(Data(bytes.prefix(4))).count, 0)
        XCTAssertEqual(parser.append(Data(bytes.dropFirst(4).prefix(3))).count, 0)
        let frames = parser.append(Data(bytes.dropFirst(7)))
        XCTAssertEqual(frames.count, 2)
        XCTAssertEqual(frames[0].type, 0x00)
        XCTAssertEqual(frames[0].payload, Data([1, 2, 3]))
        XCTAssertEqual(frames[1].type, 0x02)
    }

    func testBadLengthDropsBuffer() {
        var parser = FrameParser()
        let bad: [UInt8] = [0x03, 0x00, 0x00, 0x00, 0x03] + [1, 2, 3]
        XCTAssertTrue(parser.append(Data(bad)).isEmpty)  // oversized: drops the buffer
        // After the oversized frame is dropped the parser is empty again.
        let after = parser.append(Data(frame(0x03, [7])))
        XCTAssertEqual(after.count, 1)
        XCTAssertEqual(after.first?.payload, Data([7]))
    }

    func testAccessUnitSplitting() {
        var au: [UInt8] = []
        let nal1: [UInt8] = [0x00, 0x00, 0x00, 0x01, 0x40, 0x96, 0x80]
        let nal2: [UInt8] = [0x00, 0x00, 0x00, 0x01, 0x44, 0xEE, 0x3C, 0x80]
        func be32(_ value: Int) -> [UInt8] {
            [UInt8((value >> 24) & 0xFF), UInt8((value >> 16) & 0xFF), UInt8((value >> 8) & 0xFF), UInt8(value & 0xFF)]
        }
        au.append(contentsOf: be32(nal1.count))
        au.append(contentsOf: nal1)
        au.append(contentsOf: be32(nal2.count))
        au.append(contentsOf: nal2)
        let nals = AccessUnit.nalUnits(in: Data(au))
        XCTAssertEqual(nals.count, 2)
        XCTAssertEqual(nals[0], Data(nal1))
        XCTAssertEqual(AccessUnit.nalType(nals[0]), 32)  // VPS
        XCTAssertEqual(AccessUnit.nalType(nals[1]), 34)  // PPS
    }
}