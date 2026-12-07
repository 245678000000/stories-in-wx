import AppKit
import CoreGraphics
import Foundation

// 生成符合 Apple macOS HIG 规范的 1024x1024 高清应用图标
let canvasSize: CGFloat = 1024
let colorSpace = CGColorSpaceCreateDeviceRGB()

guard let ctx = CGContext(
    data: nil,
    width: Int(canvasSize),
    height: Int(canvasSize),
    bitsPerComponent: 8,
    bytesPerRow: 0,
    space: colorSpace,
    bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
) else {
    fputs("创建绘图上下文失败\n", stderr)
    exit(1)
}

ctx.setAllowsAntialiasing(true)
ctx.setShouldAntialias(true)
ctx.interpolationQuality = .high

// 苹果规范：1024 画布内居中 824x824 连续圆角底板（圆角半径 185）
let margin: CGFloat = 100
let box = CGRect(x: margin, y: margin, width: canvasSize - margin * 2, height: canvasSize - margin * 2)
let radius: CGFloat = 185

func roundedRectPath(_ rect: CGRect, radius: CGFloat) -> CGPath {
    CGPath(roundedRect: rect, cornerWidth: radius, cornerHeight: radius, transform: nil)
}

let bgPath = roundedRectPath(box, radius: radius)

// 1. 外部柔和落地阴影
ctx.saveGState()
ctx.setShadow(
    offset: CGSize(width: 0, height: -18),
    blur: 42,
    color: CGColor(red: 0.02, green: 0.14, blue: 0.08, alpha: 0.32)
)
ctx.addPath(bgPath)
ctx.setFillColor(CGColor(red: 0.05, green: 0.45, blue: 0.25, alpha: 1.0))
ctx.fillPath()
ctx.restoreGState()

// 2. 裁剪到图标主体内部，绘制多层祖母绿到翡翠绿渐变
ctx.saveGState()
ctx.addPath(bgPath)
ctx.clip()

let baseColors = [
    CGColor(red: 0.04, green: 0.27, blue: 0.18, alpha: 1.0),   // 底部深祖母绿
    CGColor(red: 0.03, green: 0.56, blue: 0.31, alpha: 1.0),   // 中部微信翡翠绿
    CGColor(red: 0.09, green: 0.78, blue: 0.43, alpha: 1.0),   // 顶部清新薄荷绿
] as CFArray
if let linear = CGGradient(colorsSpace: colorSpace, colors: baseColors, locations: [0.0, 0.55, 1.0]) {
    ctx.drawLinearGradient(
        linear,
        start: CGPoint(x: box.minX, y: box.minY),
        end: CGPoint(x: box.maxX, y: box.maxY),
        options: []
    )
}

// 右上柔光晕（增加液态玻璃通透感）
let glowColors = [
    CGColor(red: 0.48, green: 1.0, blue: 0.74, alpha: 0.42),
    CGColor(red: 0.48, green: 1.0, blue: 0.74, alpha: 0.0),
] as CFArray
if let radial = CGGradient(colorsSpace: colorSpace, colors: glowColors, locations: [0.0, 1.0]) {
    ctx.drawRadialGradient(
        radial,
        startCenter: CGPoint(x: box.maxX - 140, y: box.maxY - 120),
        startRadius: 0,
        endCenter: CGPoint(x: box.maxX - 140, y: box.maxY - 120),
        endRadius: 480,
        options: []
    )
}

// 左下深邃暗部衬托立体感
let shadowGlowColors = [
    CGColor(red: 0.01, green: 0.14, blue: 0.09, alpha: 0.45),
    CGColor(red: 0.01, green: 0.14, blue: 0.09, alpha: 0.0),
] as CFArray
if let radial2 = CGGradient(colorsSpace: colorSpace, colors: shadowGlowColors, locations: [0.0, 1.0]) {
    ctx.drawRadialGradient(
        radial2,
        startCenter: CGPoint(x: box.minX + 120, y: box.minY + 100),
        startRadius: 0,
        endCenter: CGPoint(x: box.minX + 120, y: box.minY + 100),
        endRadius: 440,
        options: []
    )
}

// 顶部柔和液态玻璃弧形反光
ctx.saveGState()
let sheenRect = CGRect(x: box.minX - 60, y: box.midY + 80, width: box.width + 120, height: box.height * 0.65)
ctx.addEllipse(in: sheenRect)
ctx.clip()
let sheenColors = [
    CGColor(red: 1.0, green: 1.0, blue: 1.0, alpha: 0.18),
    CGColor(red: 1.0, green: 1.0, blue: 1.0, alpha: 0.0),
] as CFArray
if let sheenGrad = CGGradient(colorsSpace: colorSpace, colors: sheenColors, locations: [0.0, 1.0]) {
    ctx.drawLinearGradient(
        sheenGrad,
        start: CGPoint(x: box.midX, y: box.maxY),
        end: CGPoint(x: box.midX, y: box.midY + 60),
        options: []
    )
}
ctx.restoreGState()

// 3. 中央温润乳白聊天气泡轮廓（带轻盈阴影）
let bubble = CGMutablePath()
let bRect = CGRect(x: 244, y: 318, width: 536, height: 424)
bubble.addRoundedRect(in: bRect, cornerWidth: 162, cornerHeight: 162)
// 左下精致圆润尾巴
bubble.move(to: CGPoint(x: 342, y: 332))
bubble.addCurve(
    to: CGPoint(x: 258, y: 248),
    control1: CGPoint(x: 314, y: 282),
    control2: CGPoint(x: 282, y: 256)
)
bubble.addCurve(
    to: CGPoint(x: 428, y: 320),
    control1: CGPoint(x: 322, y: 252),
    control2: CGPoint(x: 382, y: 286)
)
bubble.closeSubpath()

// 先绘制气泡柔和落地阴影（避免被 clip 裁掉）
ctx.saveGState()
ctx.setShadow(
    offset: CGSize(width: 0, height: -18),
    blur: 38,
    color: CGColor(red: 0.01, green: 0.20, blue: 0.11, alpha: 0.36)
)
ctx.addPath(bubble)
ctx.setFillColor(CGColor(red: 0.98, green: 1.0, blue: 0.99, alpha: 1.0))
ctx.fillPath()
ctx.restoreGState()

// 再填充温润微渐变气泡本体
ctx.saveGState()
ctx.addPath(bubble)
let bubbleFillColors = [
    CGColor(red: 0.92, green: 0.99, blue: 0.95, alpha: 1.0),
    CGColor(red: 1.0, green: 1.0, blue: 1.0, alpha: 1.0),
] as CFArray
ctx.clip()
if let bGrad = CGGradient(colorsSpace: colorSpace, colors: bubbleFillColors, locations: [0.0, 1.0]) {
    ctx.drawLinearGradient(
        bGrad,
        start: CGPoint(x: bRect.midX, y: 245),
        end: CGPoint(x: bRect.midX, y: bRect.maxY),
        options: []
    )
}
ctx.restoreGState()

// 4. 气泡中央绘制翡翠星芒 ✦（呼应 stories-in-wx 品牌符号与时间记忆）
func drawFourPointStar(cx: CGFloat, cy: CGFloat, outerR: CGFloat, innerR: CGFloat) -> CGPath {
    let p = CGMutablePath()
    p.move(to: CGPoint(x: cx, y: cy + outerR))
    p.addQuadCurve(to: CGPoint(x: cx + outerR, y: cy), control: CGPoint(x: cx + innerR, y: cy + innerR))
    p.addQuadCurve(to: CGPoint(x: cx, y: cy - outerR), control: CGPoint(x: cx + innerR, y: cy - innerR))
    p.addQuadCurve(to: CGPoint(x: cx - outerR, y: cy), control: CGPoint(x: cx - innerR, y: cy - innerR))
    p.addQuadCurve(to: CGPoint(x: cx, y: cy + outerR), control: CGPoint(x: cx - innerR, y: cy + innerR))
    p.closeSubpath()
    return p
}

ctx.saveGState()
let mainStar = drawFourPointStar(cx: 500, cy: 526, outerR: 138, innerR: 26)
ctx.addPath(mainStar)
ctx.clip()
let starColors = [
    CGColor(red: 0.02, green: 0.50, blue: 0.27, alpha: 1.0),
    CGColor(red: 0.05, green: 0.78, blue: 0.40, alpha: 1.0),
] as CFArray
if let sGrad = CGGradient(colorsSpace: colorSpace, colors: starColors, locations: [0.0, 1.0]) {
    ctx.drawLinearGradient(
        sGrad,
        start: CGPoint(x: 380, y: 388),
        end: CGPoint(x: 620, y: 664),
        options: []
    )
}
ctx.restoreGState()

// 右上精致小伴星 ✨
ctx.saveGState()
let subStar = drawFourPointStar(cx: 628, cy: 616, outerR: 46, innerR: 10)
ctx.addPath(subStar)
ctx.setFillColor(CGColor(red: 0.08, green: 0.76, blue: 0.41, alpha: 0.78))
ctx.fillPath()
ctx.restoreGState()

// 5. 精致 2px 半透明内高光描边（还原 macOS 图标边缘玻璃光泽）
ctx.addPath(roundedRectPath(box.insetBy(dx: 1.5, dy: 1.5), radius: radius - 1.5))
ctx.setStrokeColor(CGColor(red: 1.0, green: 1.0, blue: 1.0, alpha: 0.28))
ctx.setLineWidth(3.0)
ctx.strokePath()

ctx.restoreGState()

guard let image = ctx.makeImage() else {
    fputs("导出 CGImage 失败\n", stderr)
    exit(1)
}

let outPath = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "AppIcon_1024.png"
let rep = NSBitmapImageRep(cgImage: image)
guard let pngData = rep.representation(using: .png, properties: [:]) else {
    fputs("PNG 编码失败\n", stderr)
    exit(1)
}
try pngData.write(to: URL(fileURLWithPath: outPath))
print("已生成高清图标: \(outPath)")
