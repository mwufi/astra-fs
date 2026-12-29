import Foundation

/// Bytes in the selected representation. Only fully verified responses add coverage.
/// The ranges describe this session's history, independently of cache eviction.
public struct VideoTraffic: Sendable, Equatable {
    /// Range tasks submitted by the loader. A cancelled task can receive no body.
    public private(set) var requests: Int64 = 0
    public private(set) var requested: Int64 = 0
    public private(set) var received: Int64 = 0
    public private(set) var verified: Int64 = 0
    private var coverage = IndexSet()
    public var unique: Int64 { Int64(coverage.count) }
    public var repeated: Int64 { verified - unique }
    public var unverified: Int64 { received - verified }

    mutating func request(_ range: Range<Int64>) {
        requests += 1
        requested += Int64(range.count)
    }

    mutating func receive(_ count: Int) {
        received += Int64(count)
    }

    mutating func verify(_ range: Range<Int64>) {
        coverage.insert(integersIn: Int(range.lowerBound)..<Int(range.upperBound))
        verified += Int64(range.count)
    }

    // Only combine samples for the same pinned URL, including a return to
    // a previously selected quality. Two encodes have different byte offsets.
    mutating func append(_ other: Self) {
        requests += other.requests
        requested += other.requested
        received += other.received
        verified += other.verified
        coverage.formUnion(other.coverage)
    }
}

struct VideoReadout: Equatable {
    var selected = VideoTraffic()
    var requests: Int64 = 0
    var requested: Int64 = 0
    var received: Int64 = 0
    var verified: Int64 = 0
    var otherUnique: Int64 = 0
    var repeated: Int64 { verified - selected.unique - otherUnique }
    var unverified: Int64 { received - verified }
}

/// Returning to a quality preserves its coverage. A preview and its master
/// contribute to the same transfer total but have independent coverage.
struct VideoHistory {
    private var previous: [URL: VideoTraffic] = [:]

    mutating func finish(_ url: URL, _ traffic: VideoTraffic) {
        previous[url, default: VideoTraffic()].append(traffic)
    }

    func reading(_ url: URL, _ current: VideoTraffic) -> VideoReadout {
        var selected = previous[url] ?? VideoTraffic()
        selected.append(current)
        var result = VideoReadout(selected: selected, requests: selected.requests,
                                  requested: selected.requested, received: selected.received,
                                  verified: selected.verified)
        for (other, traffic) in previous where other != url {
            result.requests += traffic.requests
            result.requested += traffic.requested
            result.received += traffic.received
            result.verified += traffic.verified
            result.otherUnique += traffic.unique
        }
        return result
    }
}

/// Each response starts at a page boundary. Split it into independently evictable
/// pages so one large keyframe cannot displace all surrounding samples.
struct VideoPages {
    let pageSize: Int64
    private let capacity: Int
    private let size: Int64
    private var pages = [Int64: Data]()
    private var order = [Int64]()

    init(size: Int64, budget: Int = 64 << 20) {
        self.size = size
        pageSize = min(128 << 10, max(1, size / 16))
        capacity = max(8, budget / Int(pageSize))
    }

    var byteCount: Int { pages.values.reduce(0) { $0 + $1.count } }

    mutating func removeAll() {
        pages.removeAll()
        order.removeAll()
    }

    mutating func cached(_ range: Range<Int64>) -> Data? {
        let offset = range.lowerBound
        let key = offset - offset % pageSize
        guard let page = pages[key] else { return nil }
        if order.last != key {
            order.removeAll { $0 == key }
            order.append(key)
        }
        let start = Int(offset - key)
        let count = min(page.count - start, range.count)
        return page.subdata(in: start..<(start + count))
    }

    func missing(_ range: Range<Int64>, ahead: inout VideoReadAhead, allowPair: Bool = false) -> Range<Int64> {
        var start = range.lowerBound - range.lowerBound % pageSize
        // A high-bitrate video frame can occupy a whole page between AAC
        // samples. Fill a single such gap to avoid alternating small requests
        // for each track, while respecting pages that are already cached.
        if let previous = ahead.sequentialEnd, start - previous == pageSize, pages[previous] == nil {
            start = previous
        }
        let needed = 1 + (range.upperBound - start - 1) / pageSize
        let burst = ahead.batchPages(from: start, allowPair: allowPair && capacity >= 16)
        let count = max(min(8, needed), burst)
        let limit = start + min(count * pageSize, size - start)
        var end = start + min(pageSize, limit - start)
        while end < limit && pages[end] == nil { end += min(pageSize, limit - end) }
        return start..<end
    }

    mutating func insert(_ range: Range<Int64>, body: Data) {
        var key = range.lowerBound
        while key < range.upperBound {
            let length = Int(min(pageSize, range.upperBound - key))
            let offset = Int(key - range.lowerBound)
            if pages[key] != nil {
                order.removeAll { $0 == key }
            } else if order.count == capacity {
                pages.removeValue(forKey: order.removeFirst())
            }
            pages[key] = body.subdata(in: offset..<(offset + length))
            order.append(key)
            key += Int64(length)
        }
    }
}

/// AVFoundation can enqueue tiny audio samples many seconds ahead of video.
/// Give the larger samples a chance to catch up before fetching distant pages.
/// The deadline also lets unrecognized sample layouts make progress.
struct VideoReadAhead {
    private let adaptiveScrub: Bool
    private var trimNextBurst = false
    private var anchor: Int64?
    private(set) var sequentialEnd: Int64?
    private var adjacent = 0
    private var lead: Int64 = 0
    private var lastSmall: Int64?
    private var position: Double?
    private var hasPlayed = false
    private var playing = false
    private var lastObservation: TimeInterval = 0
    private var lastMovement: TimeInterval = 0
    private var delayedSince: TimeInterval?

    init(adaptiveScrub: Bool = false) {
        self.adaptiveScrub = adaptiveScrub
    }

    mutating func update(duration: Double, position: Double, playing: Bool, size: Int64, now: TimeInterval) {
        guard duration.isFinite, duration > 0, position.isFinite else { return }
        // AVPlayerView's built-in scrubbing controls bypass MovieSession.seek.
        // A paused time jump must free tiny video samples with a distant
        // keyframe, even when the player already reports the requested time.
        // Ignore sub-frame timebase jitter just after pausing.
        if !playing, !self.playing, let old = self.position, abs(old - position) > 0.01 {
            seek()
        }
        if self.position != position || self.playing != playing {
            lastMovement = now
            delayedSince = nil
        }
        lastObservation = now
        hasPlayed = hasPlayed || playing
        if playing { trimNextBurst = false }
        self.playing = playing
        self.position = position
        // Allow roughly six seconds at the average bitrate. A fixed distance
        // overfetches mobile encodes and stalls startup for large masters.
        lead = Int64(min(128 * 1_048_576, max(131_072, 6 * Double(size) / duration)))
    }

    mutating func seek() {
        // A paused jump often stops before the next sample. Keep unobserved
        // clients and ordinary playback on the original sequential policy.
        trimNextBurst = adaptiveScrub && position != nil && !playing
        hasPlayed = playing
        anchor = nil
        lastSmall = nil
        sequentialEnd = nil
        adjacent = 0
        delayedSince = nil
    }

    // Treat isolated small requests as metadata or a seek. Only consecutive
    // nearby tiny samples can be part of an audio scan.
    mutating func observe(_ request: Range<Int64>) -> Bool {
        if request.count > 4096 { anchor = request.upperBound }
        guard request.count <= 2048 else { return false }
        defer { lastSmall = request.lowerBound }
        guard let lastSmall else { return false }
        let gap = request.lowerBound - lastSmall
        return gap > 0 && gap <= 1 << 20
    }

    mutating func shouldDefer(offset: Int64, size: Int64, pageSize: Int64, now: TimeInterval) -> Bool {
        // Still images, startup, seeks and clients without player updates must
        // all work independently of playback state.
        guard let anchor, hasPlayed, now - lastObservation < 1,
              offset - anchor > lead, offset < size - pageSize else { return false }
        // A bitrate spike can exhaust the player's audio before the ordinary
        // video reads catch up. Resume requests if playback stops advancing.
        if delayedSince == nil { delayedSince = now }
        if playing && now - lastMovement > 0.45 && now - (delayedSince ?? now) > 0.25 {
            return false
        }
        return true
    }

    mutating func batchPages(from start: Int64, allowPair: Bool = false) -> Int64 {
        adjacent = sequentialEnd == start ? adjacent + 1 : 0
        guard adjacent >= 3 else { return 1 }
        // Only pair requests when 2 MiB fits within about two seconds at
        // the estimated bitrate. The lead above represents six seconds.
        if allowPair && playing && lead >= 6 << 20 { return 16 }
        // Trim one burst per paused seek. Sustained demand and interleaved
        // tracks then use full bursts even before play resumes.
        guard trimNextBurst else { return 4 }
        trimNextBurst = false
        return 3
    }

    mutating func completed(_ range: Range<Int64>) {
        sequentialEnd = range.upperBound
    }
}
