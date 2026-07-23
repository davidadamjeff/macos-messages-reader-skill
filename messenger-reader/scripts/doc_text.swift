import Foundation
import PDFKit

// Usage:
//   swift doc_text.swift <path.pdf> [<path.pdf> ...]
//   swift doc_text.swift --stdin      (one path per line)
//
// Extracts readable text from PDF attachments so they are not opaque filenames in
// an export. Batched for the same reason as vision_describe.swift.

struct Response: Codable {
    let ok: Bool
    let path: String
    let pages: Int?
    let text: String?
    let truncated: Bool
    let error: String?
}

struct Batch: Codable {
    let results: [Response]
}

let maxCharacters = 20_000

func failure(_ path: String, _ message: String) -> Response {
    Response(ok: false, path: path, pages: nil, text: nil, truncated: false, error: message)
}

func emit(_ batch: Batch, exitCode: Int32 = 0) -> Never {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    if let data = try? encoder.encode(batch), let output = String(data: data, encoding: .utf8) {
        print(output)
    }
    exit(exitCode)
}

func readDocument(_ path: String) -> Response {
    guard FileManager.default.fileExists(atPath: path) else {
        return failure(path, "File not found.")
    }
    guard let document = PDFDocument(url: URL(fileURLWithPath: path)) else {
        return failure(path, "Could not open as PDF.")
    }

    var collected = ""
    for index in 0..<document.pageCount {
        guard let page = document.page(at: index), let pageText = page.string else {
            continue
        }
        collected += pageText
        collected += "\n"
        if collected.count >= maxCharacters {
            break
        }
    }

    let condensed = collected
        .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
        .trimmingCharacters(in: .whitespacesAndNewlines)
    let truncated = condensed.count > maxCharacters
    let text = truncated ? String(condensed.prefix(maxCharacters)) : condensed

    return Response(
        ok: true,
        path: path,
        pages: document.pageCount,
        text: text.isEmpty ? nil : text,
        truncated: truncated,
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
    emit(Batch(results: [failure("", "Missing document path.")]), exitCode: 2)
}

emit(Batch(results: paths.map(readDocument)))
