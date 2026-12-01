# iPixel Advance

A Game Boy Advance-style web console for a **64x16 iPixel Color LED strip** — pixel editor, GIF maker, image converter and design library, all in one Python file.

## Setup

Windows, Python 3.10+:

```
pip install -r requirements.txt
```

## Run

```
python ipixel_studio.py
```

It opens http://localhost:8765 in your browser.

- Close the iPixel Color phone app first — the strip accepts only one Bluetooth connection.
- Saved designs are stored in an `ipixel_library` folder next to the script (not tracked in git).
