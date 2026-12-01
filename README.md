<div align="center">

# 🎮 iPixel Advance

**The desktop app the iPixel Color LED strip never had.**

Design pixel art, build GIF animations, convert photos and send scrolling text to your **64×16 iPixel Color LED strip** from your PC, using a retro handheld-console interface.

![Python](https://img.shields.io/badge/python-3.10%2B-blue?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/platform-Windows-0078D6?logo=windows&logoColor=white)
![Bluetooth LE](https://img.shields.io/badge/Bluetooth-LE-0082FC?logo=bluetooth&logoColor=white)
![Single file](https://img.shields.io/badge/single%20file-no%20build%20step-brightgreen)
![License: MIT](https://img.shields.io/badge/license-MIT-yellow)

</div>

---

## Why this exists

iPixel Color LED strips officially work with **only a phone app**. There's no official Windows, macOS or Linux app, so you can't:

- design on a large screen with a mouse,
- drag in images and GIFs straight from your computer,
- or keep a library of your designs on disk.

**iPixel Advance fills that gap.** It's a single Python script. It talks to the strip over Bluetooth Low Energy and runs a full editor in your browser at `http://localhost:8765`. You don't need an account, a cloud service or a phone.

## ✨ Features

### 🖼️ Photo and GIF converter
- Load **any image or animated GIF** (PNG, JPG, GIF, WebP and more) and convert it to the strip's 64×16 resolution.
- **Live LED preview** with round pixels, so you see what the strip will show.
- **Zoom and pan**: scroll over the preview to zoom, drag it to frame the part you want.
- **Fit modes**: *Whole image*, *Fill strip (crop)* or *Stretch*.
- **Scaling**: *Smooth* for photos, *Pixelated* for pixel art.
- **Color reduction**: full color or a 64, 32, 16 or 8-color palette, with optional **dithering**.
- Send it to the strip, save it to the library, or load it into the pixel editor to touch it up.

### ✏️ Pixel editor and animation maker
- Draw at full 64×16 resolution with **Pen, Eraser, Fill (bucket) and Color picker** tools.
- Color picker plus a quick palette.
- **Frame-by-frame animation**: add blank frames, duplicate, delete and reorder frames.
- Set the **frame time** (20 to 5000 ms) and **play a preview** before sending.
- Send **only the current frame** or the **whole animation**.

### 🔤 Scrolling text
- Type any message and pick its **color**.
- Choose from **8 animation modes** (static, scroll left and more) and set the **speed** (1 to 100).

### 💾 Design library
- Save anything (photos, drawings, animations, text) to a local `ipixel_library/` folder as plain JSON.
- Browse your saves as **thumbnails**, then **send, rename or delete** them.
- **Now Showing** remembers the last thing you sent, even after a restart, so you can **resend**, **edit** or **save** it in one click.

### 📡 Bluetooth device management
- **Scan** for nearby strips, which appear first in the list, or type a MAC address by hand.
- Keeps one connection open and lets you **disconnect** with one button.

### 🕹️ Retro console interface
- The whole app looks like a **handheld game console**, with a D-pad, A/B buttons, L/R shoulders, START and SELECT.
- **8 color themes**: Indigo, Emerald, Phantom, Classic (the original green-screen look), Glacier, Sakura, TV Gold and Atomic.
- **Chiptune sound effects**, made live with the Web Audio API.
- An animated boot intro, a pixel mascot that reacts to what you do, and settings that are remembered between sessions.
- Respects the system's **reduced-motion** setting.

## 🚀 Getting started

### Requirements
- A **64×16 iPixel Color** LED strip
- A PC with **Bluetooth LE** (built-in or a USB dongle)
- **Python 3.10+**
- Tested on **Windows**. It uses [`bleak`](https://github.com/hbldh/bleak), which also supports macOS and Linux, so it may work there too.

### Install

```bash
git clone https://github.com/AlexPaisDev/ipixel.git
cd ipixel
pip install -r requirements.txt
```

### Run

```bash
python ipixel_studio.py
```

Your browser opens at **http://localhost:8765**. Then:

1. **Close the iPixel Color phone app** (or turn off Bluetooth on your phone). The strip accepts only one connection at a time.
2. On the **HOME** tab, press **Scan Bluetooth** and pick your strip. Its name usually starts with `LED`.
3. Open **PHOTO**, **DRAW** or **TEXT**, make something and press **Send**.

## 🎛️ Controls

You can click everything with the mouse, or drive the app like a console from the keyboard:

| Key | Console button | Action |
|---|---|---|
| ← / → | D-pad | Switch tab |
| ↑ / ↓ | D-pad | Move through the menu, or scroll the page |
| `Q` / `W` | L / R | Previous / next tab |
| `X` | A | Main action on the current tab |
| `Z` / `Esc` | B | Go back to HOME |
| `Enter` | START | Open settings |
| `Backspace` | SELECT | Turn sound on or off |

## 💡 Tips
- Keep animations **under about 40 frames**. Long GIFs may not fit in the strip's memory.
- Use *Pixelated* scaling and a small color palette for crisp pixel art. Use *Smooth* with dithering for photos.
- The strip can't report what it's showing, so changes you make from the phone app don't appear under *Now Showing*.

## 🧩 How it works

```
Browser UI (HTML/JS, served from the script)
        │  HTTP on 127.0.0.1:8765
        ▼
ipixel_studio.py ── Pillow: resize, crop, quantize, dither, build GIFs
        │
        ▼  pypixelcolor + bleak
iPixel Color LED strip (Bluetooth LE)
```

- **One file and no build step.** The web UI is embedded in the Python script.
- The server listens **only on localhost**, so nothing leaves your machine except Bluetooth commands to your strip.
- Built on [`pypixelcolor`](https://pypi.org/project/pypixelcolor/) for the strip's protocol, [`bleak`](https://github.com/hbldh/bleak) for Bluetooth and [Pillow](https://python-pillow.org/) for image processing.

## 🛠️ Troubleshooting

| Problem | Fix |
|---|---|
| Strip doesn't appear in the scan | Close the phone app, turn the strip off and on, and make sure your PC's Bluetooth is on. |
| Connected but sending fails | Press **Disconnect** and send again. Another device may have taken the connection. |
| Animation is cut off or doesn't play | Use fewer frames or a smaller color palette. |
| Port 8765 is already in use | Change `PORT` at the top of `ipixel_studio.py`. |

## 🤝 Contributing

Issues and pull requests are welcome, especially:
- testing on **macOS and Linux**,
- support for **other iPixel strip sizes**,
- new themes and editor tools.

## ⚠️ Disclaimer

This is an independent community project. It isn't affiliated with or endorsed by the makers of iPixel Color devices or their app.

## 📄 License

[MIT](LICENSE). Free to use, modify and share.
