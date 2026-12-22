// Draws the app icon and mark from the dashboard's logo, in the desk's gold on graphite.  swift scripts/icon.swift
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

func draw(_ path: String, size: Int, background: Bool) {
    let space = CGColorSpace(name: CGColorSpace.sRGB)!
    let ctx = CGContext(data: nil, width: size, height: size, bitsPerComponent: 8, bytesPerRow: 0, space: space,
                        bitmapInfo: (background ? CGImageAlphaInfo.noneSkipLast : .premultipliedLast).rawValue)!
    func colour(_ r: Int, _ g: Int, _ b: Int) -> CGColor { CGColor(colorSpace: space, components: [CGFloat(r) / 255, CGFloat(g) / 255, CGFloat(b) / 255, 1])! }
    if background { ctx.setFillColor(colour(0x0C, 0x0C, 0x0E)); ctx.fill(CGRect(x: 0, y: 0, width: size, height: size)) }
    let inset = background ? CGFloat(size) * 0.12 : 0
    ctx.translateBy(x: inset, y: CGFloat(size) - inset)
    let scale = (CGFloat(size) - 2 * inset) / 100
    ctx.scaleBy(x: scale, y: -scale)  // the logo's 100x100 box, y downwards
    ctx.setLineCap(.round); ctx.setLineJoin(.round); ctx.setLineWidth(8)
    ctx.setStrokeColor(colour(0xF1, 0xEC, 0xE1))
    ctx.move(to: CGPoint(x: 12, y: 40))
    ctx.addQuadCurve(to: CGPoint(x: 50, y: 46), control: CGPoint(x: 34, y: 22))
    ctx.addQuadCurve(to: CGPoint(x: 88, y: 40), control: CGPoint(x: 66, y: 22))
    ctx.move(to: CGPoint(x: 50, y: 46)); ctx.addLine(to: CGPoint(x: 50, y: 78))
    ctx.strokePath()
    ctx.setFillColor(colour(0xCD, 0xB1, 0x76))
    ctx.fillEllipse(in: CGRect(x: 43.5, y: 23.5, width: 13, height: 13))
    let out = CGImageDestinationCreateWithURL(URL(fileURLWithPath: path) as CFURL, UTType.png.identifier as CFString, 1, nil)!
    CGImageDestinationAddImage(out, ctx.makeImage()!, nil)
    CGImageDestinationFinalize(out)
}

draw("App/Assets.xcassets/AppIcon.appiconset/icon.png", size: 1024, background: true)
draw("App/Assets.xcassets/Mark.imageset/mark.png", size: 120, background: false)
