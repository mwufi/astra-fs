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
    func updateNSView(_ view: AVPlayerView, context: Context) {
        if view.player !== player { view.player = player }
    }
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
    private(set) var player = AVPlayer()
    private(set) var source: AstraVideo?
    private(set) var measuredFile: RemoteFile?
    private var history = VideoHistory()
    private var activeURL: URL?
    private var resumeAt: Double?
    private var rateObservation: NSKeyValueObservation?
    private var resumePlaying = false
    @Published private(set) var usage = VideoReadout()
    var downloaded: Int64 { usage.received }
    @Published var duration: Double = 0
    @Published var current: Double = 0
    @Published var failure: String?
    @Published var ready = false

    func open(_ origin: SessionOrigin, _ item: RemoteFile, at commit: String, continuing: Bool = false) {
        let position = resumeAt ?? player.currentTime().seconds
        let play = resumePlaying || player.rate > 0
        close()
        if player.status == .failed { player = AVPlayer() }
        if !continuing { history = VideoHistory() }
        if continuing && position.isFinite && position >= 0 {
            resumeAt = position
            resumePlaying = play
        }
        failure = nil
        let url = origin.file(item.path, commit: commit)
        measuredFile = item
        usage = history.reading(url, VideoTraffic())
        duration = 0
        current = resumeAt ?? 0
        guard let size = item.size, size > 0 else {
            failure = "This video is empty."
            return
        }
        let source = AstraVideo(url: url, token: origin.token, size: size, filename: item.name)
        activeURL = url
        self.source = source
        let clip = AVPlayerItem(asset: source.asset)
        clip.preferredForwardBufferDuration = 2
        clip.canUseNetworkResourcesForLiveStreamingWhilePaused = false
        player.automaticallyWaitsToMinimizeStalling = false
        player.replaceCurrentItem(with: clip)
        rateObservation = player.observe(\.rate, options: [.initial, .new]) { [weak self] _, _ in
            Task { @MainActor in self?.observeProgress() }
        }
    }

    private func observeProgress() {
        guard let source, let clip = player.currentItem else { return }
        source.observe(duration: clip.duration.seconds, position: player.currentTime().seconds,
                       playing: player.rate != 0 || player.timeControlStatus == .waitingToPlayAtSpecifiedRate)
    }

    func update() {
        guard let source, let activeURL, let clip = player.currentItem else { return }
        let latest = history.reading(activeURL, source.traffic)
        if latest != usage { usage = latest }
        if clip.status == .failed || player.status == .failed {
            if failure == nil { failure = "Playback stopped. Check your connection, access token and video format." }
            return
        }
        let length = clip.duration.seconds
        if length.isFinite && duration != length { duration = length }
        observeProgress()
        let canPlay = clip.status == .readyToPlay
        if ready != canPlay { ready = canPlay }
        if let point = resumeAt {
            if ready && duration > 0 {
                resumeAt = nil
                seek(min(point, max(0, duration - 0.001)))
                if resumePlaying { player.play() }
                resumePlaying = false
            }
        } else {
            let position = player.currentTime().seconds
            if position.isFinite && position != current { current = position }
        }
    }

    func seek(_ value: Double) {
        source?.beginSeek()
        player.seek(to: CMTime(seconds: value, preferredTimescale: 60_000),
                    toleranceBefore: .zero, toleranceAfter: .zero)
    }

    func close() {
        rateObservation = nil
        ready = false
        resumeAt = nil
        resumePlaying = false
        player.pause()
        player.replaceCurrentItem(with: nil)
        if let activeURL, let source {
            source.cancel()
            let final = source.traffic
            usage = history.reading(activeURL, final)
            history.finish(activeURL, final)
        }
        activeURL = nil
        source = nil
    }
}

struct MoviePreview: View {
    let item: RemoteFile
    let preview: RemoteFile?
    let commit: String
    let origin: SessionOrigin
    let local: Bool
    let r2: Bool
    let jump: Double?
    let copied: () -> Void
    @StateObject private var movie = MovieSession()
    @State private var time = ""
    @State private var invalid = false
    @State private var useOriginal = false
    private var playing: RemoteFile { useOriginal ? item : preview ?? item }

    private func seek() {
        guard let point = seconds(time), point < movie.duration else { invalid = true; return }
        invalid = false
        movie.seek(point)
    }

    var body: some View {
        VStack(spacing: 16) {
            if let preview {
                Picker("Video quality", selection: $useOriginal) {
                    Text("Preview · \(fileBytes(preview.size ?? 0))").tag(false)
                    Text("Original · \(fileBytes(item.size ?? 0))").tag(true)
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .help("Switch at the current time. Download always saves the original.")
                .onChange(of: useOriginal) {
                    movie.open(origin, playing, at: commit, continuing: true)
                }
            }
            ZStack {
                Color.black
                if let problem = movie.failure {
                    VStack(spacing: 14) {
                        Image(systemName: "play.slash").font(.largeTitle)
                        Text(problem).multilineTextAlignment(.center)
                        Button("Try again") { movie.open(origin, playing, at: commit, continuing: true) }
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
                Button {
                    let position = movie.player.currentTime().seconds
                    guard position.isFinite, position >= 0, position < movie.duration else { return }
                    clipboard(SnapshotLink(commit: commit, path: item.path, at: position).text)
                    copied()
                } label: { Image(systemName: "link.badge.plus") }
                    .buttonStyle(.plain).disabled(!movie.ready)
                    .accessibilityLabel("Copy link to this time").help("Copy link to this time")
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
            // The picker changes before onChange opens the next source. Keep
            // the coverage, file size and quality on the same representation.
            let measured = movie.measuredFile ?? playing
            VideoMeter(usage: movie.usage, size: measured.size ?? 0, local: local, r2: r2,
                       quality: preview == nil ? nil : (measured.path == item.path ? "Original" : "Preview"))
        }
        .task {
            movie.open(origin, playing, at: commit)
            var pending = jump
            while !Task.isCancelled {
                movie.update()
                if let value = pending, movie.ready && movie.duration > 0 {
                    pending = nil
                    time = String(value)
                    if value < movie.duration { movie.seek(value) } else { invalid = true }
                }
                try? await Task.sleep(for: .milliseconds(250))
            }
        }
        .onDisappear { movie.close() }
    }
}

struct VideoMeter: View {
    let usage: VideoReadout
    let size: Int64
    let local: Bool
    let r2: Bool
    let quality: String?
    @State private var showingDetails = false

    private func amount(_ count: Int64) -> String {
        count == 0 ? "0 B" : fileBytes(count)
    }

    var percent: String {
        let read = usage.selected.unique
        guard size > 0, read > 0 else { return "0%" }
        if read == size { return "100%" }
        let share = Double(read) / Double(size)
        if share < 0.0001 { return "<0.01%" }
        if share > 0.9999 { return ">99.99%" }
        return share.formatted(.percent.precision(.fractionLength(0...2)))
    }

    var coverage: String {
        let read = usage.selected.unique
        let checked = amount(read), total = amount(size)
        // Rounded sizes can match even with missing ranges in a large file.
        if read < size && checked == total { return "\(amount(size - read)) left to verify" }
        return "\(checked) of \(total)"
    }

    var transfers: String {
        var detail = "Player received \(amount(usage.received))"
        if local { detail += " locally" }
        if r2 { detail += " from the helper" }
        detail += usage.received > usage.selected.received ? " across qualities" : " this session"
        var breakdown: [String] = []
        if usage.repeated > 0 { breakdown.append("\(amount(usage.repeated)) in repeat reads") }
        if usage.unverified > 0 { breakdown.append("\(amount(usage.unverified)) unverified") }
        if !breakdown.isEmpty { detail += "\n" + breakdown.joined(separator: " · ") }
        return detail
    }

    var exceedsFileSize: Bool { size > 0 && usage.received > size }

    private func row(_ label: String, _ count: Int64, bytes: Bool = true) -> some View {
        HStack(alignment: .firstTextBaseline) {
            Text(label).foregroundStyle(.secondary)
            Spacer(minLength: 8)
            Text(count.formatted() + (bytes ? " B" : "")).monospacedDigit().textSelection(.enabled)
        }
        .accessibilityElement(children: .combine)
    }

    private var details: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Player session").font(.headline)
            row(quality.map { "\($0) size" } ?? "File size", size)
            row("Range requests", usage.requests, bytes: false)
            row("Requested", usage.requested)
            row("Received by player", usage.received)
            row("Unverified", usage.unverified)
            Divider()
            Text("Verified data").font(.headline)
            row(quality.map { "Unique \($0.lowercased()) data" } ?? "Unique file data",
                usage.selected.unique)
            if quality != nil {
                row(quality == "Preview" ? "Unique original data" : "Unique preview data",
                    usage.otherUnique)
            }
            row("Repeated reads", usage.repeated)
            row("Total verified", usage.verified).fontWeight(.semibold)
            Divider()
            Group {
                Text("Seeking can fetch the same bytes again. Requests include read-ahead. Partial or rejected data stays unverified.")
                if r2 {
                    Text("The player receives data from the local helper. Its R2 reads in Workspace details can overlap with the player total.")
                } else {
                    Text("The app counts only video data it receives. Its own cache hits, transport overhead and storage reads are excluded.")
                }
            }
            .font(.caption).foregroundStyle(.secondary)
        }
        .font(.callout)
        .fixedSize(horizontal: false, vertical: true)
        .padding(16).frame(width: 340)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text("\(percent) verified").font(.headline).monospacedDigit()
                Spacer()
                Text([quality, coverage].compactMap { $0 }.joined(separator: " · "))
                    .foregroundStyle(.secondary).monospacedDigit()
                Button { showingDetails.toggle() } label: { Image(systemName: "info.circle") }
                    .buttonStyle(.plain).help("Show preview transfer details")
                    .accessibilityLabel("Show preview transfer details")
                    .popover(isPresented: $showingDetails) { details }
            }
            ProgressView(value: Double(usage.selected.unique), total: Double(max(1, size)))
                .controlSize(.small).accessibilityLabel("Unique file data verified")
                .accessibilityValue(percent)
                .help("Each verified byte counts once for the selected video, including read-ahead.")
            VStack(alignment: .leading, spacing: 2) {
                Text(transfers).monospacedDigit()
                if exceedsFileSize {
                    Text("The total can exceed the file size. The bar counts each byte once.")
                }
            }
            .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
        .padding(12).background(.quaternary.opacity(0.6), in: RoundedRectangle(cornerRadius: 10))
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
                MoviePreview(item: item, preview: model.tree?.preview(for: item), commit: commit,
                             origin: api.origin, local: model.localMode, r2: model.r2 != nil,
                             jump: model.landing?.at) { model.notify("Copied link to this time") }
            } else if item.isText || (item.isImage && (item.size ?? 0) <= Int64(8 << 20)) {
                DocumentPreview(item: item, api: api, commit: commit)
            } else {
                BytePreview(item: item, api: api, commit: commit)
            }
        }.padding(22)
    }
}
