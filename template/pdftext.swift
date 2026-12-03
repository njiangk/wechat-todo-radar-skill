// 用法：pdftext <文件.pdf> [最多字数]
// 先用 PDFKit 取文字层；没有文字层（扫描件）时，对前 3 页用 Vision 做中英文 OCR。只读，不改文件。
import Foundation
import PDFKit
import Vision
import AppKit

let args = CommandLine.arguments
guard args.count >= 2, let doc = PDFDocument(url: URL(fileURLWithPath: args[1])) else {
    FileHandle.standardError.write("cannot open pdf\n".data(using: .utf8)!)
    exit(2)
}
let limit = args.count >= 3 ? (Int(args[2]) ?? 4000) : 4000

var text = ""
for i in 0..<doc.pageCount {
    if let s = doc.page(at: i)?.string { text += s + "\n" }
    if text.count >= limit { break }
}

// 扫描件常常只有水印文字层（如「扫描全能王 创建」）：去掉每页都重复的行后，平均每页不足 40 字就当扫描件做 OCR
var counts: [String: Int] = [:]
for line in text.split(separator: "\n") { counts[line.trimmingCharacters(in: .whitespaces), default: 0] += 1 }
let pagesRead = max(1, min(doc.pageCount, text.components(separatedBy: "\n").count))
let meaningful = counts.filter { $0.value < max(2, pagesRead / 2) || doc.pageCount == 1 }.keys
    .filter { !$0.contains("扫描全能王") && !$0.contains("CamScanner") }
    .reduce(0) { $0 + $1.count }
if meaningful < 40 * max(1, min(doc.pageCount, 3)) {
    text = ""
    for i in 0..<min(doc.pageCount, 3) {
        guard let page = doc.page(at: i) else { continue }
        let box = page.bounds(for: .mediaBox)
        let scale = min(2.0, 2000.0 / max(box.width, box.height))
        let img = page.thumbnail(of: NSSize(width: box.width * scale, height: box.height * scale), for: .mediaBox)
        guard let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else { continue }
        let req = VNRecognizeTextRequest()
        req.recognitionLevel = .accurate
        req.recognitionLanguages = ["zh-Hans", "en-US"]
        req.usesLanguageCorrection = true
        try? VNImageRequestHandler(cgImage: cg, options: [:]).perform([req])
        for obs in req.results ?? [] {
            if let c = obs.topCandidates(1).first { text += c.string + "\n" }
        }
        if text.count >= limit { break }
    }
    if !text.isEmpty { text = "[OCR]\n" + text }
}
print(String(text.prefix(limit)))
