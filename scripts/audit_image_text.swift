import Foundation
import ImageIO
import Vision

struct ImageAudit: Codable {
    let path: String
    let status: String
    let text: [String]
    let confidence: [Float]
    let error: String?
}

struct AuditResult: Codable {
    let schema: Int
    let engine: String
    let recognition_languages: [String]
    let images: [ImageAudit]
}

func audit(_ path: String, languages: [String]) -> ImageAudit {
    let url = URL(fileURLWithPath: path)
    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
          let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
        return ImageAudit(path: path, status: "failed", text: [], confidence: [], error: "image_decode_failed")
    }

    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = false
    request.recognitionLanguages = languages

    do {
        try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
        let observations = request.results ?? []
        let rows = observations.compactMap { observation -> (String, Float)? in
            guard let candidate = observation.topCandidates(1).first else { return nil }
            return (candidate.string.trimmingCharacters(in: .whitespacesAndNewlines), candidate.confidence)
        }.filter { !$0.0.isEmpty }
        return ImageAudit(
            path: path,
            status: "complete",
            text: rows.map { $0.0 },
            confidence: rows.map { $0.1 },
            error: nil
        )
    } catch {
        return ImageAudit(path: path, status: "failed", text: [], confidence: [], error: String(describing: error))
    }
}

guard CommandLine.arguments.count == 2 else {
    fputs("usage: swift audit_image_text.swift <images.json>\n", stderr)
    exit(2)
}

do {
    let inputURL = URL(fileURLWithPath: CommandLine.arguments[1])
    let data = try Data(contentsOf: inputURL)
    let payload = try JSONSerialization.jsonObject(with: data)
    let paths: [String]
    if let list = payload as? [String] {
        paths = list
    } else if let object = payload as? [String: Any], let list = object["images"] as? [String] {
        paths = list
    } else {
        throw NSError(domain: "audit_image_text", code: 1, userInfo: [NSLocalizedDescriptionKey: "images_json_must_be_string_list"])
    }

    let languageProbe = VNRecognizeTextRequest()
    languageProbe.recognitionLevel = .accurate
    let supportedLanguages = try languageProbe.supportedRecognitionLanguages()
    let preferredLanguages = ["zh-Hans", "zh-Hant", "en-US"]
    let selectedLanguages = preferredLanguages.filter { supportedLanguages.contains($0) }
    guard selectedLanguages.contains("zh-Hans") || selectedLanguages.contains("zh-Hant") else {
        throw NSError(
            domain: "audit_image_text",
            code: 2,
            userInfo: [NSLocalizedDescriptionKey: "ocr_chinese_language_unavailable"]
        )
    }

    let result = AuditResult(
        schema: 1,
        engine: "Apple Vision VNRecognizeTextRequest",
        recognition_languages: selectedLanguages,
        images: paths.map { audit($0, languages: selectedLanguages) }
    )
    let output = try JSONEncoder().encode(result)
    FileHandle.standardOutput.write(output)
    FileHandle.standardOutput.write(Data([0x0A]))
    if result.images.contains(where: { $0.status != "complete" }) {
        exit(1)
    }
} catch {
    fputs("image_audit_failed: \(error)\n", stderr)
    exit(2)
}
