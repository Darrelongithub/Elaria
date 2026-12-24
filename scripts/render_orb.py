#!/usr/bin/env python3
"""Film the console's real orb into small loops for the desktop overlay.

The engine (console/elaria-visualizer.js) is WebGL and would need a browser
engine running all day. This runs it once, off screen, on a clock of its own,
and saves one sheet of frames per mood in ui/quickshell/nus/orb/. Run it again
if the console's orb changes:  .venv/bin/python scripts/render_orb.py
"""
import asyncio
import base64
import io
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image

from assistant.browser import Browser

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "ui/quickshell/nus/orb"
SIZE, FRAMES, COLUMNS, BLEND = 152, 96, 12, 16          # 20 frames a second
SETUP = """(() => {
  let next = null, clock = 1000;
  window.requestAnimationFrame = (f) => { next = f; return 1; };
  window.cancelAnimationFrame = () => {};
  window.IntersectionObserver = window.ResizeObserver = undefined;
  let seed = 7; Math.random = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  document.body.innerHTML = '<div id=s style="width:456px;height:456px"></div>';
  const orb = Elaria.create(document.getElementById('s'), {fit: 2.15});
  let t = 0;
  const step = () => {
    clock += 25; t += .025;
    // Something like speech: syllables inside phrases.
    const l = Math.max(0, .5 + .3 * Math.sin(t * 17) + .25 * Math.sin(t * 7.3)) * (.6 + .4 * Math.sin(t * 1.9));
    const role = orb.getState() === 'listening' ? 'input' : 'output';
    orb.setLevels(role, {level: role === 'input' ? l * .45 : l * .85});
    const f = next; f(clock);
  };
  window.film = (state) => { orb.setState(state); for (let i = 0; i < 200; i++) step(); };
  window.shot = () => { step(); step(); return orb.canvas.toDataURL('image/png').slice(22); };
})()"""


def frame_for_a_desktop(a: np.ndarray) -> np.ndarray:
    """No square edge, and a soft dark glow behind so she reads over any window."""
    y, x = np.mgrid[0:SIZE, 0:SIZE]
    r = np.hypot(x - (SIZE - 1) / 2, y - (SIZE - 1) / 2) / (SIZE / 2)
    edge = np.clip((1 - r) / .24, 0, 1)
    edge = (edge * edge * (3 - 2 * edge))[..., None]
    behind = .78 * np.clip(1 - r / .82, 0, 1) ** .8
    a = a * edge
    # Premultiplied "over" a near-black violet.
    under = np.dstack([behind * .03, behind * .015, behind * .07, behind])
    return a + under * (1 - a[..., 3:])


async def main() -> None:
    three = next(p for p in ROOT.rglob("three.min.js") if "node_modules" not in p.parts and ".venv" not in p.parts)
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        chrome = Browser(Path(folder) / "p", headless=True,
                         extra=("--enable-unsafe-swiftshader", "--use-angle=gl-egl", "--ignore-gpu-blocklist"))
        await chrome.start()

        async def run(code: str):
            made = await chrome._ask("Runtime.evaluate", within=110, expression=code, returnByValue=True)
            if "exceptionDetails" in made:
                raise RuntimeError(str(made["exceptionDetails"])[:400])
            return made["result"].get("value")

        try:
            for code in (three.read_text(), (ROOT / "console/elaria-visualizer.js").read_text(), SETUP):
                await run(code + "\n;0")
            for mood in ("listening", "thinking", "speaking"):
                await run(f"film('{mood}')")
                shots = []
                for _ in range(FRAMES + BLEND):
                    image = Image.open(io.BytesIO(base64.b64decode(await run("shot()")))).convert("RGBA")
                    # Premultiplied, so soft edges shrink and fade without a dark rim.
                    a = np.asarray(image, np.float32) / 255
                    a = np.dstack([a[..., :3] * a[..., 3:], a[..., 3]])
                    n = a.shape[0] // SIZE
                    shots.append(frame_for_a_desktop(a.reshape(SIZE, n, SIZE, n, 4).mean((1, 3))))
                for i in range(BLEND):              # the end runs into the beginning
                    w = i / BLEND
                    shots[i] = shots[i] * w + shots[FRAMES + i] * (1 - w)
                sheet = np.zeros((FRAMES // COLUMNS * SIZE, COLUMNS * SIZE, 4), np.float32)
                for i in range(FRAMES):
                    y, x = divmod(i, COLUMNS)
                    sheet[y * SIZE:(y + 1) * SIZE, x * SIZE:(x + 1) * SIZE] = shots[i]
                alpha = sheet[..., 3:]
                sheet[..., :3] = np.where(alpha > 0, sheet[..., :3] / np.maximum(alpha, 1e-4), 0)
                Image.fromarray((sheet.clip(0, 1) * 255).round().astype(np.uint8), "RGBA").save(
                    OUT / f"{mood}.webp", quality=88, method=4)
                print(mood, (OUT / f"{mood}.webp").stat().st_size // 1024, "KB", flush=True)
        finally:
            await chrome.close()


asyncio.run(main())
