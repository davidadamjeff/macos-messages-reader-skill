import Foundation
import ImageIO
import Vision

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

func emit(_ response: Response, exitCode: Int32 = 0) -> Never {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    if let data = try? encoder.encode(response), let text = String(data: data, encoding: .utf8) {
        print(text)
    }
    exit(exitCode)
}

guard CommandLine.arguments.count >= 2 else {
    emit(
        Response(ok: false, path: "", width: nil, height: nil, labels: [], texts: [], face_count: 0, error: "Missing image path."),
        exitCode: 2
    )
}

let imagePath = CommandLine.arguments[1]
let url = URL(fileURLWithPath: imagePath)
guard FileManager.default.fileExists(atPath: imagePath) else {
    emit(
        Response(ok: false, path: imagePath, width: nil, height: nil, labels: [], texts: [], face_count: 0, error: "Image file not found."),
        exitCode: 2
    )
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

emit(
    Response(
        ok: true,
        path: imagePath,
        width: width,
        height: height,
        labels: labels,
        texts: texts,
        face_count: faceCount,
        error: nil
    )
)
