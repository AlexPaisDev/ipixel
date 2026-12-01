"""
iPixel Advance - a Game Boy Advance-style console UI for a 64x16 iPixel Color LED strip:
pixel editor, GIF maker, image converter and design library.

Setup (Windows, Python 3.10+):
    pip install pypixelcolor bleak
Run:
    python ipixel_studio.py
It opens http://localhost:8765 in your browser.

Saved designs live in an "ipixel_library" folder next to this script.
Close the iPixel Color phone app first - the strip accepts one connection only.
"""
import asyncio
import base64
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pypixelcolor
from bleak import BleakScanner
from PIL import Image, ImageEnhance, ImageSequence

PORT = 8765
W, H = 64, 16
MAX_FRAMES = 60
MAX_SRC = 1024  # source images are shrunk to this size once, on load, for speed
TMP = tempfile.gettempdir()
# In a bundled .exe, __file__ is a temp folder that is deleted on exit, so keep designs next to the .exe
APP_DIR = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
LIB = os.path.join(APP_DIR, "ipixel_library")
lock = threading.Lock()      # serializes Bluetooth actions
fs_lock = threading.Lock()   # serializes library file writes
state = {"client": None, "addr": None}
SRC = ([], [])               # (frames, durations) of the image loaded in the converter
cur = {}                     # last item sent to the strip


# ---------- Bluetooth ----------
def scan():
    devices = asyncio.run(BleakScanner.discover(timeout=6))
    found = [{"name": d.name, "address": d.address} for d in devices if d.name]
    found.sort(key=lambda d: not d["name"].upper().startswith("LED"))
    return found


def drop_client():
    c = state["client"]
    state.update(client=None, addr=None)
    if c:
        try:
            c.disconnect()
        except Exception:
            pass


def get_client(addr):
    if state["client"] and state["addr"] == addr:
        return state["client"]
    drop_client()
    c = pypixelcolor.Client(addr)
    c.connect()
    state.update(client=c, addr=addr)
    return c


# ---------- Image conversion ----------
def data_bytes(data_url):
    return base64.b64decode(data_url.split(",", 1)[1])


def flatten(im):
    """Put transparency on black BEFORE any resizing (avoids dark fringes)."""
    im = im.convert("RGBA")
    return Image.alpha_composite(Image.new("RGBA", im.size, (0, 0, 0, 255)), im).convert("RGB")


def view_box(iw, ih, o):
    """Which part of the source image the strip shows: (left, top, width, height).
    The box may extend past the image (zoom out / black bars)."""
    A = W / H
    fit = o.get("fit", "contain")
    z = max(0.05, float(o.get("zoom", 1)))
    if fit == "stretch":
        vw, vh = iw, ih
    elif (fit == "cover") == (iw / ih >= A):
        vw, vh = ih * A, ih
    else:
        vw, vh = iw, iw / A
    vw, vh = vw / z, vh / z
    fx = min(1.0, max(0.0, float(o.get("fx", 50)) / 100))
    fy = min(1.0, max(0.0, float(o.get("fy", 50)) / 100))
    return fx * (iw - vw), fy * (ih - vh), vw, vh


def convert(im, o):
    """Turn an RGB image into a 64x16 RGB image, tuned for LED matrices."""
    if im.size == (W, H) and float(o.get("zoom", 1)) == 1:
        return im  # already the right size (e.g. drawn in the editor): untouched

    smooth = o.get("resample", "smooth") == "smooth"
    left, top, vw, vh = view_box(im.width, im.height, o)

    # Big source regions: average down first (box filter) so the final resize is clean
    k = int(min(vw / (W * 2), vh / (H * 2)))
    if smooth and k > 1:
        im = im.reduce(k)
        left, top, vw, vh = left / k, top / k, vw / k, vh / k
    box = (left, top, left + vw, top + vh)
    if smooth:
        im = im.transform((W * 4, H * 4), Image.EXTENT, box, Image.BICUBIC)
        im = im.resize((W, H), Image.LANCZOS)
    else:
        im = im.transform((W, H), Image.EXTENT, box, Image.NEAREST)

    # LED-friendly tuning, applied at the final tiny size
    for cls, key, default in (
        (ImageEnhance.Brightness, "brightness", 1.0),
        (ImageEnhance.Contrast, "contrast", 1.15),
        (ImageEnhance.Color, "saturation", 1.3),
    ):
        v = float(o.get(key, default))
        if v != 1.0:
            im = cls(im).enhance(v)
    g = float(o.get("gamma", 1.0))
    if g != 1.0:
        table = [round(255 * ((i / 255) ** (1 / g))) for i in range(256)]
        im = im.point(table * 3)
    sh = float(o.get("sharpen", 1.5))
    if sh != 1.0:
        im = ImageEnhance.Sharpness(im).enhance(sh)

    n = int(o.get("colors", 0))
    if n:
        D = getattr(Image, "Dither", Image)
        im = im.quantize(
            colors=n, dither=D.FLOYDSTEINBERG if o.get("dither") else D.NONE
        ).convert("RGB")
    return im


def load_source(raw):
    """Decode an uploaded image/GIF once and keep it for live previews."""
    global SRC
    im = Image.open(io.BytesIO(raw))
    frames, durations = [], []
    for fr in ImageSequence.Iterator(im):
        f = flatten(fr)
        f.thumbnail((MAX_SRC, MAX_SRC), Image.LANCZOS)
        frames.append(f)
        durations.append(max(20, int(fr.info.get("duration", 100) or 100)))
        if len(frames) >= MAX_FRAMES:
            break
    SRC = (frames, durations)
    return len(frames), frames[0].size


def render(o):
    frames, durations = SRC
    if not frames:
        raise ValueError("No image loaded yet")
    return [convert(f, o) for f in frames], durations


def save_animation(frames, durations, path):
    if len(frames) == 1:
        frames[0].save(path)
    else:
        frames[0].save(path, save_all=True, append_images=frames[1:],
                       duration=durations, loop=0, disposal=2)


# ---------- Items (what gets sent / saved) ----------
def make_item(frames, durations):
    durations = [max(20, int(d)) for d in durations]
    return {
        "kind": "image" if len(frames) == 1 else "anim",
        "n": len(frames),
        "delays": durations,
        "raw": base64.b64encode(b"".join(f.tobytes() for f in frames)).decode(),
    }


def text_item(text, color, animation, speed):
    return {"kind": "text", "text": text, "color": color,
            "animation": str(animation), "speed": int(speed)}


def item_frames(item):
    data = base64.b64decode(item["raw"])
    sz = W * H * 3
    return [Image.frombytes("RGB", (W, H), data[i * sz:(i + 1) * sz]) for i in range(item["n"])]


def write_json(path, obj):
    os.makedirs(LIB, exist_ok=True)
    tmp = path + ".tmp"
    with fs_lock:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        os.replace(tmp, path)


def read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# ---------- Current item ----------
def set_current(item):
    cur.clear()
    cur.update(item)
    cur["sent_at"] = time.time()
    write_json(os.path.join(LIB, "_current.json"), cur)


def load_current():
    try:
        cur.clear()
        cur.update(read_json(os.path.join(LIB, "_current.json")))
    except Exception:
        cur.clear()


def send_item(addr, item):
    c = get_client(addr)
    if item["kind"] == "text":
        c.send_text(item["text"], color=item["color"].lstrip("#"),
                    animation=int(item["animation"]), speed=int(item["speed"]))
    else:
        frames = item_frames(item)
        path = os.path.join(TMP, "ipixel_send." + ("gif" if len(frames) > 1 else "png"))
        save_animation(frames, item["delays"], path)
        c.send_image(path)
    set_current(item)


# ---------- Library ----------
def lib_path(item_id):
    if not re.fullmatch(r"[0-9A-Za-z-]+", str(item_id)):
        raise ValueError("bad id")
    return os.path.join(LIB, item_id + ".json")


def load_item(item_id):
    return read_json(lib_path(item_id))


def store_item(item, name):
    item = {k: v for k, v in item.items() if k not in ("id", "name", "created", "sent_at")}
    item["id"] = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    item["name"] = (name or "").strip() or ("Design " + time.strftime("%d %b %H:%M"))
    item["created"] = time.time()
    write_json(lib_path(item["id"]), item)
    return item["id"]


def lib_list():
    items = []
    if os.path.isdir(LIB):
        for fn in os.listdir(LIB):
            if not fn.endswith(".json") or fn.startswith("_"):
                continue
            try:
                it = read_json(os.path.join(LIB, fn))
            except Exception:
                continue
            thumb = it["raw"][:4096] if it.get("raw") else None  # first frame only
            out = {k: it.get(k) for k in ("id", "name", "kind", "n", "created", "text", "color",
                                          "animation", "speed")}
            out["thumb"] = thumb
            items.append(out)
    items.sort(key=lambda i: i.get("created") or 0, reverse=True)
    return {"items": items}


def lib_save(req):
    src = req["source"]
    if src == "converter":
        frames, durs = render(req.get("opts", {}))
        item = make_item(frames, durs)
    elif src == "editor":
        frames = [convert(flatten(Image.open(io.BytesIO(data_bytes(p)))), {}) for p in req["frames"]]
        item = make_item(frames, [req["delay"]] * len(frames))
    elif src == "text":
        item = text_item(req["text"], req["color"], req["animation"], req["speed"])
    elif src == "current":
        if not cur:
            raise ValueError("Nothing has been sent yet")
        if cur.get("id") and os.path.exists(lib_path(cur["id"])):
            return {"ok": True, "id": cur["id"], "already": True}
        item = dict(cur)
    else:
        raise ValueError("unknown source")
    return {"ok": True, "id": store_item(item, req.get("name"))}


def lib_delete(req):
    os.remove(lib_path(req["id"]))
    if cur.get("id") == req["id"]:
        cur.pop("id", None)
        cur.pop("name", None)
        write_json(os.path.join(LIB, "_current.json"), cur)
    return {"ok": True}


def lib_rename(req):
    it = load_item(req["id"])
    it["name"] = (req.get("name") or "").strip() or it["name"]
    write_json(lib_path(req["id"]), it)
    if cur.get("id") == req["id"]:
        cur["name"] = it["name"]
        write_json(os.path.join(LIB, "_current.json"), cur)
    return {"ok": True}


# ---------- Actions that talk to the strip ----------
def do_image(addr, png):
    frame = convert(flatten(Image.open(io.BytesIO(data_bytes(png)))), {})
    send_item(addr, make_item([frame], [100]))


def do_gif(addr, pngs, delay):
    frames = [convert(flatten(Image.open(io.BytesIO(data_bytes(p)))), {}) for p in pngs]
    send_item(addr, make_item(frames, [delay] * len(frames)))


def do_file(addr, opts):
    frames, durations = render(opts)
    send_item(addr, make_item(frames, durations))
    return len(frames)


def do_text(addr, text, color, animation, speed):
    send_item(addr, text_item(text, color, animation, speed))


def route(p, req):
    if p == "/scan":
        return {"devices": scan()}
    if p == "/file":
        return {"ok": True, "frames": do_file(req["addr"], req.get("opts", {}))}
    if p == "/image":
        do_image(req["addr"], req["png"])
    elif p == "/gif":
        do_gif(req["addr"], req["frames"], req["delay"])
    elif p == "/text":
        do_text(req["addr"], req["text"], req["color"], req["animation"], req["speed"])
    elif p == "/lib_send":
        send_item(req["addr"], load_item(req["id"]))
    elif p == "/current_send":
        if not cur:
            raise ValueError("Nothing has been sent yet")
        send_item(req["addr"], dict(cur))
    elif p == "/disconnect":
        drop_client()
    else:
        return {"error": "unknown route"}
    return {"ok": True}


# ---------- Actions that don't need Bluetooth ----------
def do_load(data):
    n, (iw, ih) = load_source(data_bytes(data))
    return {"ok": True, "frames": n, "size": [iw, ih]}


def do_preview(opts):
    frames, durations = render(opts)
    iw, ih = SRC[0][0].size
    _, _, vw, vh = view_box(iw, ih, opts)
    raw = b"".join(f.tobytes() for f in frames)
    return {"raw": base64.b64encode(raw).decode(), "n": len(frames),
            "delays": durations, "geom": [iw, ih, vw, vh]}


OFFLINE = {
    "/preview": lambda r: do_preview(r.get("opts", {})),
    "/load": lambda r: do_load(r["data"]),
    "/current": lambda r: {"item": dict(cur) if cur else None},
    "/lib_list": lambda r: lib_list(),
    "/lib_get": lambda r: {"item": load_item(r["id"])},
    "/lib_save": lib_save,
    "/lib_delete": lib_delete,
    "/lib_rename": lib_rename,
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/favicon"):
            self.send_response(204)
            self.end_headers()
            return
        self.reply(200, HTML, "text/html; charset=utf-8")

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        req = json.loads(self.rfile.read(n) or b"{}")
        offline = self.path in OFFLINE
        try:
            if offline:
                out = OFFLINE[self.path](req)
            else:
                with lock:
                    out = route(self.path, req)
            self.reply(200, json.dumps(out))
        except Exception as e:
            if not offline:
                drop_client()
            self.reply(200, json.dumps({"error": f"{type(e).__name__}: {e}"}))


HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>iPixel Advance</title>
<style>
@font-face{font-family:'Press Start 2P';font-style:normal;font-weight:400;font-display:block;src:url(data:font/woff2;base64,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) format('woff2')}
@font-face{font-family:'VT323';font-style:normal;font-weight:400;font-display:block;src:url(data:font/woff2;base64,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) format('woff2')}

:root{
 --cp-s:polygon(0 4px,2px 4px,2px 2px,4px 2px,4px 0,calc(100% - 4px) 0,calc(100% - 4px) 2px,calc(100% - 2px) 2px,calc(100% - 2px) 4px,100% 4px,100% calc(100% - 4px),calc(100% - 2px) calc(100% - 4px),calc(100% - 2px) calc(100% - 2px),calc(100% - 4px) calc(100% - 2px),calc(100% - 4px) 100%,4px 100%,4px calc(100% - 2px),2px calc(100% - 2px),2px calc(100% - 4px),0 calc(100% - 4px));
 --cp-m:polygon(0 8px,4px 8px,4px 4px,8px 4px,8px 0,calc(100% - 8px) 0,calc(100% - 8px) 4px,calc(100% - 4px) 4px,calc(100% - 4px) 8px,100% 8px,100% calc(100% - 8px),calc(100% - 4px) calc(100% - 8px),calc(100% - 4px) calc(100% - 4px),calc(100% - 8px) calc(100% - 4px),calc(100% - 8px) 100%,8px 100%,8px calc(100% - 4px),4px calc(100% - 4px),4px calc(100% - 8px),0 calc(100% - 8px));
 --cp-l:polygon(0 24px,8px 24px,8px 16px,16px 16px,16px 8px,24px 8px,24px 0,calc(100% - 24px) 0,calc(100% - 24px) 8px,calc(100% - 16px) 8px,calc(100% - 16px) 16px,calc(100% - 8px) 16px,calc(100% - 8px) 24px,100% 24px,100% calc(100% - 24px),calc(100% - 8px) calc(100% - 24px),calc(100% - 8px) calc(100% - 16px),calc(100% - 16px) calc(100% - 16px),calc(100% - 16px) calc(100% - 8px),calc(100% - 24px) calc(100% - 8px),calc(100% - 24px) 100%,24px 100%,24px calc(100% - 8px),16px calc(100% - 8px),16px calc(100% - 16px),8px calc(100% - 16px),8px calc(100% - 24px),0 calc(100% - 24px));
 --cp-o:polygon(25% 0,75% 0,75% 8%,88% 8%,88% 25%,100% 25%,100% 75%,88% 75%,88% 92%,75% 92%,75% 100%,25% 100%,25% 92%,12% 92%,12% 75%,0 75%,0 25%,12% 25%,12% 8%,25% 8%);
 --px:'Press Start 2P','Courier New',monospace;
 --vt:'VT323','Courier New',monospace;
}
*{box-sizing:border-box}
[hidden]{display:none!important}
html,body{margin:0;min-height:100%}
body{
 background-color:var(--room);
 background-image:conic-gradient(rgba(255,255,255,.035) 25%,transparent 0 50%,rgba(255,255,255,.035) 0 75%,transparent 0);
 background-size:8px 8px;
 font-family:var(--vt);font-size:20px;color:var(--fg);
 -webkit-font-smoothing:none;font-smooth:never;
 padding:12px;overflow-x:hidden;
}
button,input,select{font-family:var(--vt);font-size:19px;color:var(--fg)}
canvas{image-rendering:pixelated}
#stage{margin:0 auto;position:relative}
#console{position:absolute;left:0;top:0;width:1340px;height:860px;transform-origin:0 0;filter:drop-shadow(0 10px 0 rgba(0,0,0,.4))}

/* ---------- console shell ---------- */
.shoulder{position:absolute;top:0;width:230px;height:70px;background:var(--shelllo);clip-path:var(--cp-m);
 font:14px var(--px);color:var(--label);display:flex;align-items:flex-start;justify-content:center;padding-top:16px;cursor:pointer;user-select:none}
.shoulder.l{left:50px}.shoulder.r{right:50px}
.shoulder.down,.shoulder:active{transform:translateY(4px)}
.shell{position:absolute;left:0;right:0;top:34px;bottom:0;clip-path:var(--cp-l);
 background:linear-gradient(var(--shellhi) 0 8px,var(--shell) 8px calc(100% - 12px),var(--shelllo) calc(100% - 12px))}
.shell::before{content:'';position:absolute;inset:0;
 background:repeating-linear-gradient(135deg,transparent 0 10px,rgba(255,255,255,.04) 10px 12px)}
.bezel{position:absolute;left:196px;top:34px;width:948px;height:668px;background:var(--bezel);clip-path:var(--cp-m)}
.bz-top{position:absolute;left:24px;right:24px;top:8px;height:24px;display:flex;align-items:center;gap:14px;font:10px var(--px);color:var(--label);opacity:.9}
.bz-top b{margin-left:auto;font-size:10px;letter-spacing:1px}
.bz-bot{position:absolute;left:24px;right:24px;bottom:6px;height:22px;display:flex;align-items:center;justify-content:center;font:8px var(--px);color:var(--label);opacity:.7}
.pled{width:10px;height:10px;background:#3a2a2a;box-shadow:inset -2px -2px 0 rgba(0,0,0,.4)}
.pled.on{background:#ff4a3a;box-shadow:0 0 8px #ff4a3a,inset -2px -2px 0 rgba(0,0,0,.25)}
#lcd{position:absolute;left:24px;top:36px;width:900px;height:600px;background:var(--bg);overflow:hidden;
 box-shadow:0 0 0 4px #000}
#lcd::after{content:'';position:absolute;inset:0;pointer-events:none;z-index:60;
 background:repeating-linear-gradient(to bottom,rgba(0,0,0,.14) 0 1px,transparent 1px 3px),
 radial-gradient(ellipse at 50% 45%,transparent 55%,rgba(0,0,0,.35));}
#glare{position:absolute;inset:0;pointer-events:none;z-index:61;
 background:linear-gradient(115deg,rgba(255,255,255,.07) 0 14%,transparent 14% 18%,rgba(255,255,255,.04) 18% 22%,transparent 22%)}
.side{position:absolute;top:0;bottom:0;width:196px}
.side.left{left:0}.side.right{right:0}
.label{position:absolute;font:14px var(--px);color:var(--label);user-select:none}
.dpad{position:absolute;left:34px;top:290px;width:132px;height:132px;background:var(--btn);
 clip-path:polygon(33% 0,67% 0,67% 33%,100% 33%,100% 67%,67% 67%,67% 100%,33% 100%,33% 67%,0 67%,0 33%,33% 33%)}
.dpad::before{content:'';position:absolute;left:33%;top:33%;width:34%;height:34%;background:rgba(0,0,0,.25)}
.dpad button{position:absolute;width:44px;height:44px;border:0;background:transparent;padding:0;cursor:pointer}
.dpad button::after{content:'';position:absolute;left:50%;top:50%;border:7px solid transparent;transform:translate(-50%,-50%)}
.dpad .u{left:44px;top:0}.dpad .u::after{border-bottom-color:rgba(255,255,255,.35);margin-top:-3px}
.dpad .d{left:44px;bottom:0}.dpad .d::after{border-top-color:rgba(255,255,255,.35);margin-top:3px}
.dpad .l{left:0;top:44px}.dpad .l::after{border-right-color:rgba(255,255,255,.35);margin-left:-3px}
.dpad .r{right:0;top:44px}.dpad .r::after{border-left-color:rgba(255,255,255,.35);margin-left:3px}
.dpad button.down{background:rgba(255,255,255,.25)}
.round{position:absolute;width:68px;height:68px;background:var(--btn2);clip-path:var(--cp-o);border:0;padding:0;cursor:pointer;
 box-shadow:inset -6px -6px 0 rgba(0,0,0,.25),inset 6px 6px 0 rgba(255,255,255,.3)}
.round.down,.round:active{transform:translate(2px,3px)}
.pill{position:absolute;width:76px;height:22px;background:var(--btn);border:0;padding:0;cursor:pointer;transform:rotate(-24deg);
 clip-path:polygon(0 4px,4px 4px,4px 0,calc(100% - 4px) 0,calc(100% - 4px) 4px,100% 4px,100% calc(100% - 4px),calc(100% - 4px) calc(100% - 4px),calc(100% - 4px) 100%,4px 100%,4px calc(100% - 4px),0 calc(100% - 4px))}
.pill.down,.pill:active{filter:brightness(1.5)}
.vent{position:absolute;display:flex;gap:10px;transform:skewX(-24deg)}
.vent i{width:8px;height:70px;background:var(--shelllo);box-shadow:inset 3px 0 0 rgba(0,0,0,.25)}
.logo{position:absolute;left:34px;bottom:26px;display:flex;align-items:center;gap:12px;font:16px var(--px);color:var(--label);text-shadow:3px 3px 0 var(--shelllo)}
.logo canvas{width:64px;height:64px}
.logo small{display:block;font-size:8px;margin-top:6px;text-shadow:none;opacity:.8}

/* ---------- LCD app ---------- */
#app{position:absolute;inset:0;display:flex;flex-direction:column}
#hud{height:52px;flex:none;display:flex;align-items:center;gap:12px;padding:0 16px;background:var(--panel2);border-bottom:4px solid var(--line2)}
#hud canvas{width:32px;height:32px}
#hud .ttl{font:12px var(--px);color:var(--fg);text-shadow:3px 3px 0 var(--outline);transform:skewX(-8deg)}
#hud .ttl span{color:var(--accent)}
#hud .r{margin-left:auto;display:flex;align-items:center;gap:14px;font-size:18px;color:var(--fg2)}
.ld{display:inline-block;width:10px;height:10px;background:var(--fg2);margin-right:6px}
.ld.ok{background:var(--good);box-shadow:0 0 6px var(--good)}
.ld.err{background:var(--bad);box-shadow:0 0 6px var(--bad)}
#tabs{flex:none;display:flex;gap:8px;padding:12px 18px 6px}
#tabs button{flex:1;transform:skewX(-14deg);background:var(--panel);border:0;padding:8px 0;cursor:pointer;
 box-shadow:inset 0 0 0 3px var(--line2),3px 3px 0 var(--outline);color:var(--fg2)}
#tabs button span{display:inline-block;transform:skewX(14deg);font:10px var(--px)}
#tabs button:hover{color:var(--fg)}
#tabs button.sel{background:var(--accent);color:var(--accentfg);box-shadow:inset 0 0 0 3px var(--outline),4px 4px 0 var(--outline);animation:hop .5s steps(2) infinite alternate}
@keyframes hop{to{margin-top:-3px}}
#pages{flex:1;overflow-y:auto;overflow-x:hidden;padding:0 18px 10px;min-height:0}
#pages::-webkit-scrollbar,.ov::-webkit-scrollbar{width:12px;background:var(--panel2)}
#pages::-webkit-scrollbar-thumb,.ov::-webkit-scrollbar-thumb{background:var(--accent);box-shadow:inset 0 0 0 3px var(--outline)}
#msg{flex:none;height:104px;margin:0 16px 14px}
#msg .in{display:flex;gap:14px;align-items:flex-start;height:100%;padding:10px 14px}
#msg canvas{width:64px;height:64px;flex:none;background:var(--panel2);box-shadow:0 0 0 3px var(--line2)}
#msgtext{flex:1;font-size:22px;line-height:1.05;overflow-y:auto;max-height:100%;word-break:break-word}
#msgtext::after{content:'';display:inline-block;margin-left:8px;border:6px solid transparent;border-top-color:var(--accent);animation:blink 0.7s steps(1) infinite}
@keyframes blink{50%{opacity:0}}

/* windows */
.win{background:var(--line);padding:3px;clip-path:var(--cp-m);margin:12px 0;display:flex;flex-direction:column}
.win>.in{flex:1;background:var(--panel);box-shadow:inset 0 0 0 3px var(--line2);padding:16px 18px 14px;clip-path:var(--cp-s)}
.win h2{display:inline-block;transform:skewX(-12deg);background:var(--accent);color:var(--accentfg);font:10px var(--px);
 padding:5px 12px;margin:0 0 12px -6px;box-shadow:3px 3px 0 var(--outline)}
.row{display:flex;flex-wrap:wrap;gap:8px 10px;align-items:center;margin:10px 0}
small,.hint{color:var(--fg2);font-size:18px}
b{font-weight:normal;color:var(--accent)}

/* controls */
.in button:not(.sw):not(.tile),.ov button:not(.tile){
 background:var(--panel2);color:var(--fg);border:0;padding:7px 12px 6px;cursor:pointer;font:8px var(--px);line-height:1.5;
 box-shadow:inset 0 0 0 2px var(--line2),inset -3px -3px 0 rgba(0,0,0,.35),inset 3px 3px 0 rgba(255,255,255,.12);clip-path:var(--cp-s)}
.in button.on:not(.tile){background:var(--accent2);color:var(--outline)}
.in button.go:not(.tile),.ov button.go:not(.tile){background:var(--accent);color:var(--accentfg);box-shadow:inset 0 0 0 2px var(--outline),inset -3px -3px 0 rgba(0,0,0,.3),inset 3px 3px 0 rgba(255,255,255,.3)}
.in button:not(.sw):not(.tile):hover:not(:disabled),.ov button:not(.tile):hover:not(:disabled){background:var(--fg);color:var(--outline)}
.in button:not(.sw):not(.tile):active:not(:disabled),.ov button:not(.tile):active:not(:disabled){transform:translateY(2px)}
button:disabled{opacity:.4;cursor:default}
button:focus-visible,input:focus-visible,select:focus-visible{outline:3px dashed var(--accent2);outline-offset:2px}
.in .sw{width:28px;height:28px;padding:0;border:0;cursor:pointer;box-shadow:inset 0 0 0 3px var(--outline),0 0 0 2px var(--line2);clip-path:none}
input[type=text],input[type=number]{background:var(--panel2);border:0;padding:5px 8px;box-shadow:inset 0 0 0 3px var(--line2);color:var(--fg);min-width:0}
input[type=color]{width:46px;height:32px;padding:0;border:0;background:var(--panel2);box-shadow:inset 0 0 0 3px var(--line2);cursor:pointer}
input[type=file]{font-size:18px;max-width:320px}
input[type=file]::file-selector-button{font:8px var(--px);background:var(--accent);color:var(--accentfg);border:0;padding:8px 10px;margin-right:10px;cursor:pointer;box-shadow:inset 0 0 0 2px var(--outline)}
select{appearance:none;-webkit-appearance:none;border:0;padding:5px 30px 5px 8px;color:var(--fg);box-shadow:inset 0 0 0 3px var(--line2);
 background:linear-gradient(45deg,transparent 50%,var(--fg) 50%) calc(100% - 15px) 14px/6px 6px no-repeat,
 linear-gradient(-45deg,transparent 50%,var(--fg) 50%) calc(100% - 9px) 14px/6px 6px no-repeat,var(--panel2);cursor:pointer}
option{background:var(--panel);color:var(--fg)}
input[type=range]{-webkit-appearance:none;appearance:none;height:20px;background:transparent;width:150px;padding:0;box-shadow:none}
input[type=range]::-webkit-slider-runnable-track{height:8px;background:var(--panel2);box-shadow:inset 0 0 0 2px var(--line2)}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:14px;height:20px;margin-top:-6px;background:var(--accent);border:0;border-radius:0;box-shadow:inset 0 0 0 2px var(--outline)}
input[type=range]::-moz-range-track{height:8px;background:var(--panel2);box-shadow:inset 0 0 0 2px var(--line2)}
input[type=range]::-moz-range-thumb{width:14px;height:20px;background:var(--accent);border:0;border-radius:0;box-shadow:inset 0 0 0 2px var(--outline)}
input[type=checkbox]{-webkit-appearance:none;appearance:none;width:20px;height:20px;background:var(--panel2);box-shadow:inset 0 0 0 3px var(--line2);cursor:pointer;margin:0;vertical-align:middle}
input[type=checkbox]:checked{background:var(--accent);box-shadow:inset 0 0 0 3px var(--outline)}
.ctl{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:8px 18px;margin:12px 0}
.ctl label{display:flex;align-items:center;gap:10px}
.ctl label span.n{width:104px;color:var(--fg2)}
.ctl label span.v{width:44px;color:var(--accent)}
canvas#cv,canvas#pv,canvas#nowcv{background:#000;max-width:100%;box-shadow:0 0 0 4px var(--outline),0 0 0 7px var(--line2)}
canvas#cv{cursor:crosshair;margin:8px 0 6px}
canvas#pv{cursor:grab;margin:8px 0 6px}canvas#pv.drag{cursor:grabbing}
canvas#nowcv{margin:8px 0}
#frames{display:flex;gap:8px;overflow-x:auto;padding:8px 4px}
.th{background:#000;box-shadow:0 0 0 3px var(--line2);cursor:pointer;flex:none}
.th.cur{box-shadow:0 0 0 3px var(--accent)}
.cards{display:flex;flex-wrap:wrap;gap:14px;margin:8px 0}
.card{background:var(--panel2);box-shadow:inset 0 0 0 3px var(--line2);padding:10px;width:244px}
.card canvas{width:100%;background:#000;display:block;box-shadow:0 0 0 3px var(--outline)}
.card .txt{height:56px;display:flex;align-items:center;font:10px var(--px);overflow:hidden;background:#000;padding:0 8px;white-space:nowrap;box-shadow:0 0 0 3px var(--outline)}
.card .nm{margin:10px 0 0;font-size:22px;color:var(--fg);word-break:break-word}
.card .meta{color:var(--fg2);font-size:17px}
.card .btns{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
#nowtxt{margin:6px 0;font-size:21px}

/* home */
.homegrid{display:grid;grid-template-columns:1fr 1.1fr;gap:14px}
.hero{display:flex;align-items:center;gap:18px;min-height:176px}
.hero canvas{width:128px;height:128px;flex:none;animation:bob 1s steps(2) infinite alternate}
@keyframes bob{to{transform:translateY(-6px)}}
.hero .say{font-size:23px;line-height:1.1}
#menu{list-style:none;margin:0;padding:0}
#menu li{padding:7px 8px 6px 30px;position:relative;cursor:pointer;font:10px var(--px);line-height:1.6;margin:2px 0}
#menu li.sel{background:var(--accent);color:var(--accentfg)}
#menu li.sel::before{content:'';position:absolute;left:8px;top:50%;margin-top:-6px;border:6px solid transparent;border-left:9px solid var(--accentfg);animation:ptr .4s steps(2) infinite alternate}
@keyframes ptr{to{transform:translateX(4px)}}
#menu li:hover:not(.sel){background:var(--panel2)}

/* overlays: settings + dialog */
.ov{position:absolute;inset:0;z-index:40;background:rgba(0,0,0,.6);display:flex;align-items:center;justify-content:center;overflow:auto;padding:20px}
.ov .win{width:640px;max-width:100%;margin:0}
.themes{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:6px 0 14px}
.tile{border:0;padding:0;cursor:pointer;background:var(--panel2);font:8px var(--px);color:var(--fg);text-align:left;box-shadow:inset 0 0 0 3px var(--line2)}
.tile .sws{display:flex;height:34px}.tile .sws i{flex:1}
.tile span{display:block;padding:7px 8px 6px}
.tile.sel{box-shadow:inset 0 0 0 3px var(--accent),0 0 0 3px var(--accent);animation:hop .4s steps(2) infinite alternate}
.dlgtitle{font-size:24px;margin:0 0 12px}
#minput{width:100%}

/* ---------- boot / title / loading ---------- */
#boot{position:absolute;inset:0;z-index:30;background:var(--bg)}
.stage{position:absolute;inset:0;overflow:hidden}
#b-boot{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:26px;background:radial-gradient(circle at 50% 45%,var(--panel),var(--bg) 70%)}
#bootpip{width:160px;height:160px;animation:drop 1.5s steps(15) both}
@keyframes drop{0%{transform:translateY(-440px)}70%{transform:translateY(0)}82%{transform:translateY(-26px)}100%{transform:translateY(0)}}
#bootname{font:34px var(--px);letter-spacing:2px;text-shadow:5px 5px 0 var(--outline);
 background:linear-gradient(100deg,var(--fg) 40%,var(--accent) 50%,var(--fg) 60%) 100% 0/300% 100%;-webkit-background-clip:text;background-clip:text;color:transparent;
 animation:shine 1.4s steps(14) 1.3s both,fadein .2s steps(2) .9s both;filter:drop-shadow(5px 5px 0 var(--outline))}
@keyframes shine{to{background-position:0 0}}
@keyframes fadein{from{opacity:0}}
#bootsub{font:9px var(--px);color:var(--fg2);animation:fadein .2s steps(2) 1.6s both}
#b-title{background:var(--bg)}
.rays{position:absolute;inset:-60%;background:repeating-conic-gradient(var(--panel) 0 7.5deg,var(--bg) 0 15deg);animation:spin 40s steps(80) infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.vig{position:absolute;inset:0;background:radial-gradient(circle at 50% 42%,transparent 25%,var(--bg) 90%)}
.tbox{position:absolute;left:0;right:0;top:46px;text-align:center;animation:tdrop .9s steps(9) both}
@keyframes tdrop{from{transform:translateY(-200px)}}
.t1{display:block;font:64px var(--px);color:var(--accent);
 text-shadow:-4px 0 0 var(--outline),4px 0 0 var(--outline),0 -4px 0 var(--outline),0 4px 0 var(--outline),4px 4px 0 var(--outline),8px 8px 0 var(--outline),-4px -4px 0 var(--outline),-4px 4px 0 var(--outline),4px -4px 0 var(--outline)}
.t2{display:inline-block;margin-top:18px;font:30px var(--px);color:var(--fg);transform:skewX(-10deg);
 padding:8px 20px;background:var(--accent3);color:var(--outline);box-shadow:6px 6px 0 var(--outline)}
#titlepip{position:absolute;left:112px;top:178px;width:160px;height:160px;animation:bounce .6s steps(3) infinite alternate}
@keyframes bounce{to{transform:translateY(-22px)}}
#tickwrap{position:absolute;left:50%;top:366px;transform:translateX(-50%);padding:10px;background:#000;box-shadow:0 0 0 4px var(--outline),0 0 0 8px var(--line2);animation:fadein .2s steps(2) 1s both}
#ticker{width:480px;height:120px;display:block}
.press{position:absolute;left:0;right:0;top:536px;text-align:center;font:16px var(--px);color:var(--fg);text-shadow:3px 3px 0 var(--outline);animation:blink 1s steps(1) infinite}
.copy{position:absolute;left:0;right:0;bottom:8px;text-align:center;font:8px var(--px);color:var(--fg2)}
#b-load{background:var(--bg)}
.slab{position:absolute;left:-15%;width:130%;animation:slab .55s steps(6) both}
.slab.s1{top:120px;height:170px;background:var(--accent);transform:skewY(-7deg);animation-delay:0s}
.slab.s2{top:200px;height:150px;background:var(--outline);transform:skewY(-7deg);animation-delay:.1s;box-shadow:0 -6px 0 var(--fg),0 6px 0 var(--fg)}
.slab.s3{top:330px;height:44px;background:var(--accent2);transform:skewY(-7deg);animation-delay:.2s}
@keyframes slab{from{margin-left:-130%}}
#lt{position:absolute;left:0;right:0;top:238px;text-align:center;font:46px var(--px);font-style:italic;color:var(--fg);transform:skewY(-7deg) skewX(-8deg);
 text-shadow:5px 5px 0 var(--accent);animation:fadein .1s steps(2) .6s both}
#loadpip{position:absolute;top:96px;left:90px;width:96px;height:96px;z-index:3}
#star{position:absolute;left:770px;top:130px;width:72px;height:72px;z-index:3;animation:spin 1.6s steps(8) infinite}
.bar{position:absolute;left:130px;right:130px;top:450px;display:flex;gap:3px;padding:8px;background:var(--outline);box-shadow:0 0 0 4px var(--fg)}
.bar i{flex:1;height:22px;background:rgba(255,255,255,.1)}
.bar i.f{background:var(--accent)}.bar i.lead{background:var(--accent2)}
#pct{position:absolute;right:130px;top:410px;font:16px var(--px);color:var(--fg);text-shadow:3px 3px 0 var(--outline)}
#tip{position:absolute;left:130px;right:130px;top:508px;text-align:center;font-size:24px;color:var(--fg)}
#blinds{position:absolute;inset:0;z-index:50;pointer-events:none;overflow:hidden}
#blinds i{position:absolute;left:0;width:100%;height:10.2%;background:var(--outline);box-shadow:inset 0 -6px 0 var(--accent)}

@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}

</style></head><body>
<div id="stage"><div id="console">
 <div class="shoulder l" data-k="l">L</div><div class="shoulder r" data-k="r">R</div>
 <div class="shell">
  <div class="side left">
   <div class="dpad" id="dpad">
    <button class="u" data-k="up" aria-label="Up"></button><button class="d" data-k="down" aria-label="Down"></button>
    <button class="l" data-k="left" aria-label="Left"></button><button class="r" data-k="right" aria-label="Right"></button>
   </div>
   <div class="label" style="left:44px;top:250px">D-PAD</div>
   <div class="logo"><canvas id="logopip" aria-hidden="true"></canvas><div>iPIXEL<small>ADVANCE</small></div></div>
  </div>

  <div class="bezel">
   <div class="bz-top"><i class="pled on"></i><span>iPIXEL ADVANCE</span><b>64x16 LED LINK</b></div>
   <div id="lcd">
    <div id="app" hidden>
     <header id="hud">
      <canvas id="hudpip" aria-hidden="true"></canvas>
      <div class="ttl">iPIXEL <span>ADVANCE</span></div>
      <div class="r"><span><i class="ld" id="link"></i>LINK</span><span id="hudtheme"></span><span id="hudsnd"></span></div>
     </header>
     <nav id="tabs">
      <button data-tab="home"><span>HOME</span></button>
      <button data-tab="photo"><span>PHOTO</span></button>
      <button data-tab="draw"><span>DRAW</span></button>
      <button data-tab="text"><span>TEXT</span></button>
      <button data-tab="saves"><span>SAVES</span></button>
     </nav>

     <main id="pages">
      <!-- HOME -->
      <section class="page" id="p-home">
       <div class="homegrid">
        <div class="win"><div class="in hero"><canvas id="homepip" aria-hidden="true"></canvas>
         <div class="say" id="say"></div></div></div>
        <div class="win"><div class="in"><h2>MENU</h2><ul id="menu"></ul></div></div>
       </div>
       <div class="win"><div class="in"><h2>DEVICE</h2>
        <div class="row">
         <button id="scan">Scan Bluetooth</button>
         <select id="devs"><option value="">(scan, or type address below)</option></select>
         <input id="addr" type="text" placeholder="AA:BB:CC:DD:EE:FF" size="20">
         <button id="disc">Disconnect</button>
        </div>
        <small>Close the iPixel phone app first: the strip only talks to one device.</small>
       </div></div>
       <div class="win"><div class="in"><h2>NOW SHOWING</h2>
        <div><canvas id="nowcv" width="512" height="128"></canvas></div>
        <div id="nowtxt"></div>
        <div class="row">
         <button id="nsave">Save to library</button>
         <button class="go" id="nresend">Resend</button>
         <button id="nedit">Edit</button>
        </div>
        <small>The last thing sent from this tool (kept between runs). The strip can't report what it shows, so changes from the phone app are not tracked.</small>
       </div></div>
      </section>

      <!-- PHOTO -->
      <section class="page" id="p-photo" hidden>
       <div class="win"><div class="in"><h2>PHOTO / GIF CONVERTER</h2>
        <div class="row">
         <input type="file" id="src" accept="image/*">
         <button id="zout">Zoom -</button><button id="zin">Zoom +</button>
         <button id="reset">Reset</button>
        </div>
        <canvas id="pv" width="768" height="192"></canvas>
        <div><small>Scroll over the preview to zoom, drag it to move the image.</small></div>
        <div class="ctl" id="ctl">
         <label><span class="n">Fit</span><select id="fit">
          <option value="contain">Whole image</option>
          <option value="cover">Fill strip (crop)</option>
          <option value="stretch">Stretch</option></select></label>
         <label><span class="n">Scaling</span><select id="resample">
          <option value="smooth">Smooth (photos)</option>
          <option value="pixel">Pixelated (pixel art)</option></select></label>
         <label><span class="n">Colors</span><select id="colors">
          <option value="0">Full color</option><option value="64">64</option>
          <option value="32">32</option><option value="16">16</option><option value="8">8</option></select></label>
         <label><span class="n">Dither</span><input type="checkbox" id="dither"> <small>(limited colors only)</small></label>
        </div>
        <div class="row">
         <button class="go" id="csend">Send to strip</button>
         <button id="csave">Save to library</button>
         <button id="cedit">Load into pixel editor</button>
        </div>
        <small>The preview shows round LEDs, like the real strip.</small>
       </div></div>
      </section>

      <!-- DRAW -->
      <section class="page" id="p-draw" hidden>
       <div class="win"><div class="in"><h2>PIXEL EDITOR</h2>
        <div class="row">
         <button id="t-pen" class="on">Pen</button><button id="t-erase">Eraser</button>
         <button id="t-fill">Fill</button><button id="t-pick">Pick</button>
         <input type="color" id="color" value="#ff0000">
         <span id="palette" style="display:flex;gap:6px"></span>
         <button id="clear">Clear frame</button>
        </div>
        <canvas id="cv" width="1024" height="256"></canvas>
       </div></div>
       <div class="win"><div class="in"><h2>ANIMATION FRAMES</h2>
        <div class="row">
         <b id="fcount"></b>
         <button id="f-add">+ Blank</button><button id="f-dup">Duplicate</button>
         <button id="f-del">Delete</button>
         <button id="f-left">Move &lt;</button><button id="f-right">Move &gt;</button>
        </div>
        <div class="row">
         <label>Frame time (ms) <input type="number" id="delay" value="150" min="20" max="5000" style="width:90px"></label>
         <button id="play">Play preview</button>
        </div>
        <div id="frames"></div>
        <div class="row">
         <button class="go" id="send">Send current frame</button>
         <button class="go" id="sendgif">Send animation</button>
         <button id="fsave">Save to library</button>
        </div>
        <small>Keep animations under about 40 frames. Long GIFs may not fit in the strip's memory.</small>
       </div></div>
      </section>

      <!-- TEXT -->
      <section class="page" id="p-text" hidden>
       <div class="win"><div class="in"><h2>SCROLLING TEXT</h2>
        <div class="row">
         <input id="text" type="text" value="Hello!" size="26">
         <input type="color" id="tcolor" value="#ffffff">
        </div>
        <div class="row">
         <label>Animation <select id="anim">
          <option value="0">0 (static)</option><option value="1" selected>1 (scroll left)</option>
          <option value="2">2</option><option value="3">3</option><option value="4">4</option>
          <option value="5">5</option><option value="6">6</option><option value="7">7</option>
         </select></label>
         <label>Speed <input type="number" id="speed" value="80" min="1" max="100" style="width:80px"></label>
        </div>
        <div class="row">
         <button class="go" id="sendtext">Send text</button>
         <button id="tsave">Save to library</button>
        </div>
       </div></div>
      </section>

      <!-- SAVES -->
      <section class="page" id="p-saves" hidden>
       <div class="win"><div class="in"><h2>SAVED DESIGNS</h2>
        <div class="cards" id="lib"></div>
        <small>Stored in the "ipixel_library" folder next to ipixel_studio.py. Use the Save buttons on the other tabs to add designs.</small>
       </div></div>
      </section>
     </main>

     <footer id="msg" class="win"><div class="in"><canvas id="msgpip" aria-hidden="true"></canvas><div id="msgtext"></div></div></footer>

     <!-- settings -->
     <div id="settings" class="ov" hidden><div class="win"><div class="in">
      <h2>SETTINGS</h2>
      <div id="themes" class="themes"></div>
      <div class="row">
       <button id="sSound"></button><button id="sScreen"></button><button id="sIntro"></button>
      </div>
      <div class="row"><button id="sReplay">Replay intro</button><button class="go" id="sClose">Close</button></div>
      <small>Arrow keys pick a theme. START or B closes.</small>
     </div></div></div>

     <!-- dialog -->
     <div id="modal" class="ov" hidden><div class="win"><div class="in">
      <p class="dlgtitle" id="mtitle"></p>
      <input id="minput" type="text">
      <div class="row"><button class="go" id="mok">OK</button><button id="mcancel">Cancel</button></div>
     </div></div></div>
    </div>

    <!-- boot / title / loading -->
    <div id="boot">
     <div id="b-boot" class="stage">
      <canvas id="bootpip" aria-hidden="true"></canvas>
      <div id="bootname">iPIXEL</div>
      <div id="bootsub">LED STRIP CONTROLLER</div>
     </div>
     <div id="b-title" class="stage" hidden>
      <div class="rays"></div><div class="vig"></div>
      <div class="tbox"><span class="t1">iPIXEL</span><span class="t2">ADVANCE</span></div>
      <canvas id="titlepip" aria-hidden="true"></canvas>
      <div id="tickwrap"><canvas id="ticker" width="512" height="128"></canvas></div>
      <div class="press">PRESS START</div>
      <div class="copy">64x16 LED STRIP CONTROLLER - FAN-MADE TOOL</div>
     </div>
     <div id="b-load" class="stage" hidden>
      <div class="slab s1"></div><div class="slab s2"></div><div class="slab s3"></div>
      <div id="lt">NOW LOADING</div>
      <canvas id="loadpip" aria-hidden="true"></canvas>
      <canvas id="star" width="9" height="9" aria-hidden="true"></canvas>
      <div id="pct">0%</div>
      <div class="bar" id="bar"></div>
      <div id="tip"></div>
     </div>
    </div>
    <div id="blinds" hidden></div>
    <div id="glare"></div>
   </div>
   <div class="bz-bot">DOT MATRIX WITH BLUETOOTH LOW ENERGY</div>
  </div>

  <div class="side right">
   <button class="round" data-k="a" style="right:30px;top:268px" aria-label="A button"></button>
   <button class="round" data-k="b" style="right:112px;top:318px" aria-label="B button"></button>
   <div class="label" style="right:48px;top:352px">A</div>
   <div class="label" style="right:128px;top:402px">B</div>
   <div class="vent" style="right:36px;bottom:60px"><i></i><i></i><i></i><i></i><i></i><i></i></div>
  </div>

  <button class="pill" data-k="select" style="left:480px;top:748px" aria-label="Select"></button>
  <button class="pill" data-k="start" style="left:620px;top:748px" aria-label="Start"></button>
  <div class="label" style="left:476px;top:790px;font-size:10px">SELECT</div>
  <div class="label" style="left:622px;top:790px;font-size:10px">START</div>
 </div>
</div></div>

<script>
const W=64,H=16,S=16;
const $=id=>document.getElementById(id);
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const reduce=window.matchMedia&&matchMedia('(prefers-reduced-motion: reduce)').matches;

/* ======================= settings + themes ======================= */
const KEYS='room shell shellhi shelllo btn btn2 label bezel bg panel panel2 fg fg2 line line2 accent accentfg accent2 accent3 good bad outline mbody mlight mdark led'.split(' ');
const T=(id,name,s)=>({id,name,v:s.split(' ').map(h=>'#'+h)});
const THEMES=[
 T('indigo','INDIGO','0b0b1c 5846a6 7a69c8 3a2c7a 26224a d9d4f2 e8e2ff 1a1a22 10123a 1c2468 0d1030 f4f1ff 9aa3e8 f4f1ff 5a66d6 ffd23f 1a1340 5ee6ff ff5d8f 5df08a ff5d6c 0a0c26 4fd1ff b0f0ff 2a86c0 5ee6ff'),
 T('emerald','EMERALD','06130f 1f8f68 45c79a 115c42 0c3a2b f2c94c e6fff3 12201b 0a2a22 11503e 072019 f1fff6 8fd9b4 f1fff6 3fae84 f2c94c 2a1f00 6cf0b0 ff7a59 6cf0b0 ff6b5e 04140f 6cf0b0 caffe4 2fa876 6cf0b0'),
 T('phantom','PHANTOM','060606 232327 3a3a42 0e0e10 0e0e10 e3122b f5f0e6 050506 0b0b0d 1a1a1f 050506 f5f0e6 a8a29a f5f0e6 e3122b e3122b f5f0e6 f5f0e6 ffd400 6be08a ff4d5a 000000 e3122b ff6b78 8c0a18 ff2a3d'),
 T('dmg','CLASSIC','25271c c9c7b8 e2e0d2 8f8d80 2e2e34 a3203f 3a3a8a 5c5c6e 9bbc0f 8bac0f a8c43a 0f380f 306230 0f380f 306230 0f380f 9bbc0f 306230 0f380f 0f380f 0f380f 0f380f 306230 8bac0f 0f380f 9bbc0f'),
 T('glacier','GLACIER','05101c d7ecf7 f3fbff 98bfd6 2a5f8a 35d0ff 1d4466 1b2a3a 06142b 0c2c55 04101f e8f6ff 7fb7e6 8fe3ff 2a6db0 35d0ff 021426 ffffff 9be7ff 62f0b0 ff5a76 021426 35d0ff b8f1ff 1b8fb8 7fe8ff'),
 T('sakura','SAKURA','1a0a1e f2a8cf ffd3e8 c9709f 7a2f66 fff0f7 6b2a5a 2a1a2f 2b1030 4a1f55 1d0a21 fff0f7 e0a3c8 fff0f7 c45fa0 ff7ac8 2b0b25 7ae8ff ffe27a 7af0b0 ff6b7a 1d0a21 ff9ad5 ffd0ea c95aa0 ff9ad5'),
 T('gold','TV GOLD','0f0b00 e8b800 ffd84a a87c00 2b2200 fff8d6 3a2e00 1a1400 1a1400 3a2e00 120e00 fff8d6 d9c36a fff8d6 b58900 ffd400 1a1400 ff7a1a ffffff 9bf06a ff5a3c 0d0a00 ffd400 fff08a b58900 ffd400'),
 T('atomic','ATOMIC','0a0418 8a4fd0 b78af0 5a2a96 2a1650 e8d6ff efe4ff 1a1030 14082e 2a1260 0c0420 f6efff b79af0 f6efff 7a4fd0 ff4fd8 1a0638 4fffe0 ffe04f 4fffa0 ff5a8a 0c0420 4fffe0 bffff4 1fb8a0 4fffe0'),
];
let settings={theme:'indigo',sound:true,screen:'fit',intro:true};
try{Object.assign(settings,JSON.parse(localStorage.getItem('ipixel.settings')||'{}'));}catch(e){}
function saveSettings(){try{localStorage.setItem('ipixel.settings',JSON.stringify(settings));}catch(e){}}

/* ======================= sound ======================= */
let ac=null;
const SFX={tick:[[880,.03]],ok:[[988,.05],[1319,.09]],err:[[196,.09],[147,.15]],start:[[523,.07],[659,.07],[784,.07],[1047,.18]],chime:[[784,.12],[1047,.25]],open:[[660,.04],[880,.06]]};
function sfx(name){
 if(!settings.sound)return;
 try{ac=ac||new (window.AudioContext||window.webkitAudioContext)();if(ac.state==='suspended')ac.resume();}catch(e){return;}
 let t=ac.currentTime;
 (SFX[name]||[]).forEach(([f,d])=>{
  const o=ac.createOscillator(),g=ac.createGain();
  o.type='square';o.frequency.value=f;
  g.gain.setValueAtTime(.035,t);g.gain.exponentialRampToValueAtTime(.0001,t+d);
  o.connect(g);g.connect(ac.destination);o.start(t);o.stop(t+d+.02);t+=d;
 });
}

/* ======================= Pip, the mascot ======================= */
const BASE=[
".......YY.......",
".......YY.......",
".......OO.......",
".......OO.......",
"...OOOOOOOOOO...",
"..OLLLBBBBBBBO..",
".OLLBBBBBBBBBBO.",
".OLBBWEBBWEBBBO.",
".OLBBEEBBEEBBBO.",
".OLPPBMBBMBPPBO.",
".OLBBBBMMBBBBDO.",
".ODDDDDDDDDDDDO.",
".ODAYCDAYCDAYDO.",
".ODDDDDDDDDDDDO.",
"..OOOOOOOOOOOO..",
"...OOO....OOO..."];
const SPR={};
function sprite(name){
 if(SPR[name])return SPR[name];
 const g=BASE.map(r=>r.split(''));
 for(let r=6;r<=10;r++)if(g[r][13]==='B')g[r][13]='D';
 g[5][12]='D';
 const set=(r,c,ch)=>{g[r][c]=ch;};
 if(name==='blink'||name==='happy'){[5,6,9,10].forEach(c=>set(7,c,'B'));}
 if(name==='happy'){[6,7,8,9].forEach(c=>set(10,c,'M'));}
 if(name==='worry'){set(9,6,'B');set(9,9,'B');set(9,7,'M');set(9,8,'M');set(10,7,'B');set(10,8,'B');set(10,6,'M');set(10,9,'M');set(3,12,'S');}
 if(name==='walkA'||name==='walkB'){
  const f=name==='walkA'?'..OOO.....OOO...':'....OOO...OOO...';
  g[15]=f.split('');
 }
 SPR[name]=g;return g;
}
function mix(a,b,t){
 const p=h=>[1,3,5].map(i=>parseInt(h.slice(i,i+2),16));
 const x=p(a),y=p(b);
 return '#'+x.map((v,i)=>Math.round(v*(1-t)+y[i]*t).toString(16).padStart(2,'0')).join('');
}
let pal={};
function readPal(){
 const cs=getComputedStyle(document.documentElement),v=n=>cs.getPropertyValue(n).trim();
 pal={O:v('--outline'),E:v('--outline'),M:v('--outline'),B:v('--mbody'),L:v('--mlight'),D:v('--mdark'),W:'#ffffff',
  P:'#ff9bb8',Y:v('--accent2'),u:mix(v('--accent2'),v('--outline'),.65),A:v('--accent'),C:v('--accent3'),S:'#8fe4ff'};
}
function drawPip(el,frame,lamp){
 const c=el.getContext('2d'),g=sprite(frame);
 c.clearRect(0,0,16,16);
 for(let y=0;y<16;y++)for(let x=0;x<16;x++){
  let ch=g[y][x];if(ch==='.')continue;
  if(ch==='Y'&&y<2&&!lamp)ch='u';
  c.fillStyle=pal[ch]||'#f0f';c.fillRect(x,y,1,1);
 }
}
const pips=[];
function regPip(el,mode,moody){el.width=16;el.height=16;const p={el,mode:mode||'idle',moody:!!moody,key:'',mood:null,until:0};pips.push(p);return p;}
function frameFor(p,t){
 if(p.mood&&t<p.until)return p.mood;
 if(p.mode==='walk')return (Math.floor(t/150)%2)?'walkA':'walkB';
 if(p.mode==='still')return 'idle';
 return (t%3400<150)?'blink':'idle';
}
function tickPips(){
 const t=performance.now(),lamp=(Math.floor(t/450)%2)===0;
 pips.forEach(p=>{
  if(!p.el.offsetParent)return;
  const f=frameFor(p,t),key=f+lamp;
  if(key===p.key)return;
  p.key=key;drawPip(p.el,f,lamp);
 });
}
setInterval(tickPips,60);
function setMood(name,ms){
 const t=performance.now();
 pips.forEach(p=>{if(p.moody){p.mood=name;p.until=t+(ms||1800);p.key='';}});
}
function favicon(){
 const c=document.createElement('canvas');c.width=16;c.height=16;drawPip(c,'idle',true);
 let l=document.querySelector('link[rel=icon]');
 if(!l){l=document.createElement('link');l.rel='icon';document.head.appendChild(l);}
 l.href=c.toDataURL('image/png');
}
function applyTheme(id){
 const t=THEMES.find(x=>x.id===id)||THEMES[0];
 KEYS.forEach((k,i)=>document.documentElement.style.setProperty('--'+k,t.v[i]));
 settings.theme=t.id;saveSettings();
 readPal();pips.forEach(p=>p.key='');tickPips();favicon();drawStar();
 $('hudtheme').textContent=t.name;
 if($('themes'))renderThemes();
}
// star sprite for the loading screen
const STAR=['....Y....','....Y....','...YYY...','..YYYYY..','YYYYYYYYY','..YYYYY..','...YYY...','....Y....','....Y....'];
function drawStar(){
 const c=$('star').getContext('2d');c.clearRect(0,0,9,9);
 c.fillStyle=getComputedStyle(document.documentElement).getPropertyValue('--accent3').trim();
 STAR.forEach((r,y)=>r.split('').forEach((ch,x)=>{if(ch==='Y')c.fillRect(x,y,1,1);}));
}

/* ======================= status / message box ======================= */
let msgTimer=null;
function status(m){
 const el=$('msgtext');clearInterval(msgTimer);el.textContent='';
 let i=0;
 msgTimer=setInterval(()=>{i+=2;el.textContent=m.slice(0,i);if(i>=m.length)clearInterval(msgTimer);},22);
 if(/^(error|scan failed)/i.test(m))setMood('worry',2600);
 else if(/(sent|saved|loaded|ready|found|deleted|welcome)/i.test(m))setMood('happy',1800);
}
function setLink(s){$('link').className='ld '+(s||'');}

/* ======================= dialogs ======================= */
let modalRes=null,modalConfirm=false;
function ask(msg,def,confirmOnly){
 return new Promise(res=>{
  modalRes=res;modalConfirm=!!confirmOnly;
  $('mtitle').textContent=msg;$('minput').value=def||'';$('minput').hidden=modalConfirm;
  $('modal').hidden=false;sfx('open');
  if(!modalConfirm){$('minput').focus();$('minput').select();}else $('mok').focus();
 });
}
function closeModal(ok){
 if(!modalRes)return;
 const r=modalRes;modalRes=null;$('modal').hidden=true;
 r(ok?(modalConfirm?true:$('minput').value):(modalConfirm?false:null));
}
$('mok').onclick=()=>closeModal(true);
$('mcancel').onclick=()=>closeModal(false);
$('minput').addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();closeModal(true);}});

/* ======================= tabs, menu, settings ======================= */
const TABS=['home','photo','draw','text','saves'];
let tab='home',homeIdx=0;
function goTab(t,quiet){
 if(!TABS.includes(t))return;
 tab=t;
 document.querySelectorAll('.page').forEach(p=>p.hidden=p.id!=='p-'+t);
 document.querySelectorAll('#tabs button').forEach(b=>b.classList.toggle('sel',b.dataset.tab===t));
 $('pages').scrollTop=0;
 if(!quiet)sfx('tick');
 if(t==='saves')loadLib();
}
document.querySelectorAll('#tabs button').forEach(b=>b.onclick=()=>goTab(b.dataset.tab));
function tabStep(d){goTab(TABS[(TABS.indexOf(tab)+d+TABS.length)%TABS.length]);}

const MENU=[['Send a photo or GIF','photo'],['Draw pixels','draw'],['Write scrolling text','text'],['Open saved designs','saves'],['Change theme','theme']];
function renderMenu(){
 const ul=$('menu');ul.innerHTML='';
 MENU.forEach((m,i)=>{
  const li=document.createElement('li');li.textContent=m[0];
  if(i===homeIdx)li.className='sel';
  li.onclick=()=>{homeIdx=i;renderMenu();menuGo();};
  li.onmouseenter=()=>{if(homeIdx!==i){homeIdx=i;renderMenu();}};
  ul.appendChild(li);
 });
}
function menuGo(){const t=MENU[homeIdx][1];sfx('ok');if(t==='theme')openSettings();else goTab(t,true);}
const SAYS=['I am Pip! Pick an app from the menu, then press A.','Tip: scroll over a photo preview to zoom in.','Tip: save designs you like and send them again any time.','Tip: press START to change the console color.'];
let sayI=0;
function rotateSay(){$('say').textContent=SAYS[sayI++%SAYS.length];}

let setOpen=false,themeIdx=0;
function renderThemes(){
 const box=$('themes');box.innerHTML='';
 THEMES.forEach((t,i)=>{
  const b=document.createElement('button');b.className='tile'+(t.id===settings.theme?' sel':'');
  const sw=document.createElement('div');sw.className='sws';
  [8,9,15,17,1].forEach(k=>{const s=document.createElement('i');s.style.background=t.v[k];sw.appendChild(s);});
  const n=document.createElement('span');n.textContent=t.name;
  b.append(sw,n);
  b.onclick=()=>{themeIdx=i;applyTheme(t.id);sfx('ok');};
  box.appendChild(b);
 });
 $('sSound').textContent='Sound: '+(settings.sound?'ON':'OFF');
 $('sScreen').textContent='Screen: '+(settings.screen==='fit'?'FIT WINDOW':'BIG');
 $('sIntro').textContent='Intro: '+(settings.intro?'ON':'OFF');
 $('hudsnd').textContent=settings.sound?'SND':'MUTE';
}
function openSettings(){setOpen=true;themeIdx=Math.max(0,THEMES.findIndex(t=>t.id===settings.theme));$('settings').hidden=false;renderThemes();sfx('open');}
function closeSettings(){setOpen=false;$('settings').hidden=true;sfx('tick');}
$('sClose').onclick=closeSettings;
$('sSound').onclick=()=>{settings.sound=!settings.sound;saveSettings();renderThemes();sfx('ok');};
$('sScreen').onclick=()=>{settings.screen=settings.screen==='fit'?'big':'fit';saveSettings();renderThemes();fitConsole();};
$('sIntro').onclick=()=>{settings.intro=!settings.intro;saveSettings();renderThemes();};
$('sReplay').onclick=()=>{closeSettings();runIntro(true);};

/* ======================= console buttons ======================= */
let phase='boot';
function primary(){
 if(tab==='home')menuGo();
 else if(tab==='photo')$('csend').click();
 else if(tab==='draw')$('sendgif').click();
 else if(tab==='text')$('sendtext').click();
}
function press(k){
 if(modalRes){if(k==='a')closeModal(true);else if(k==='b')closeModal(false);return;}
 if(phase==='title'){if(k==='start'||k==='a')startGame();return;}
 if(phase!=='app')return;
 if(setOpen){
  if(k==='left'||k==='right'||k==='up'||k==='down'){
   const d={left:-1,right:1,up:-4,down:4}[k];
   themeIdx=Math.max(0,Math.min(THEMES.length-1,themeIdx+d));applyTheme(THEMES[themeIdx].id);sfx('tick');
  }else if(k==='a'||k==='b'||k==='start')closeSettings();
  else if(k==='select'){settings.sound=!settings.sound;saveSettings();renderThemes();sfx('ok');}
  return;
 }
 if(k==='left'||k==='l')tabStep(-1);
 else if(k==='right'||k==='r')tabStep(1);
 else if(k==='up'||k==='down'){
  if(tab==='home'){homeIdx=(homeIdx+(k==='up'?-1:1)+MENU.length)%MENU.length;renderMenu();sfx('tick');}
  else $('pages').scrollBy({top:k==='up'?-110:110});
 }
 else if(k==='a')primary();
 else if(k==='b')goTab('home');
 else if(k==='start')openSettings();
 else if(k==='select'){settings.sound=!settings.sound;saveSettings();renderThemes();status(settings.sound?'Sound on.':'Sound off.');sfx('ok');}
}
document.querySelectorAll('[data-k]').forEach(el=>{
 el.addEventListener('pointerdown',e=>{e.preventDefault();el.classList.add('down');press(el.dataset.k);});
 ['pointerup','pointerleave','pointercancel'].forEach(ev=>el.addEventListener(ev,()=>el.classList.remove('down')));
});
const KEYMAP={ArrowLeft:'left',ArrowRight:'right',ArrowUp:'up',ArrowDown:'down',x:'a',X:'a',z:'b',Z:'b',Enter:'start',Backspace:'select',q:'l',Q:'l',w:'r',W:'r',Escape:'b'};
window.addEventListener('keydown',e=>{
 const tg=e.target&&e.target.tagName;
 if(modalRes){
  if(e.key==='Escape'){e.preventDefault();closeModal(false);}
  else if(e.key==='Enter'&&modalConfirm){e.preventDefault();closeModal(true);}
  return;
 }
 if(tg==='INPUT'||tg==='SELECT'||tg==='TEXTAREA'){
  if(e.key==='Escape'&&setOpen){closeSettings();}
  return;
 }
 if(tg==='BUTTON'&&(e.key==='Enter'||e.key===' '))return;
 const k=KEYMAP[e.key];if(!k)return;
 if(phase==='title'&&(e.key===' '))return;
 e.preventDefault();
 const el=document.querySelector('[data-k="'+k+'"]');
 if(el){el.classList.add('down');setTimeout(()=>el.classList.remove('down'),110);}
 press(k);
});
window.addEventListener('keydown',e=>{if(phase==='title'&&e.key===' '){e.preventDefault();startGame();}});

/* ======================= fit console to window ======================= */
function fitConsole(){
 const bw=1340,bh=860,pad=24;
 let s=Math.min((innerWidth-pad)/bw,settings.screen==='big'?3:(innerHeight-pad)/bh);
 s=Math.max(.4,Math.min(1.6,s));
 $('console').style.transform='scale('+s+')';
 $('stage').style.width=bw*s+'px';$('stage').style.height=bh*s+'px';
}
window.addEventListener('resize',fitConsole);

/* ======================= boot, title, loading ======================= */
const TIPS=['Scroll over a photo preview to zoom in.','Drag the preview to move the picture.','Close the iPixel phone app before connecting.','Short GIFs (under 40 frames) send fastest.','Save designs you like in the SAVES tab.','Press START any time to change the theme.'];
function show(id){['b-boot','b-title','b-load'].forEach(x=>$(x).hidden=x!==id);}
let tickTimer=null;
function buildTicker(text){
 const w=text.length*8+64,t=document.createElement('canvas');t.width=w;t.height=16;
 const c=t.getContext('2d');c.font='8px "Press Start 2P"';c.textBaseline='top';c.fillStyle='#fff';c.fillText(text,64,4);
 const d=c.getImageData(0,0,w,16).data;
 return {w,on:(x,y)=>d[(y*w+x)*4+3]>110};
}
async function startTicker(){
 try{await document.fonts.load('8px "Press Start 2P"');}catch(e){}
 const m=buildTicker('PRESS START TO LIGHT UP YOUR LED STRIP   64x16   PIXELS FOREVER   '),cx=$('ticker').getContext('2d');
 const col=getComputedStyle(document.documentElement).getPropertyValue('--led').trim();
 let off=0;clearInterval(tickTimer);
 const frame=()=>{
  cx.fillStyle='#000';cx.fillRect(0,0,512,128);
  for(let y=0;y<16;y++)for(let x=0;x<64;x++){
   const on=m.on((x+off)%m.w,y);
   cx.fillStyle=on?col:'#161616';cx.beginPath();cx.arc(x*8+4,y*8+4,3.2,0,6.2832);cx.fill();
  }
  off=(off+1)%m.w;
 };
 frame();tickTimer=setInterval(frame,70);
}
async function blinds(mid){
 const box=$('blinds');
 if(!box.children.length)for(let i=0;i<10;i++)box.appendChild(document.createElement('i'));
 const bars=[...box.children];
 bars.forEach((b,i)=>{b.style.top=(i*10)+'%';b.style.transition='none';b.style.transform='translateX('+(i%2?'100%':'-100%')+')';});
 box.hidden=false;void box.offsetWidth;
 const dur=reduce?10:340,gap=reduce?0:38;
 bars.forEach((b,i)=>{b.style.transition='transform '+dur+'ms steps(7) '+(i*gap)+'ms';b.style.transform='translateX(0)';});
 await sleep(dur+bars.length*gap+60);
 mid();
 bars.forEach((b,i)=>{b.style.transition='transform '+dur+'ms steps(7) '+(i*gap)+'ms';b.style.transform='translateX('+(i%2?'-100%':'100%')+')';});
 await sleep(dur+bars.length*gap+60);
 box.hidden=true;
}
async function runIntro(forceFull){
 phase='boot';$('boot').hidden=false;$('app').hidden=true;
 if(!forceFull&&(!settings.intro||reduce)){await loadScreen(true);return;}
 show('b-boot');sfx('chime');
 await sleep(2900);
 show('b-title');phase='title';startTicker();
}
function startGame(){
 if(phase!=='title')return;
 sfx('start');clearInterval(tickTimer);phase='loading';loadScreen(false);
}
async function loadScreen(quick){
 phase='loading';$('boot').hidden=false;show('b-load');
 const bar=$('bar');bar.innerHTML='';
 const N=36;for(let i=0;i<N;i++)bar.appendChild(document.createElement('i'));
 const segs=[...bar.children];
 $('tip').textContent=TIPS[Math.floor(Math.random()*TIPS.length)];
 const tipT=setInterval(()=>{$('tip').textContent=TIPS[Math.floor(Math.random()*TIPS.length)];},1400);
 const minT=quick?900:2800,t0=performance.now();
 let ready=false;
 Promise.all([loadCurrent(),loadLib(),document.fonts.ready].map(p=>Promise.resolve(p).catch(()=>{}))).then(()=>ready=true);
 let p=0;
 while(true){
  const el=performance.now()-t0,target=Math.min(1,el/minT);
  p=Math.max(p,Math.min(target,ready?1:.9));
  const n=Math.floor(p*N);
  segs.forEach((s,i)=>s.className=i<n?(i===n-1&&p<1?'lead':'f'):'');
  $('pct').textContent=Math.floor(p*100)+'%';
  $('loadpip').style.left=(130+p*(640-70))+'px';
  if(p>=1&&el>=minT)break;
  await sleep(50);
 }
 clearInterval(tipT);
 await sleep(quick?100:350);
 await blinds(()=>{$('boot').hidden=true;$('app').hidden=false;goTab('home',true);});
 phase='app';sfx('ok');
 status('Welcome back! I am Pip. Pick an app and press A.');
}

/* ======================= editor ======================= */
const cv=$('cv'),ctx=cv.getContext('2d');
const pvEl=$('pv'),pc=pvEl.getContext('2d');
const nctx=$('nowcv').getContext('2d');
const blank=()=>new Array(W*H).fill(null);
let frames=[blank()],cur=0,px=frames[0],tool='pen',down=false,timer=null;

function drawGrid(c2d,arr,cs,round){
 c2d.fillStyle='#000';c2d.fillRect(0,0,W*cs,H*cs);
 for(let y=0;y<H;y++)for(let x=0;x<W;x++){
  const c=arr[y*W+x];
  if(round){
   c2d.fillStyle=c||'#1a1a1a';
   c2d.beginPath();c2d.arc(x*cs+cs/2,y*cs+cs/2,cs*0.4,0,6.2832);c2d.fill();
  }else if(c){c2d.fillStyle=c;c2d.fillRect(x*cs,y*cs,cs,cs);}
 }
}
function decodeRaw(b64,n){
 const bin=atob(b64),out=[];
 for(let f=0;f<n;f++){
  const a=blank(),o=f*W*H*3;
  for(let i=0;i<W*H;i++){
   const r=bin.charCodeAt(o+i*3),g=bin.charCodeAt(o+i*3+1),b=bin.charCodeAt(o+i*3+2);
   if(r+g+b>=12)a[i]='rgb('+r+','+g+','+b+')';
  }
  out.push(a);
 }
 return out;
}
function draw(arr){
 arr=arr||px;
 ctx.fillStyle='#000';ctx.fillRect(0,0,cv.width,cv.height);
 for(let y=0;y<H;y++)for(let x=0;x<W;x++){
  const c=arr[y*W+x];
  if(c){ctx.fillStyle=c;ctx.fillRect(x*S,y*S,S,S);}
 }
 ctx.strokeStyle='#222';ctx.lineWidth=1;ctx.beginPath();
 for(let x=0;x<=W;x++){ctx.moveTo(x*S+.5,0);ctx.lineTo(x*S+.5,H*S);}
 for(let y=0;y<=H;y++){ctx.moveTo(0,y*S+.5);ctx.lineTo(W*S,y*S+.5);}
 ctx.stroke();
}
function thumbs(){
 const box=$('frames');box.innerHTML='';
 frames.forEach((f,i)=>{
  const c=document.createElement('canvas');c.width=W*2;c.height=H*2;
  const x=c.getContext('2d');x.fillStyle='#000';x.fillRect(0,0,c.width,c.height);
  f.forEach((col,k)=>{if(col){x.fillStyle=col;x.fillRect((k%W)*2,Math.floor(k/W)*2,2,2);}});
  c.className='th'+(i===cur?' cur':'');
  c.onclick=()=>select(i);
  box.appendChild(c);
 });
 $('fcount').textContent='Frame '+(cur+1)+' / '+frames.length;
}
function select(i){cur=i;px=frames[i];draw();thumbs();}
function stopPlay(){if(timer){clearInterval(timer);timer=null;$('play').textContent='Play preview';draw();}}
function cell(e){
 const r=cv.getBoundingClientRect();
 const x=Math.floor((e.clientX-r.left)/r.width*W),y=Math.floor((e.clientY-r.top)/r.height*H);
 return (x<0||y<0||x>=W||y>=H)?null:[x,y];
}
function flood(x,y,to){
 const from=px[y*W+x];if(from===to)return;
 const st=[[x,y]];
 while(st.length){
  const [a,b]=st.pop();
  if(a<0||b<0||a>=W||b>=H||px[b*W+a]!==from)continue;
  px[b*W+a]=to;st.push([a+1,b],[a-1,b],[a,b+1],[a,b-1]);
 }
}
function apply(e){
 if(timer)return;
 const c=cell(e);if(!c)return;const [x,y]=c,i=y*W+x;
 if(tool==='pen')px[i]=$('color').value;
 else if(tool==='erase')px[i]=null;
 else if(tool==='fill'&&e.type==='mousedown')flood(x,y,$('color').value);
 else if(tool==='pick'&&e.type==='mousedown'&&px[i]){$('color').value=px[i];}
 draw();
}
cv.addEventListener('mousedown',e=>{down=true;apply(e)});
window.addEventListener('mouseup',()=>{if(down){down=false;thumbs();}});
cv.addEventListener('mousemove',e=>{if(down&&(tool==='pen'||tool==='erase'))apply(e)});
['pen','erase','fill','pick'].forEach(t=>$('t-'+t).onclick=()=>{
 tool=t;['pen','erase','fill','pick'].forEach(k=>$('t-'+k).classList.toggle('on',k===t));sfx('tick');
});
['#ff0000','#ff8000','#ffff00','#00ff00','#00ffff','#0000ff','#ff00ff','#ffffff'].forEach(c=>{
 const b=document.createElement('button');b.className='sw';b.style.background=c;b.setAttribute('aria-label','Color '+c);
 b.onclick=()=>$('color').value=c;$('palette').appendChild(b);
});
$('clear').onclick=()=>{stopPlay();px.fill(null);draw();thumbs()};
$('f-add').onclick=()=>{stopPlay();frames.splice(cur+1,0,blank());select(cur+1)};
$('f-dup').onclick=()=>{stopPlay();frames.splice(cur+1,0,frames[cur].slice());select(cur+1)};
$('f-del').onclick=()=>{stopPlay();if(frames.length===1){px.fill(null);draw();thumbs();return;}
 frames.splice(cur,1);select(Math.min(cur,frames.length-1))};
$('f-left').onclick=()=>{stopPlay();if(cur>0){[frames[cur-1],frames[cur]]=[frames[cur],frames[cur-1]];select(cur-1)}};
$('f-right').onclick=()=>{stopPlay();if(cur<frames.length-1){[frames[cur+1],frames[cur]]=[frames[cur],frames[cur+1]];select(cur+1)}};
$('play').onclick=()=>{
 if(timer){stopPlay();return;}
 let i=0;$('play').textContent='Stop preview';
 timer=setInterval(()=>{draw(frames[i%frames.length]);i++;},Math.max(20,+$('delay').value));
};

/* ======================= networking helpers ======================= */
function png(arr){
 const t=document.createElement('canvas');t.width=W;t.height=H;
 const c=t.getContext('2d');c.fillStyle='#000';c.fillRect(0,0,W,H);
 for(let i=0;i<W*H;i++)if(arr[i]){c.fillStyle=arr[i];c.fillRect(i%W,Math.floor(i/W),1,1);}
 return t.toDataURL('image/png');
}
async function post(path,body){
 const r=await fetch(path,{method:'POST',body:JSON.stringify(body)});
 return r.json();
}
function readFile(f){return new Promise(res=>{const r=new FileReader();r.onload=()=>res(r.result);r.readAsDataURL(f);});}
function addr(){
 const a=$('addr').value.trim()||$('devs').value;
 if(!a){status('Pick a device or type its address first. Scan on the HOME tab.');sfx('err');return null;}
 return a;
}
function done(r,msg){
 status(r.error?'Error: '+r.error:msg);
 if(r.error){setLink('err');sfx('err');}
 else{setLink('ok');sfx('ok');loadCurrent();}
}

/* ======================= converter ======================= */
const CTL=[
 ['zoom','Zoom',0.2,8,0.05,1.0],
 ['fx','Pan X %',0,100,1,50],
 ['fy','Pan Y %',0,100,1,50],
 ['brightness','Brightness',0.5,1.5,0.05,1.0],
 ['contrast','Contrast',0.5,2,0.05,1.15],
 ['saturation','Saturation',0,2.5,0.05,1.3],
 ['gamma','Gamma',0.5,2,0.05,1.0],
 ['sharpen','Sharpness',0,3,0.1,1.5],
];
const ctl=$('ctl');
function setCtl(k,v){const el=$('c-'+k);v=Math.min(+el.max,Math.max(+el.min,v));
 el.value=v;$('v-'+k).textContent=(+el.value).toFixed(k==='fx'||k==='fy'?0:2);}
CTL.slice().reverse().forEach(([k,name,mn,mx,st,df])=>{
 const l=document.createElement('label');
 l.innerHTML='<span class="n">'+name+'</span><input type="range" id="c-'+k+'" min="'+mn+'" max="'+mx+
  '" step="'+st+'" value="'+df+'"><span class="v" id="v-'+k+'"></span>';
 ctl.insertBefore(l,ctl.firstChild);
 l.querySelector('input').oninput=e=>{setCtl(k,+e.target.value);refresh();};
 setCtl(k,df);
});
['fit','resample','colors','dither'].forEach(id=>$(id).onchange=refresh);
$('reset').onclick=()=>{
 CTL.forEach(c=>setCtl(c[0],c[5]));
 $('fit').value='contain';$('resample').value='smooth';$('colors').value='0';$('dither').checked=false;
 refresh();
};
function zoomBy(f){setCtl('zoom',+$('c-zoom').value*f);refresh();}
$('zin').onclick=()=>zoomBy(1.25);
$('zout').onclick=()=>zoomBy(0.8);
function opts(){
 const o={fit:$('fit').value,resample:$('resample').value,colors:+$('colors').value,dither:$('dither').checked};
 CTL.forEach(c=>o[c[0]]=+$('c-'+c[0]).value);
 return o;
}
let srcLoaded=false,pvFrames=[],pvDelays=[],pvTimer=null,pvI=0,geom=null,busy=false,again=false;
function startPv(){
 clearTimeout(pvTimer);
 const step=()=>{
  if(!pvFrames.length)return;
  pvI%=pvFrames.length;
  drawGrid(pc,pvFrames[pvI],12,true);const d=pvDelays[pvI];pvI++;
  if(pvFrames.length>1)pvTimer=setTimeout(step,d);
 };
 step();
}
async function refresh(){
 if(!srcLoaded)return;
 if(busy){again=true;return;}
 busy=true;
 do{
  again=false;
  const r=await post('/preview',{opts:opts()});
  if(r.error){status('Error: '+r.error);break;}
  pvFrames=decodeRaw(r.raw,r.n);pvDelays=r.delays;geom=r.geom;
  startPv();
 }while(again);
 busy=false;
}
drawGrid(pc,blank(),12,true);
pvEl.addEventListener('wheel',e=>{
 if(!srcLoaded)return;
 e.preventDefault();
 zoomBy(Math.pow(1.0015,-e.deltaY));
},{passive:false});
let drag=null;
pvEl.addEventListener('mousedown',e=>{
 if(!srcLoaded)return;
 drag={x:e.clientX,y:e.clientY,fx:+$('c-fx').value,fy:+$('c-fy').value};
 pvEl.classList.add('drag');e.preventDefault();
});
window.addEventListener('mousemove',e=>{
 if(!drag||!geom)return;
 const r=pvEl.getBoundingClientRect(),[iw,ih,vw,vh]=geom;
 const dx=(e.clientX-drag.x)/r.width*vw,dy=(e.clientY-drag.y)/r.height*vh;
 if(Math.abs(iw-vw)>0.5)setCtl('fx',drag.fx-dx/(iw-vw)*100);
 if(Math.abs(ih-vh)>0.5)setCtl('fy',drag.fy-dy/(ih-vh)*100);
 refresh();
});
window.addEventListener('mouseup',()=>{drag=null;pvEl.classList.remove('drag');});
$('src').onchange=async e=>{
 const f=e.target.files[0];if(!f)return;
 status('Loading '+f.name+'...');srcLoaded=false;
 const r=await post('/load',{data:await readFile(f)});
 if(r.error){status('Error: '+r.error);return;}
 srcLoaded=true;pvI=0;
 status('Loaded '+f.name+' ('+r.frames+' frame(s)). Tweak it, then press Send.');
 refresh();
};
$('csend').onclick=async()=>{
 if(!srcLoaded){status('Choose an image or GIF first.');sfx('err');return;}
 const a=addr();if(!a)return;
 status('Sending to strip (the first connection can take a few seconds)...');
 const r=await post('/file',{addr:a,opts:opts()});
 done(r,'Sent! ('+r.frames+' frame(s))');
};
$('cedit').onclick=()=>{
 if(!pvFrames.length){status('Choose an image or GIF first.');sfx('err');return;}
 stopPlay();frames=pvFrames.map(f=>f.slice());$('delay').value=pvDelays[0];select(0);goTab('draw',true);
 status('Loaded '+frames.length+' frame(s) into the pixel editor.');
};

/* ======================= now showing + library ======================= */
let curItem=null,nowFrames=[],nowDelays=[],nowTimer=null,nowI=0;
function startNow(){
 clearTimeout(nowTimer);nowI=0;
 const step=()=>{
  if(!nowFrames.length)return;
  nowI%=nowFrames.length;
  drawGrid(nctx,nowFrames[nowI],8,true);const d=nowDelays[nowI];nowI++;
  if(nowFrames.length>1)nowTimer=setTimeout(step,d);
 };
 step();
}
function describe(it){
 if(it.kind==='text')return 'Text: "'+it.text+'" (animation '+it.animation+', speed '+it.speed+')';
 return it.kind==='anim'?'Animation, '+it.n+' frames':'Still image';
}
function renderNow(){
 clearTimeout(nowTimer);
 const has=!!curItem,isText=has&&curItem.kind==='text';
 $('nowcv').style.display=(has&&!isText)?'block':'none';
 ['nsave','nresend','nedit'].forEach(id=>$(id).disabled=!has);
 if(!has){$('nowtxt').textContent='Nothing sent yet from this tool.';return;}
 $('nowtxt').textContent=(curItem.name?'"'+curItem.name+'": ':'')+describe(curItem)+(curItem.id?' (in library)':' (not saved)');
 if(!isText){nowFrames=decodeRaw(curItem.raw,curItem.n);nowDelays=curItem.delays;startNow();}
}
async function loadCurrent(){
 const r=await post('/current',{});
 curItem=r.item||null;renderNow();
}
function editItem(it){
 stopPlay();
 if(it.kind==='text'){
  $('text').value=it.text;$('tcolor').value=it.color;$('anim').value=String(it.animation);$('speed').value=it.speed;
  goTab('text',true);status('Text loaded into the text box.');return;
 }
 frames=decodeRaw(it.raw,it.n);$('delay').value=it.delays[0];select(0);goTab('draw',true);
 status('Loaded '+it.n+' frame(s) into the pixel editor.');
}
async function loadLib(){
 const r=await post('/lib_list',{});
 const box=$('lib');box.innerHTML='';
 if(r.error){box.textContent='Error: '+r.error;return;}
 if(!r.items.length){box.textContent='Nothing saved yet. Use a Save button to keep a design.';return;}
 r.items.forEach(it=>{
  const d=document.createElement('div');d.className='card';
  let top;
  if(it.kind==='text'){
   top=document.createElement('div');top.className='txt';top.textContent=it.text;top.style.color=it.color;
  }else{
   top=document.createElement('canvas');top.width=W*3;top.height=H*3;
   drawGrid(top.getContext('2d'),decodeRaw(it.thumb,1)[0],3,false);
  }
  const nm=document.createElement('div');nm.className='nm';nm.textContent=it.name;
  const meta=document.createElement('div');meta.className='meta';
  meta.textContent=(it.kind==='text'?'Text':it.kind==='anim'?'Animation, '+it.n+' frames':'Image')+' - '+new Date(it.created*1000).toLocaleDateString();
  const btns=document.createElement('div');btns.className='btns';
  const mk=(label,fn,cls)=>{const b=document.createElement('button');b.textContent=label;if(cls)b.className=cls;b.onclick=fn;btns.appendChild(b);};
  mk('Send',async()=>{
   const a=addr();if(!a)return;status('Sending "'+it.name+'"...');
   done(await post('/lib_send',{addr:a,id:it.id}),'Sent "'+it.name+'"!');
  },'go');
  mk('Edit',async()=>{
   const g=await post('/lib_get',{id:it.id});
   if(g.error){status('Error: '+g.error);return;}
   editItem(g.item);
  });
  mk('Rename',async()=>{
   const n=await ask('New name',it.name);if(n===null)return;
   const g=await post('/lib_rename',{id:it.id,name:n});
   if(g.error){status('Error: '+g.error);return;}
   loadLib();loadCurrent();
  });
  mk('Delete',async()=>{
   if(!await ask('Delete "'+it.name+'" from the library?',null,true))return;
   const g=await post('/lib_delete',{id:it.id});
   if(g.error){status('Error: '+g.error);return;}
   status('Deleted.');loadLib();loadCurrent();
  });
  d.append(top,nm,meta,btns);box.appendChild(d);
 });
}
async function saveLib(body,def){
 const name=await ask('Name this design',def||'');
 if(name===null)return;
 const r=await post('/lib_save',Object.assign({name:name.trim()},body));
 if(r.error){status('Error: '+r.error);sfx('err');return;}
 sfx('ok');
 status(r.already?'That one is already in your library.':'Saved to library'+(name.trim()?': '+name.trim():'.'));
 loadLib();loadCurrent();
}
$('csave').onclick=()=>{
 if(!srcLoaded){status('Choose an image or GIF first.');sfx('err');return;}
 saveLib({source:'converter',opts:opts()},'Converted image');
};
$('fsave').onclick=()=>saveLib({source:'editor',frames:frames.map(png),delay:+$('delay').value},'My drawing');
$('tsave').onclick=()=>saveLib({source:'text',text:$('text').value,color:$('tcolor').value,
 animation:$('anim').value,speed:$('speed').value},$('text').value.slice(0,24));
$('nsave').onclick=()=>saveLib({source:'current'},curItem&&curItem.name||'');
$('nresend').onclick=async()=>{
 const a=addr();if(!a)return;status('Resending...');
 done(await post('/current_send',{addr:a}),'Sent!');
};
$('nedit').onclick=()=>{if(curItem)editItem(curItem);};

/* ======================= device / send ======================= */
$('scan').onclick=async()=>{
 status('Scanning for 6 seconds...');
 const r=await post('/scan',{});
 if(r.error){status('Scan failed: '+r.error);setLink('err');sfx('err');return;}
 $('devs').innerHTML='<option value="">(choose)</option>'+r.devices.map(
  d=>'<option value="'+d.address+'">'+d.name+' ['+d.address+']</option>').join('');
 status('Found '+r.devices.length+' named devices. The strip is usually called LED_BLE_...');sfx('ok');
};
$('devs').onchange=()=>{$('addr').value=$('devs').value};
$('send').onclick=async()=>{
 const a=addr();if(!a)return;status('Sending frame...');
 done(await post('/image',{addr:a,png:png(px)}),'Sent!');
};
$('sendgif').onclick=async()=>{
 const a=addr();if(!a)return;stopPlay();
 status('Sending '+frames.length+' frame(s). This can take a while...');
 done(await post('/gif',{addr:a,frames:frames.map(png),delay:+$('delay').value}),'Animation sent!');
};
$('text').addEventListener('keydown',e=>{if(e.key==='Enter')$('sendtext').click()});
$('sendtext').onclick=async()=>{
 const a=addr();if(!a)return;status('Sending text...');
 done(await post('/text',{addr:a,text:$('text').value,color:$('tcolor').value,
  animation:$('anim').value,speed:$('speed').value}),'Sent!');
};
$('disc').onclick=async()=>{await post('/disconnect',{});setLink('');status('Disconnected.')};

/* ======================= start up ======================= */
regPip($('hudpip'),'idle',true);
regPip($('msgpip'),'idle',true);
regPip($('homepip'),'idle',true);
regPip($('logopip'),'idle',false);
regPip($('bootpip'),'still',false);
regPip($('titlepip'),'idle',false);
regPip($('loadpip'),'walk',false);
applyTheme(settings.theme);
drawStar();
renderMenu();renderThemes();rotateSay();setInterval(rotateSay,9000);
select(0);fitConsole();
renderNow();
runIntro();

</script></body></html>
"""

if __name__ == "__main__":
    load_current()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"iPixel Studio running at http://localhost:{PORT}  (Ctrl+C to stop)")
    print(f"Saved designs folder: {LIB}")
    webbrowser.open(f"http://localhost:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        drop_client()
