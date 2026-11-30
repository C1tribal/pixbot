"""Wayland side of Pixbot's platform layer (Hyprland, sway and other desktops that
support the "layer shell": most wlroots desktops and KDE Plasma).

Why this exists: on Wayland, normal X11 windows (which Tk makes) can't be see-through
and can't be moved around freely, and an X11 program can't see Wayland windows.
So here:
  - Pixbot is drawn into one fully transparent overlay per screen (GTK + gtk-layer-shell).
    Only the pixels where he is take clicks; everything else clicks straight through.
  - Windows, screens, the focused window and the mouse position come from the
    desktop itself (Hyprland's or sway's IPC socket). Read-only, like everywhere else.

pixbot_os.py switches to this automatically when you're on Wayland and it can start.
Set PIXBOT_BACKEND=x11 to use the plain X11 version instead.
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

os.environ.setdefault("GDK_BACKEND", "wayland")
import gi  # noqa: E402
# pin every GTK piece to version 3 BEFORE importing any of them: otherwise a system that
# also has GTK 4 (Arch, Fedora...) hands out Gdk 4, which crashes next to Gtk 3
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import Gtk  # noqa: E402  (Gtk first, so Gdk 3 comes with it)
from gi.repository import Gdk, GLib, GtkLayerShell  # noqa: E402
import cairo  # noqa: E402

import pixbot_linux  # noqa: E402

NAME = "wayland"
# the names pixbot_os takes from here instead of from pixbot_linux
__all__ = ["NAME", "make_overlay", "raise_top", "get_monitors", "window_rect", "frame_rect",
           "is_window", "alive", "window_pid", "window_class", "window_title", "list_windows",
           "root_at", "foreground_window", "fullscreen_candidate", "exe_of", "cursor_pos",
           "last_input_tick", "mouse_down"]


def start():
    """True if the overlay can work here (Wayland + layer shell)."""
    ok, _ = Gtk.init_check(sys.argv)
    if not ok or not GtkLayerShell.is_supported():
        return False
    pixbot_linux._WL = sys.modules[__name__]
    os.environ["PIXBOT_WAYLAND"] = "1"            # screen reading uses grim (see pixbot_vision)
    return True


# ======================= the desktop's own information (IPC) =======================
def _hypr_path():
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not sig:
        return None
    for base in (os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), "hypr"), "/tmp/hypr"):
        p = os.path.join(base, sig, ".socket.sock")
        if os.path.exists(p):
            return p
    return None


_HYPR = _hypr_path()
_SWAY = bool(os.environ.get("SWAYSOCK")) and shutil.which("swaymsg") is not None
DESKTOP = "hyprland" if _HYPR else ("sway" if _SWAY else "other")


def _hypr(cmd):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(_HYPR)
        s.sendall(cmd.encode())
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    finally:
        s.close()
    return json.loads(data.decode("utf-8", "replace"))


def _swaymsg(kind):
    out = subprocess.run(["swaymsg", "-t", kind, "-r"], capture_output=True, text=True, timeout=1)
    return json.loads(out.stdout)


_cache = {}


def _cached(key, ttl, fn):
    hit = _cache.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < ttl:
        return hit[1]
    try:
        val = fn()
    except Exception:
        val = hit[1] if hit else None
    _cache[key] = (now, val)
    return val


def _monitors_raw():
    """[(rect, work, active workspace ids)] in the desktop's own (logical) coordinates."""
    out = []
    if _HYPR:
        for m in _hypr("j/monitors"):
            if m.get("disabled"):
                continue
            s = m.get("scale") or 1
            w, h = m["width"] / s, m["height"] / s
            if m.get("transform", 0) % 2:
                w, h = h, w
            x, y = m["x"], m["y"]
            rect = (x, y, x + round(w), y + round(h))
            rl, rt, rr, rb = (list(m.get("reserved") or []) + [0, 0, 0, 0])[:4]
            work = (rect[0] + rl, rect[1] + rt, rect[2] - rr, rect[3] - rb)
            ws = {(m.get("activeWorkspace") or {}).get("id"),
                  (m.get("specialWorkspace") or {}).get("id")} - {None, 0}
            out.append((rect, work, ws))
    elif _SWAY:
        for o in _swaymsg("get_outputs"):
            if not o.get("active"):
                continue
            r = o["rect"]
            rect = (r["x"], r["y"], r["x"] + r["width"], r["y"] + r["height"])
            out.append((rect, rect, {o.get("current_workspace")}))
    else:
        disp = Gdk.Display.get_default()
        for i in range(disp.get_n_monitors()):
            g = disp.get_monitor(i).get_geometry()
            rect = (g.x, g.y, g.x + g.width, g.y + g.height)
            out.append((rect, rect, set()))
    out.sort(key=lambda m: (m[0][0], m[0][1]))
    return out


def get_monitors():
    mons = _cached("mons", 1.0, _monitors_raw) or []
    return [(r, w) for r, w, _ in mons]


def _clients_raw():
    """Visible app windows, topmost first: [dict(id, rect, pid, cls, title, fs)]."""
    out = []
    if _HYPR:
        active = set()
        for _, _, ws in _cached("mons", 1.0, _monitors_raw) or []:
            active |= ws
        for c in _hypr("j/clients"):
            if not c.get("mapped", True) or c.get("hidden"):
                continue
            if (c.get("workspace") or {}).get("id") not in active:
                continue
            (x, y), (w, h) = c["at"], c["size"]
            fs = c.get("fullscreen")
            if isinstance(fs, bool):                       # older Hyprland
                fs = fs and c.get("fullscreenMode", 0) == 0
            else:                                          # newer: 0 none, 1 maximised, 2+ fullscreen
                fs = (fs or 0) >= 2
            out.append({"id": int(c["address"], 16), "rect": (x, y, x + w, y + h),
                        "pid": c.get("pid") or 0, "cls": c.get("class") or "",
                        "title": c.get("title") or "", "fs": fs,
                        "order": (0 if c.get("pinned") else 1, 0 if c.get("floating") else 1,
                                  c.get("focusHistoryID", 99))})
        out.sort(key=lambda c: c["order"])
    elif _SWAY:
        def walk(n, floating=False):
            for ch in n.get("floating_nodes", []):
                yield from walk(ch, True)
            for ch in n.get("nodes", []):
                yield from walk(ch, floating)
            if n.get("pid") and n.get("visible"):
                r = n["rect"]
                yield {"id": n["id"], "rect": (r["x"], r["y"], r["x"] + r["width"], r["y"] + r["height"]),
                       "pid": n["pid"], "cls": n.get("app_id") or "", "title": n.get("name") or "",
                       "fs": n.get("fullscreen_mode", 0) != 0, "focused": n.get("focused"),
                       "order": (0 if floating else 1, 0 if n.get("focused") else 1)}
        out = sorted(walk(_swaymsg("get_tree")), key=lambda c: c["order"])
    return out


def _clients():
    return _cached("clients", 0.15, _clients_raw) or []


def _client(h):
    for c in _clients():
        if c["id"] == h:
            return c
    return None


def window_rect(h):
    c = _client(h)
    return c["rect"] if c else None


frame_rect = window_rect


def is_window(h):
    return _client(h) is not None


alive = is_window


def window_pid(h):
    c = _client(h)
    return c["pid"] if c else 0


def window_class(h):
    c = _client(h)
    return c["cls"] if c else ""


def window_title(h):
    c = _client(h)
    return c["title"] if c else ""


def list_windows(my_pid):
    return [(c["id"], c["rect"]) for c in _clients()
            if c["pid"] != my_pid and c["title"]
            and c["rect"][2] - c["rect"][0] >= 150 and c["rect"][3] - c["rect"][1] >= 80]


def root_at(x, y):
    for c in _clients():
        r = c["rect"]
        if r[0] <= x < r[2] and r[1] <= y < r[3]:
            return c["id"]
    return None


def foreground_window():
    def get():
        if _HYPR:
            a = _hypr("j/activewindow")
            return int(a["address"], 16) if a and a.get("address") else None
        for c in _clients():
            if c.get("focused"):
                return c["id"]
        return None
    return _cached("active", 0.15, get)


def fullscreen_candidate(h, my_pid):
    c = _client(h)
    if not c or c["pid"] == my_pid or not c["fs"]:
        return None
    return c["rect"]


def exe_of(h):
    pid = window_pid(h)
    try:
        return os.path.basename(os.readlink(f"/proc/{pid}/exe")).lower()
    except OSError:
        return window_class(h).lower()


# ---- mouse (position only) ----
_ptr = {"pos": (0, 0), "down": False, "n": 0, "last": None}


def cursor_pos():
    def get():
        if _HYPR:
            p = _hypr("j/cursorpos")
            return int(p["x"]), int(p["y"])
        return None
    pos = _cached("cursor", 0.012, get)
    if pos is None:
        pos = _ptr["pos"]                  # sway / others: only known while over Pixbot
    return pos


def last_input_tick():
    """Changes whenever the mouse moves (Wayland doesn't let apps see other input)."""
    pos = cursor_pos()
    if pos != _ptr["last"]:
        _ptr["last"] = pos
        _ptr["n"] += 1
    return _ptr["n"]


def mouse_down():
    return _ptr["down"]


# ======================= the see-through overlay =======================
class _Event:
    def __init__(self, x_root, y_root, vw, num=1):
        self.x_root, self.y_root, self.num = x_root, y_root, num
        self.x, self.y = x_root - vw.x, y_root - vw.y
        self.widget = None


class VWin:
    """What used to be one Tk window: where it is, what it shows, its mouse bindings."""

    def __init__(self):
        self.x = self.y = self.w = self.h = 0
        self.visible = True
        self.surface = None
        self.binds = {}


_wins = []
_overlays = []
_pumping = [False]


class _Overlay(Gtk.Window):
    def __init__(self, gmon):
        super().__init__()
        g = gmon.get_geometry()
        self.rect = (g.x, g.y, g.x + g.width, g.y + g.height)
        GtkLayerShell.init_for_window(self)
        GtkLayerShell.set_namespace(self, "pixbot")
        GtkLayerShell.set_layer(self, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_monitor(self, gmon)
        for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.BOTTOM,
                     GtkLayerShell.Edge.LEFT, GtkLayerShell.Edge.RIGHT):
            GtkLayerShell.set_anchor(self, edge, True)
        GtkLayerShell.set_exclusive_zone(self, -1)     # cover bars too, don't push anything
        try:
            GtkLayerShell.set_keyboard_mode(self, GtkLayerShell.KeyboardMode.NONE)
        except Exception:
            GtkLayerShell.set_keyboard_interactivity(self, False)
        vis = self.get_screen().get_rgba_visual()
        if vis is not None:
            self.set_visual(vis)
        self.set_app_paintable(True)
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                        | Gdk.EventMask.POINTER_MOTION_MASK)
        self.connect("draw", self._draw)
        self.connect("button-press-event", self._press)
        self.connect("button-release-event", self._release)
        self.connect("motion-notify-event", self._motion)
        self.show_all()
        self._input = None
        self.update_input()

    def global_xy(self, ev):
        return int(self.rect[0] + ev.x), int(self.rect[1] + ev.y)

    def _draw(self, _w, cr):
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        for vw in _wins:
            if vw.visible and vw.surface is not None and self.touches(vw):
                cr.set_source_surface(vw.surface, vw.x - self.rect[0], vw.y - self.rect[1])
                cr.get_source().set_filter(cairo.FILTER_NEAREST)
                cr.paint()
        return False

    def touches(self, vw):
        r = self.rect
        return vw.x < r[2] and vw.x + vw.w > r[0] and vw.y < r[3] and vw.y + vw.h > r[1]

    def damage(self, x, y, w, h):
        self.queue_draw_area(int(x - self.rect[0]) - 1, int(y - self.rect[1]) - 1, int(w) + 2, int(h) + 2)

    def update_input(self):
        """Only Pixbot himself takes clicks; the rest of the screen clicks through."""
        rects = []
        for vw in _wins:
            if vw.visible and vw.binds and self.touches(vw):
                rects.append((int(vw.x - self.rect[0]), int(vw.y - self.rect[1]), vw.w, vw.h))
        if rects == self._input:
            return
        self._input = rects
        region = cairo.Region([cairo.RectangleInt(*r) for r in rects]) if rects else cairo.Region()
        self.input_shape_combine_region(region)

    # ---- mouse on Pixbot -> the same handlers Tk would call ----
    def _hit(self, gx, gy, seq):
        for vw in reversed(_wins):
            if vw.visible and seq in vw.binds and vw.x <= gx < vw.x + vw.w and vw.y <= gy < vw.y + vw.h:
                return vw
        return None

    def _call(self, seq, gx, gy, num=1):
        vw = self._hit(gx, gy, seq) or (_ptr.get("grab") if seq != "<Button-3>" else None)
        if vw and seq in vw.binds:
            try:
                vw.binds[seq](_Event(gx, gy, vw, num))
            except Exception:
                import traceback
                traceback.print_exc()

    def _press(self, _w, ev):
        gx, gy = self.global_xy(ev)
        _ptr["pos"] = (gx, gy)
        if ev.button == 1:
            _ptr["down"] = True
            _ptr["grab"] = self._hit(gx, gy, "<ButtonPress-1>")
            self._call("<ButtonPress-1>", gx, gy)
        elif ev.button == 3:
            self._call("<Button-3>", gx, gy, 3)
        return True

    def _release(self, _w, ev):
        gx, gy = self.global_xy(ev)
        if ev.button == 1:
            _ptr["down"] = False
            self._call("<ButtonRelease-1>", gx, gy)
            _ptr["grab"] = None
        return True

    def _motion(self, _w, ev):
        gx, gy = self.global_xy(ev)
        _ptr["pos"] = (gx, gy)
        if ev.get_state() & Gdk.ModifierType.BUTTON1_MASK:
            self._call("<B1-Motion>", gx, gy)
        return True


def _ensure_overlays():
    disp = Gdk.Display.get_default()
    n = disp.get_n_monitors()
    if len(_overlays) == n:
        return
    for o in _overlays:
        o.destroy()
    _overlays.clear()
    for i in range(n):
        _overlays.append(_Overlay(disp.get_monitor(i)))


def _pump(widget):
    """Run GTK's events from Tk's loop (both in this one thread)."""
    ctx = GLib.MainContext.default()
    for _ in range(50):
        if not ctx.pending():
            break
        ctx.iteration(False)
    widget.after(4, _pump, widget)


def _damage(vw, old=None):
    for o in _overlays:
        for r in (old, (vw.x, vw.y, vw.w, vw.h)):
            if r:
                o.damage(*r)
        o.update_input()


def make_overlay(win, key=None):
    """Turn a Tk window into a virtual one drawn on the overlay (the Tk window stays hidden)."""
    vw = VWin()
    _wins.append(vw)
    try:
        win.overrideredirect(True)
    except Exception:
        pass
    win.wm_withdraw()
    if not _pumping[0]:
        _pumping[0] = True
        _ensure_overlays()
        root = win._root()
        root.after(4, _pump, root)
        root.after(2000, _watch_monitors, root)

    def geometry(spec=None):
        if spec is None:
            return f"{vw.w}x{vw.h}+{vw.x}+{vw.y}"
        m = re.match(r"^(?:(\d+)x(\d+))?(?:\+(-?\d+)\+(-?\d+))?$", str(spec))
        if not m:
            return ""
        old = (vw.x, vw.y, vw.w, vw.h)
        if m.group(1):
            vw.w, vw.h = int(m.group(1)), int(m.group(2))
        if m.group(3) is not None:
            vw.x, vw.y = int(m.group(3)), int(m.group(4))
        if old != (vw.x, vw.y, vw.w, vw.h):
            _damage(vw, old)
        return ""

    def set_visible(v):
        if vw.visible != v:
            vw.visible = v
            _damage(vw)

    real_destroy = win.destroy

    def destroy():
        if vw in _wins:
            _wins.remove(vw)
            _damage(vw)
        real_destroy()

    def lift(*_a):
        if vw in _wins:
            _wins.remove(vw)
            _wins.append(vw)
            _damage(vw)

    win.geometry = win.wm_geometry = geometry
    win.deiconify = win.wm_deiconify = lambda: set_visible(True)
    win.withdraw = win.wm_withdraw = lambda: set_visible(False)
    win.destroy = destroy
    win.lift = win.tkraise = lift
    win.attributes = win.wm_attributes = lambda *a, **k: None
    win._pixbot_vw = vw
    return vw


def _watch_monitors(root):
    try:
        _ensure_overlays()
    except Exception:
        pass
    root.after(2000, _watch_monitors, root)


def raise_top(win):
    pass                                   # the overlay is always on top


def show(vw, img):
    """A new frame for a virtual window (from ShapedCanvas)."""
    import numpy as np
    if vw.w == 0:
        vw.w, vw.h = img.size
    a = np.asarray(img.convert("RGBa"))
    data = bytearray(a[..., [2, 1, 0, 3]].tobytes())        # cairo wants premultiplied BGRA
    vw.surface = cairo.ImageSurface.create_for_data(data, cairo.FORMAT_ARGB32, img.width, img.height,
                                                    img.width * 4)
    vw._data = data
    _damage(vw)
