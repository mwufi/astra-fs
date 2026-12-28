import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

// Keep the icon vector-based. Coordinates use the 1024-point macOS icon grid.
let rgb = CGColorSpace(name: CGColorSpace.sRGB)!

func color(_ hex: Int, _ alpha: CGFloat = 1) -> CGColor {
    let components = [16, 8, 0].map { CGFloat((hex >> $0) & 0xff) / 255 }
    return CGColor(colorSpace: rgb, components: components + [alpha])!
}

func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
    CGPoint(x: x, y: y)
}

func gradient(_ ctx: CGContext, _ path: CGPath, _ colors: [CGColor],
              from start: CGPoint, to end: CGPoint) {
    ctx.saveGState()
    ctx.addPath(path)
    ctx.clip()
    let ramp = CGGradient(colorsSpace: rgb, colors: colors as CFArray, locations: nil)!
    ctx.drawLinearGradient(ramp, start: start, end: end,
                           options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])
    ctx.restoreGState()
}

func outline(_ ctx: CGContext, _ path: CGPath, _ ink: CGColor, _ width: CGFloat) {
    ctx.addPath(path)
    ctx.setStrokeColor(ink)
    ctx.setLineWidth(width)
    ctx.strokePath()
}

func shadow(_ ctx: CGContext, _ path: CGPath, offset: CGFloat, blur: CGFloat, ink: CGColor) {
    ctx.saveGState()
    ctx.setShadow(offset: CGSize(width: 0, height: offset), blur: blur, color: ink)
    ctx.setFillColor(ink)
    ctx.addPath(path)
    ctx.fillPath()
    ctx.restoreGState()
}

func tile() -> CGPath {
    let path = CGMutablePath()
    path.move(to: point(512, 924))
    for quarter in 0..<4 {
        let rotation = CGAffineTransform(translationX: 512, y: 512)
            .rotated(by: -.pi / 2 * CGFloat(quarter))
        path.addLine(to: point(145, 412).applying(rotation))
        path.addCurve(to: point(412, 145).applying(rotation),
                      control1: point(354, 412).applying(rotation),
                      control2: point(412, 354).applying(rotation))
        path.addLine(to: point(412, 0).applying(rotation))
    }
    path.closeSubpath()
    return path
}

func plate(_ y: CGFloat, depth: CGFloat = 0) -> CGPath {
    let path = CGMutablePath()
    let front = y - depth
    path.move(to: point(474, y + 150))
    path.addQuadCurve(to: point(550, y + 150), control: point(512, y + 170))
    path.addLine(to: point(803, y + 20))
    path.addQuadCurve(to: point(822, y), control: point(822, y + 10))
    path.addLine(to: point(822, front))
    path.addQuadCurve(to: point(803, front - 20), control: point(822, front - 10))
    path.addLine(to: point(550, front - 150))
    path.addQuadCurve(to: point(474, front - 150), control: point(512, front - 170))
    path.addLine(to: point(221, front - 20))
    path.addQuadCurve(to: point(202, front), control: point(202, front - 10))
    path.addLine(to: point(202, y))
    path.addQuadCurve(to: point(221, y + 20), control: point(202, y + 10))
    path.closeSubpath()
    return path
}

func glint(center: CGPoint, width: CGFloat, height: CGFloat) -> CGPath {
    let path = CGMutablePath()
    let transform = CGAffineTransform(translationX: center.x, y: center.y)
        .scaledBy(x: width, y: height)
    path.move(to: point(-0.018, 0.95).applying(transform))
    for quarter in 0..<4 {
        let t = transform.rotated(by: -.pi / 2 * CGFloat(quarter))
        path.addQuadCurve(to: point(0.018, 0.95).applying(t), control: point(0, 1.05).applying(t))
        path.addCurve(to: point(0.95, 0.018).applying(t),
                      control1: point(0.16, 0.23).applying(t),
                      control2: point(0.23, 0.16).applying(t))
    }
    path.closeSubpath()
    return path
}

func draw(_ ctx: CGContext, pixels: Int, sample: Int) {
    let scale = CGFloat(pixels * sample) / 1024
    ctx.scaleBy(x: scale, y: scale)
    ctx.setLineJoin(.round)
    let base = tile()
    shadow(ctx, base, offset: -12 * scale, blur: 24 * scale, ink: color(0x000422, 0.45))
    gradient(ctx, base, [color(0x676bfa), color(0x3633ac), color(0x111747), color(0x061334)],
             from: point(184, 908), to: point(779, 137))
    outline(ctx, base, color(0xc7edff, 0.24), 3)
    ctx.addPath(base)
    ctx.clip()

    for index in 0..<3 {
        let y = CGFloat(413 + index * 112)
        let face = plate(y)
        let edge = plate(y, depth: 37)
        shadow(ctx, edge, offset: -24 * scale, blur: 34 * scale, ink: color(0x060936, 0.73))
        gradient(ctx, edge, [color(0x6fc8ff), color(0x4556ed), color(0x2525b2)],
                 from: point(225, y), to: point(793, y - 116))
        outline(ctx, edge, color(0x8deeff, 0.62), 3)
        let fills = index == 2
            ? [color(0x72b2ff), color(0x4e5afa), color(0x4029be)]
            : [color(0x888aff), color(0x5953f8), color(0x4633eb)]
        gradient(ctx, face, fills, from: point(396, y + 178), to: point(572, y - 146))
        outline(ctx, face, color(0xd9faff, 0.81), pixels < 64 ? 10 : 5)
    }

    let star = glint(center: point(512, 657), width: 186, height: 149)
    shadow(ctx, star, offset: -5 * scale, blur: 40 * scale, ink: color(0x50ffe6, 0.55))
    gradient(ctx, star, [color(0xffffff), color(0xb4ffeb), color(0x46f5dc)],
             from: point(516, 742), to: point(594, 542))
    outline(ctx, star, color(0xf7fffd, 0.9), pixels < 64 ? 14 : 3)
}

func render(_ size: Int, to file: URL) throws {
    let sample = size < 128 ? 4 : 2
    func bitmap(_ width: Int) -> CGContext {
        CGContext(data: nil, width: width, height: width, bitsPerComponent: 8,
                  bytesPerRow: width * 4, space: rgb,
                  bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    }
    let canvas = bitmap(size * sample)
    draw(canvas, pixels: size, sample: sample)
    let output = bitmap(size)
    output.interpolationQuality = .high
    output.draw(canvas.makeImage()!, in: CGRect(x: 0, y: 0, width: size, height: size))
    let destination = CGImageDestinationCreateWithURL(file as CFURL, UTType.png.identifier as CFString, 1, nil)!
    CGImageDestinationAddImage(destination, output.makeImage()!, nil)
    guard CGImageDestinationFinalize(destination) else { throw CocoaError(.fileWriteUnknown) }
}

let directory = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
for side in [16, 32, 128, 256, 512] {
    for scale in 1...2 {
        let suffix = scale == 1 ? "" : "@2x"
        let filename = "icon_\(side)x\(side)\(suffix).png"
        try render(side * scale, to: directory.appendingPathComponent(filename))
    }
}
