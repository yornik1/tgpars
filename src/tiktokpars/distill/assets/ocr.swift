import Foundation
import Vision
import AppKit
// Prints the text macOS sees in each image given as an argument: "== path" then lines.
for path in CommandLine.arguments.dropFirst() {
    print("== \(path)")
    guard let img = NSImage(contentsOfFile: path),
          let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else { continue }
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.usesLanguageCorrection = false
    req.recognitionLanguages = ["en-US", "ru-RU"]
    try? VNImageRequestHandler(cgImage: cg, options: [:]).perform([req])
    for obs in req.results ?? [] { if let t = obs.topCandidates(1).first { print(t.string) } }
}
