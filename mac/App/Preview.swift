import AVKit
import SwiftUI
import ImageIO

struct NativePlayer: NSViewRepresentable {
    let player: AVPlayer
    func makeNSView(context: Context) -> AVPlayerView {
        let view = AVPlayerView()
        view.player = player
        view.controlsStyle = .inline
        view.showsFullScreenToggleButton = true
        view.allowsPictureInPicturePlayback = false
        return view
    }
    func updateNSView(_ view: AVPlayerView, context: Context) { view.player = player }
    static func dismantleNSView(_ view: AVPlayerView, coordinator: ()) { view.player = nil }
}

func timestamp(_ value: Double) -> String {
    guard value.isFinite, (0...3_600_000).contains(value) else { return "–:––" }
    let s = Int(value)
    return s >= 3600 ? String(format: "%d:%02d:%02d", s / 3600, s / 60 % 60, s % 60)
        : String(format: "%d:%02d", s / 60, s % 60)
}

func seconds(_ text: String) -> Double? {
    let fields = text.trimmingCharacters(in: .whitespaces).split(separator: ":", omittingEmptySubsequences: false)
    guard (1...3).contains(fields.count) else { return nil }
    var total = 0.0
    for (index, field) in fields.enumerated() {
        guard let n = Double(field), n.isFinite, n >= 0, (index == 0 || n < 60),
              index == fields.count - 1 || n == n.rounded() else { return nil }
        total = total * 60 + n
    }
    return total < 3_600_000 ? total : nil
}

@MainActor
final class MovieSession: ObservableObject {
    let player = AVPlayer()
    private(set) var source: AstraVideo?
    @Published var downloaded: Int64 = 0
    @Published var duration: Double = 0
    @Published var current: Double = 0
    @Published var failure: String?
    @Published var ready = false

    func open(_ origin: SessionOrigin, _ item: RemoteFile, at commit: String) {
        close()
        failure = nil
        downloaded = 0
        duration = 0
        current = 0
        guard let size = item.size, size > 0 else {
            failure = "This video is empty."
            return
        }
        let source = AstraVideo(url: origin.file(item.path, commit: commit), token: origin.token,
                                size: size, filename: item.name)
        self.source = source
        let clip = AVPlayerItem(asset: source.asset)
        clip.preferredForwardBufferDuration = 2
        clip.canUseNetworkResourcesForLiveStreamingWhilePaused = false
        player.automaticallyWaitsToMinimizeStalling = false
        player.replaceCurrentItem(with: clip)
    }

    func update() {
        guard let source, let clip = player.currentItem else { return }
        downloaded = source.bytesReceived
        if clip.status == .failed || player.status == .failed {
            failure = "Playback stopped. Check your connection, access token and video format."
            return
        }
        if clip.duration.seconds.isFinite { duration = clip.duration.seconds }
        if player.currentTime().seconds.isFinite { current = player.currentTime().seconds }
        ready = clip.status == .readyToPlay
    }

    func seek(_ value: Double) {
        player.seek(to: CMTime(seconds: value, preferredTimescale: 60_000),
                    toleranceBefore: .zero, toleranceAfter: .zero)
    }

    func close() {
        ready = false
        player.pause()
        player.replaceCurrentItem(with: nil)
        source?.cancel()
        source = nil
    }
}

struct MoviePreview: View {
    let item: RemoteFile
    let commit: String
    let origin: SessionOrigin
    @StateObject private var movie = MovieSession()
    @State private var time = ""
    @State private var invalid = false

    private func seek() {
        guard let point = seconds(time), point < movie.duration else { invalid = true; return }
        invalid = false
        movie.seek(point)
    }

    var body: some View {
        VStack(spacing: 16) {
            ZStack {
                Color.black
                if let problem = movie.failure {
                    VStack(spacing: 14) {
                        Image(systemName: "play.slash").font(.largeTitle)
                        Text(problem).multilineTextAlignment(.center)
                        Button("Try again") { movie.open(origin, item, at: commit) }
                    }.foregroundStyle(.white).padding()
                } else {
                    NativePlayer(player: movie.player)
                    if !movie.ready { ProgressView().controlSize(.large).colorScheme(.dark) }
                }
            }
            .clipShape(RoundedRectangle(cornerRadius: 12))
            .frame(minHeight: 180)
            HStack(spacing: 8) {
                Image(systemName: "clock").foregroundStyle(.secondary)
                Text(timestamp(movie.current) + " / " + timestamp(movie.duration)).monospacedDigit()
                Spacer()
                TextField("0:00", text: $time)
                    .frame(width: 88).textFieldStyle(.roundedBorder)
                    .onSubmit(seek)
                    .onChange(of: time) { invalid = false }
                    .help("Enter seconds or a time like 1:42.5")
                    .accessibilityLabel("Jump to timestamp")
                Button("Go", action: seek).disabled(!movie.ready || time.isEmpty)
            }
            if invalid {
                Text("Enter a time within the video, in seconds or minutes and seconds.").foregroundStyle(.orange)
            }
            HStack(spacing: 10) {
                Image(systemName: "arrow.down.circle").foregroundStyle(Color.accentColor).font(.title3)
                VStack(alignment: .leading, spacing: 3) {
                    Text("\(fileBytes(movie.downloaded)) received").font(.headline).monospacedDigit()
                    Text("Video data transferred during this preview").font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                Text("\(fileBytes(item.size ?? 0)) file").foregroundStyle(.secondary)
            }
            .padding(12).background(.quaternary.opacity(0.6), in: RoundedRectangle(cornerRadius: 10))
            .help("\(movie.downloaded) video bytes, including repeated reads. Metadata and transport overhead are excluded.")
        }
        .task {
            movie.open(origin, item, at: commit)
            while !Task.isCancelled {
                movie.update()
                try? await Task.sleep(for: .milliseconds(250))
            }
        }
        .onDisappear { movie.close() }
    }
}

struct BytePreview: View {
    let item: RemoteFile
    let api: WorkspaceAPI
    let commit: String
    @State private var offset = "0"
    @State private var contents = ""
    @State private var reading = false
    @State private var problem: String?

    private func load() async {
        guard let size = item.size, let first = Int64(offset), (0..<size).contains(first) else {
            problem = "Enter a byte offset within this file."
            return
        }
        reading = true
        problem = nil
        defer { reading = false }
        do {
            let bytes = try await api.read(item, commit: commit, range: first..<(first + min(256, size - first)))
            contents = stride(from: 0, to: bytes.count, by: 16).map { start in
                let row = bytes[start..<min(bytes.count, start + 16)]
                let hex = row.map { String(format: "%02x", $0) }.joined(separator: " ")
                let ascii = row.map { (32..<127).contains($0) ? String(UnicodeScalar($0)) : "·" }.joined()
                return String(format: "%08llx  ", first + Int64(start)) + hex
                    + String(repeating: " ", count: 3 * (16 - row.count)) + "  " + ascii
            }.joined(separator: "\n")
        } catch { problem = error.localizedDescription }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            if item.kind == "link" {
                Label("This snapshot contains a symbolic link. Astra won’t follow it.", systemImage: "link")
            } else if item.size == 0 {
                Text("Empty file").foregroundStyle(.secondary)
            } else {
                Text("Inspect a byte range").font(.headline)
                HStack {
                    TextField("Offset in bytes", text: $offset).textFieldStyle(.roundedBorder).frame(maxWidth: 150)
                    Button("Read 256 bytes") { Task { await load() } }.disabled(reading)
                    if reading { ProgressView().controlSize(.small) }
                }
                if let problem { Text(problem).foregroundStyle(.orange) }
                if !contents.isEmpty {
                    ScrollView([.horizontal, .vertical]) {
                        Text(contents).font(.system(size: 11, design: .monospaced)).textSelection(.enabled).padding(12)
                    }
                    .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 9))
                } else {
                    Text("File contents stay on the server until you request a range or download a copy.")
                        .foregroundStyle(.secondary)
                }
            }
            Spacer()
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct DocumentPreview: View {
    let item: RemoteFile
    let api: WorkspaceAPI
    let commit: String
    @State private var image: CGImage?
    @State private var text: String?
    @State private var problem: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            if let image {
                Image(decorative: image, scale: 1).resizable().aspectRatio(contentMode: .fit)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if let text {
                ScrollView([.horizontal, .vertical]) {
                    Text(text).font(.system(size: 12, design: .monospaced)).lineSpacing(4)
                        .textSelection(.enabled).padding(16)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                .background(.quaternary.opacity(0.45), in: RoundedRectangle(cornerRadius: 10))
                if (item.size ?? 0) > 65536 { Text("Showing the first 64 KiB").foregroundStyle(.secondary) }
            } else if let problem {
                Label(problem, systemImage: "exclamationmark.circle").foregroundStyle(.secondary)
                Spacer()
            } else { ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity) }
        }
        .task {
            do {
                let n = min(item.size ?? 0, item.isText ? 65536 : Int64(8 << 20))
                let bytes = try await api.read(item, commit: commit, range: 0..<n)
                if item.isText {
                    text = String(decoding: bytes, as: UTF8.self)
                } else if let source = CGImageSourceCreateWithData(bytes as CFData, nil),
                          let thumbnail = CGImageSourceCreateThumbnailAtIndex(source, 0, [
                              kCGImageSourceCreateThumbnailFromImageAlways: true,
                              kCGImageSourceCreateThumbnailWithTransform: true,
                              kCGImageSourceThumbnailMaxPixelSize: 1440
                          ] as CFDictionary) {
                    image = thumbnail
                } else { problem = "This image format can’t be previewed." }
            } catch { if !Task.isCancelled { problem = "Could not read this preview. Check your connection." } }
        }
    }
}

struct Preview: View {
    @ObservedObject var model: Workspace
    let item: RemoteFile
    let commit: String
    let api: WorkspaceAPI

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack(alignment: .center, spacing: 10) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(item.name).font(.title2.weight(.semibold)).lineLimit(1).truncationMode(.middle)
                        .help(item.path).textSelection(.enabled)
                    HStack(spacing: 7) {
                        if let size = item.size { Text(fileBytes(size)) }
                        Text(item.modified, format: Date.FormatStyle().month(.abbreviated).day().year().hour().minute())
                    }
                    .font(.callout).foregroundStyle(.secondary)
                }
                Spacer()
                if item.isFile {
                    Button { model.save(item) } label: { Label("Download", systemImage: "arrow.down.to.line") }
                        .disabled(model.locked).help("Save a complete local copy")
                }
            }
            if item.isVideo {
                MoviePreview(item: item, commit: commit, origin: api.origin)
            } else if item.isText || (item.isImage && (item.size ?? 0) <= Int64(8 << 20)) {
                DocumentPreview(item: item, api: api, commit: commit)
            } else {
                BytePreview(item: item, api: api, commit: commit)
            }
        }.padding(22)
    }
}
