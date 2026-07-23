import Foundation
import ImageIO
import Vision

// Usage:
//   swift vision_describe.swift <path> [<path> ...]
//   swift vision_describe.swift --stdin      (one path per line)
//
// Always emits {"results": [...]} so a caller can describe hundreds of images in
// one process. Interpreting this script costs seconds of startup, so batching is
// the difference between a fast export and a multi-minute one.

struct Label: Codable {
    let label: String
    let confidence: Float
}

struct TextHit: Codable {
    let text: String
    let confidence: Float
}

struct Response: Codable {
    let ok: Bool
    let path: String
    let width: Int?
    let height: Int?
    let labels: [Label]
    let texts: [TextHit]
    let face_count: Int
    let error: String?
}

struct Batch: Codable {
    let results: [Response]
}

func failure(_ path: String, _ message: String) -> Response {
    Response(
        ok: false,
        path: path,
        width: nil,
        height: nil,
        labels: [],
        texts: [],
        face_count: 0,
        error: message
    )
}

func emit(_ batch: Batch, exitCode: Int32 = 0) -> Never {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    if let data = try? encoder.encode(batch), let text = String(data: data, encoding: .utf8) {
        print(text)
    }
    exit(exitCode)
}

func describe(_ imagePath: String) -> Response {
    let url = URL(fileURLWithPath: imagePath)
    guard FileManager.default.fileExists(atPath: imagePath) else {
        return failure(imagePath, "Image file not found.")
    }

    var width: Int?
    var height: Int?
    if let source = CGImageSourceCreateWithURL(url as CFURL, nil),
       let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any] {
        width = properties[kCGImagePropertyPixelWidth] as? Int
        height = properties[kCGImagePropertyPixelHeight] as? Int
    }

    func perform<T: VNRequest>(_ request: T) throws {
        let handler = VNImageRequestHandler(url: url, options: [:])
        try handler.perform([request])
    }

    var labels: [Label] = []
    let classifyRequest = VNClassifyImageRequest()
    do {
        try perform(classifyRequest)
        labels = (classifyRequest.results ?? [])
            .filter { $0.confidence >= 0.1 }
            .prefix(8)
            .map { Label(label: $0.identifier, confidence: $0.confidence) }
    } catch {
        labels = []
    }

    var texts: [TextHit] = []
    let textRequest = VNRecognizeTextRequest()
    textRequest.recognitionLevel = .accurate
    if #available(macOS 11.0, *) {
        textRequest.recognitionLanguages = ["sv-SE", "en-US"]
    }
    do {
        try perform(textRequest)
        texts = (textRequest.results ?? [])
            .compactMap { observation -> TextHit? in
                guard let candidate = observation.topCandidates(1).first else {
                    return nil
                }
                return TextHit(text: candidate.string, confidence: candidate.confidence)
            }
            .prefix(10)
            .map { $0 }
    } catch {
        texts = []
    }

    var faceCount = 0
    let faceRequest = VNDetectFaceRectanglesRequest()
    do {
        try perform(faceRequest)
        faceCount = faceRequest.results?.count ?? 0
    } catch {
        faceCount = 0
    }

    return Response(
        ok: true,
        path: imagePath,
        width: width,
        height: height,
        labels: labels,
        texts: texts,
        face_count: faceCount,
        error: nil
    )
}

var paths: [String] = []
let arguments = Array(CommandLine.arguments.dropFirst())

if arguments.contains("--stdin") {
    while let line = readLine(strippingNewline: true) {
        let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            paths.append(trimmed)
        }
    }
} else {
    paths = arguments.filter { !$0.hasPrefix("--") }
}

guard !paths.isEmpty else {
    emit(Batch(results: [failure("", "Missing image path.")]), exitCode: 2)
}

emit(Batch(results: paths.map(describe)))
