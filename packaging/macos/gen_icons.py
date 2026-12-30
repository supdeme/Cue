#!/usr/bin/env python3
"""
Generate Cue desktop icons for macOS (Tahoe-compliant AppIcon.icns via make_squircle_icon.py)
and Windows (multi-resolution 16/32/48/256 PNG-compressed cue.ico).
"""
import argparse
import io
import os
import struct
import subprocess
from pathlib import Path
from PIL import Image


SWIFT_RENDER_BADGE = r'''
import AppKit
import CoreGraphics

let outFgPath = CommandLine.arguments[1]
let outWinBasePath = CommandLine.arguments[2]

func renderCanvas(size: Int, drawBlock: (CGContext, CGFloat) -> Void) -> Data {
    let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil, pixelsWide: size, pixelsHigh: size,
        bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
        colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0
    )!
    rep.size = NSSize(width: size, height: size)
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    let ctx = NSGraphicsContext.current!.cgContext
    ctx.clear(CGRect(x: 0, y: 0, width: size, height: size))
    ctx.setAllowsAntialiasing(true)
    ctx.setShouldAntialias(true)
    drawBlock(ctx, CGFloat(size))
    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using: .png, properties: [:])!
}

func drawCueGlyph(ctx: CGContext, box: CGRect, boostSmallStroke: Bool) {
    let s = box.width / 64.0
    let ox = box.minX
    let oy = box.minY

    // Subtle soft drop shadow under white glyph for depth
    ctx.saveGState()
    ctx.setShadow(
        offset: CGSize(width: 0, height: -max(1.0, 1.2 * s)),
        blur: max(1.5, 2.6 * s),
        color: CGColor(srgbRed: 0, green: 0, blue: 0, alpha: 0.42)
    )

    let strokeW = (boostSmallStroke ? 4.4 : 3.5) * s
    ctx.setStrokeColor(CGColor(srgbRed: 0.98, green: 0.985, blue: 1.0, alpha: 1.0))
    ctx.setLineWidth(strokeW)
    ctx.setLineCap(.round)

    // Left & right Cue frame bars (from icon.svg: M18 18v28 M46 18v28; CoreGraphics Y is bottom-up)
    let yTop = oy + (64.0 - 18.0) * s
    let yBot = oy + (64.0 - 46.0) * s
    let xLeft = ox + 18.0 * s
    let xRight = ox + 46.0 * s

    ctx.beginPath()
    ctx.move(to: CGPoint(x: xLeft, y: yBot))
    ctx.addLine(to: CGPoint(x: xLeft, y: yTop))
    ctx.move(to: CGPoint(x: xRight, y: yBot))
    ctx.addLine(to: CGPoint(x: xRight, y: yTop))
    ctx.strokePath()

    // Center play triangle (icon.svg: m28 22 14 10-14 10z -> (28,22), (42,32), (28,42))
    let pTop = CGPoint(x: ox + 27.6 * s, y: oy + (64.0 - 21.6) * s)
    let pMid = CGPoint(x: ox + 41.8 * s, y: oy + (64.0 - 32.0) * s)
    let pBot = CGPoint(x: ox + 27.6 * s, y: oy + (64.0 - 42.4) * s)
    let cornerR = (boostSmallStroke ? 1.0 : 1.45) * s

    let tri = CGMutablePath()
    let midLeft = CGPoint(x: pTop.x, y: (pTop.y + pBot.y) * 0.5)
    tri.move(to: midLeft)
    tri.addArc(tangent1End: pTop, tangent2End: pMid, radius: cornerR)
    tri.addArc(tangent1End: pMid, tangent2End: pBot, radius: cornerR)
    tri.addArc(tangent1End: pBot, tangent2End: pTop, radius: cornerR)
    tri.closeSubpath()

    ctx.setFillColor(CGColor(srgbRed: 0.98, green: 0.985, blue: 1.0, alpha: 1.0))
    ctx.addPath(tri)
    ctx.fillPath()
    ctx.restoreGState()
}

func drawAnodizedBadge(ctx: CGContext, rect: CGRect, radius: CGFloat, boostSmallStroke: Bool) {
    let badgePath = CGPath(roundedRect: rect, cornerWidth: radius, cornerHeight: radius, transform: nil)
    let cs = CGColorSpace(name: CGColorSpace.sRGB)!

    ctx.saveGState()
    ctx.addPath(badgePath)
    ctx.clip()

    // Deep anodized obsidian gradient (top slightly warmer slate -> bottom deep carbon)
    let gradColors = [
        CGColor(srgbRed: 0.165, green: 0.172, blue: 0.192, alpha: 1.0),
        CGColor(srgbRed: 0.098, green: 0.102, blue: 0.116, alpha: 1.0),
        CGColor(srgbRed: 0.068, green: 0.071, blue: 0.082, alpha: 1.0)
    ] as CFArray
    let locs: [CGFloat] = [0.0, 0.55, 1.0]
    let grad = CGGradient(colorsSpace: cs, colors: gradColors, locations: locs)!
    ctx.drawLinearGradient(
        grad,
        start: CGPoint(x: rect.midX, y: rect.maxY),
        end: CGPoint(x: rect.midX, y: rect.minY),
        options: []
    )

    // Subtle top studio softbox sheen
    let glowColors = [
        CGColor(srgbRed: 1.0, green: 1.0, blue: 1.0, alpha: 0.085),
        CGColor(srgbRed: 1.0, green: 1.0, blue: 1.0, alpha: 0.0)
    ] as CFArray
    let glowLocs: [CGFloat] = [0.0, 1.0]
    let glow = CGGradient(colorsSpace: cs, colors: glowColors, locations: glowLocs)!
    ctx.drawRadialGradient(
        glow,
        startCenter: CGPoint(x: rect.midX, y: rect.maxY + rect.height * 0.12),
        startRadius: 0,
        endCenter: CGPoint(x: rect.midX, y: rect.maxY + rect.height * 0.12),
        endRadius: rect.width * 0.78,
        options: []
    )

    // Precision machined inner bevel rim
    let insetRect = rect.insetBy(dx: max(1.0, rect.width * 0.004), dy: max(1.0, rect.width * 0.004))
    let innerPath = CGPath(
        roundedRect: insetRect,
        cornerWidth: max(1.0, radius - rect.width * 0.004),
        cornerHeight: max(1.0, radius - rect.width * 0.004),
        transform: nil
    )
    ctx.addPath(innerPath)
    ctx.setStrokeColor(CGColor(srgbRed: 1.0, green: 1.0, blue: 1.0, alpha: 0.14))
    ctx.setLineWidth(max(1.0, rect.width * 0.0045))
    ctx.strokePath()

    ctx.restoreGState()

    drawCueGlyph(ctx: ctx, box: rect, boostSmallStroke: boostSmallStroke)
}

// 1. Foreground badge for macOS brushed-silver squircle chassis (1024x1024 transparent)
let fgData = renderCanvas(size: 1024) { ctx, sz in
    let pad: CGFloat = 132.0
    let rect = CGRect(x: pad, y: pad, width: sz - pad * 2, height: sz - pad * 2)
    drawAnodizedBadge(ctx: ctx, rect: rect, radius: rect.width * 0.245, boostSmallStroke: false)
}
try! fgData.write(to: URL(fileURLWithPath: outFgPath))

// 2. Crisp Windows multi-size frames (256, 48, 32, 16) with high tray legibility
for sz in [256, 48, 32, 16] {
    let pngData = renderCanvas(size: sz) { ctx, fsz in
        let pad: CGFloat = (sz <= 32) ? (fsz * 0.04) : (fsz * 0.062)
        let rect = CGRect(x: pad, y: pad, width: fsz - pad * 2, height: fsz - pad * 2)
        drawAnodizedBadge(ctx: ctx, rect: rect, radius: rect.width * 0.24, boostSmallStroke: sz <= 32)
    }
    try! pngData.write(to: URL(fileURLWithPath: "\(outWinBasePath)_\(sz).png"))
}
'''


def build_ico(png_paths: list[tuple[int, Path]], out_ico: Path) -> None:
    """Pack RGBA PNG frames directly into a standard Vista+ PNG-encoded .ico file."""
    frames: list[tuple[int, bytes]] = []
    for sz, p in png_paths:
        raw = p.read_bytes()
        # Validate dimensions
        im = Image.open(io.BytesIO(raw))
        assert im.size == (sz, sz), f"Expected {sz}x{sz}, got {im.size}"
        frames.append((sz, raw))

    count = len(frames)
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    entries = []
    blobs = []
    for sz, data in frames:
        w_byte = 0 if sz >= 256 else sz
        h_byte = 0 if sz >= 256 else sz
        entry = struct.pack(
            "<BBBBHHII",
            w_byte,
            h_byte,
            0,      # palette count
            0,      # reserved
            1,      # color planes
            32,     # bits per pixel
            len(data),
            offset,
        )
        entries.append(entry)
        blobs.append(data)
        offset += len(data)

    out_ico.parent.mkdir(parents=True, exist_ok=True)
    out_ico.write_bytes(header + b"".join(entries) + b"".join(blobs))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mac-dir", required=True)
    ap.add_argument("--win-dir", required=True)
    ap.add_argument(
        "--squircle-script",
        default=str(Path.home() / ".agents/skills/mac-app-packager/scripts/make_squircle_icon.py"),
    )
    args = ap.parse_args()

    mac_dir = Path(args.mac_dir)
    win_dir = Path(args.win_dir)
    mac_dir.mkdir(parents=True, exist_ok=True)
    win_dir.mkdir(parents=True, exist_ok=True)

    fg_path = mac_dir / "cue_fg.png"
    icns_path = mac_dir / "AppIcon.icns"
    icon_1024_path = mac_dir / "icon_1024.png"
    win_base = win_dir / "_win_frame"
    ico_path = win_dir / "cue.ico"

    subprocess.run(
        ["swift", "-", str(fg_path), str(win_base)],
        input=SWIFT_RENDER_BADGE.encode("utf-8"),
        check=True,
    )

    subprocess.run(
        [
            "python3",
            args.squircle_script,
            "--fg",
            str(fg_path),
            "--style",
            "silver",
            "--scale",
            "0.78",
            "--out-icns",
            str(icns_path),
            "--out-png",
            str(icon_1024_path),
        ],
        check=True,
    )

    win_frames = [(sz, Path(f"{win_base}_{sz}.png")) for sz in (16, 32, 48, 256)]
    build_ico(win_frames, ico_path)
    for _, p in win_frames:
        if p.exists():
            p.unlink()

    print(f"Generated macOS icon: {icns_path} ({icns_path.stat().st_size} bytes)")
    print(f"Generated Windows icon: {ico_path} ({ico_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
