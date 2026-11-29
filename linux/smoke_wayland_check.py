"""Looks at the Wayland screenshots from smoke_wayland_inner.sh."""
import sys

import numpy as np
from PIL import Image

shot1, shot2, log = sys.argv[1:4]
text = open(log, encoding="utf-8", errors="replace").read()
ok = True


def note(level, msg):
    print(f"::{level}::{msg}")


if "Traceback" in text:
    tb = text[text.index("Traceback"):][:1800].replace("%", "%25").replace("\n", "%0A")
    note("error", "Python error on Wayland:%0A" + tb)
    ok = False
if "using X11 mode" in text:
    note("error", "Wayland overlay did not start: " + text.strip().replace("\n", " | ")[:600])
    ok = False

for name in (shot1, shot2):
    a = np.asarray(Image.open(name).convert("RGB")).astype(int)
    bg = (np.abs(a - (0x3C, 0xA0, 0x5A)).max(axis=2) <= 3).mean()
    body = int((np.abs(a - (0x7F, 0xA3, 0xC2)).max(axis=2) <= 3).sum())
    black = int((a.max(axis=2) <= 8).sum())
    key = int((np.abs(a - (1, 2, 3)).max(axis=2) <= 1).sum())
    msg = f"{name}: background={bg:.3f} robot pixels={body} black pixels={black} key pixels={key}"
    good = body > 40 and key == 0 and black < 2000 and bg > 0.95
    note("notice" if good else "error", msg)
    ok = ok and good

for line in text.splitlines():
    if line.startswith("pixbot:"):
        note("notice", line)
sys.exit(0 if ok else 1)
