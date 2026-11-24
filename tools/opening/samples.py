#!/usr/bin/env python3
"""Ten banner designs to choose from. Build-time (system PIL + numpy):
   python3 tools/opening/samples.py      -> samples.bin, and PNG previews
Show them in a terminal with show_samples.py (pure Python)."""
import os, struct, zlib
from pathlib import Path
import numpy as np
from PIL import Image
import proto
from export import cells, picture, HERE

N = "/usr/share/fonts/truetype/noto/"
D = "/usr/share/fonts/truetype/dejavu/"
SAMPLES = [
    ("1  corners, italic, rainbow, 3D", {}),
    ("2  corners, upright, rainbow, 3D", {"font": N + "NotoSansDisplay-Black.ttf"}),
    ("3  real [ ] brackets, italic, rainbow, 3D", {"brackets": "glyph"}),
    ("4  no brackets, white X, rainbow FRAME", {"brackets": "none", "x_white": True}),
    ("5  flat and crisp: no 3D, no glow", {"flat": True}),
    ("6  tall narrow letters", {"font": N + "NotoSansDisplay-CondensedBlackItalic.ttf"}),
    ("7  terminal typeface, [X]FRAME", {"font": D + "DejaVuSansMono-Bold.ttf", "brackets": "glyph", "flat": True, "gap": 0.0}),
    ("8  rainbow top to bottom", {"hue": "y", "hue_span": 0.75}),
    ("9  neon: dark letters, bright rim", {"neon": True, "glow": 2.2, "font": N + "NotoSansDisplay-Black.ttf"}),
    ("10 X cut out of a block", {"brackets": "block", "font": N + "NotoSansDisplay-Black.ttf"}),
    ("11 sunset colours (pink to yellow)", {"hue_from": 0.90, "hue_span": 0.27}),
    ("12 ocean colours (green to violet)", {"hue_from": 0.38, "hue_span": 0.42}),
]
W, H = 56, 10


def main():
    blob, sheet = b"", []
    out = Path(os.environ.get("XFRAME_OPENING_OUT", "/tmp")) / "xframe-opening-preview"
    out.mkdir(parents=True, exist_ok=True)
    for name, style in SAMPLES:
        proto.STYLE = style
        L = proto.build(W, H)
        b = proto.shade(L, W, H, np.zeros(3)).astype(float)
        w = proto.shade(L, W, H, np.ones(3)).astype(float)
        frame = cells(np.dstack([b, np.clip(255 - (w - b).mean(axis=2), 0, 255)]))
        raw = zlib.compress(frame.tobytes(), 9)
        label = name.encode()
        blob += struct.pack("<4sHHHHI", b"XFS1", frame.shape[1], frame.shape[0], len(label), 0, len(raw)) + label + raw
        sheet.append(picture(frame, (48, 10, 36)))
    proto.STYLE = {}
    (HERE / "samples.bin").write_bytes(blob)
    img = Image.new("RGB", (sheet[0].width * 2 + 30, (sheet[0].height + 14) * ((len(sheet) + 1) // 2) + 10), (48, 10, 36))
    for i, im in enumerate(sheet):
        img.paste(im, (10 + (i % 2) * (im.width + 10), 10 + (i // 2) * (im.height + 14)))
    img = img.resize((img.width * 2, img.height * 2), Image.NEAREST)
    img.save(out / "samples.png")
    print(len(SAMPLES), "samples", len(blob), "bytes", out / "samples.png")


main()
