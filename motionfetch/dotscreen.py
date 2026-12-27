"""The "dot-screen" style: a video on a small screen whose pixels are round
dots. Every dot of the grid is always there; the video decides which ones
light up, in what color and how bright, and the rest stay faintly visible.

Two numbers describe that screen, like any other:

    resolution  how many dots it has across
    ppi         dots per inch: how small they are. High = many tiny dots
                packed together, low = big ones. The size on the terminal is
                resolution / ppi, so the same picture gets smaller as the
                density goes up.

`unlit` says whether the dots that are off are drawn at all. Without them there is
no rectangle, only whatever lights up.

What the library stores is only the grid: a PNG per frame with one pixel per
dot (rgb = the color of the dot, alpha = how lit it is). The dots themselves
are drawn when the animation is shown, at the pixel size of that terminal, so
they are round and sharp in any font size, and the ppi of a stored animation
can change without converting it again.

numpy and Pillow are imported where they are used: greet.py needs the layout
on its hot path, and that is plain arithmetic.
"""

import functools
import io

MODE = "dot-screen"

INCH = 96          # screen pixels per inch, the usual desktop convention
RESOLUTION = (16, 320, 96)   # min, max, default
PPI = (4, 48, 24)
MIN_PITCH = 2      # below this there is no gap left between two dots
MAX_WIDTH = 2560   # px; a big grid of big dots stops growing here

UNLIT = 0.13       # opacity of a dot that is off
UNLIT_RGB = (190, 190, 190)
FLOOR = 0.06       # darker than this counts as off (video black is noisy)
CELL = (10, 20)    # px, when there is no terminal to ask


def pitch(meta):
    """Pixels from one dot to the next."""
    p = max(MIN_PITCH, round(INCH / max(meta["ppi"], 1)))
    return max(MIN_PITCH, min(p, MAX_WIDTH // meta["resolution"][0]))


def layout(meta, cw=0, ch=0, max_cols=None, max_rows=None):
    """meta with `width`/`height` (cells) and `pitch` for a terminal whose
    cells are cw x ch pixels. With a maximum, the dots shrink until the
    screen fits it (or cannot shrink any more)."""
    if not (cw and ch):
        cw, ch = CELL
    nx, ny = meta["resolution"]
    p = pitch(meta)
    while True:
        cols, rows = -(-nx * p // cw), -(-ny * p // ch)
        fits = (not max_cols or cols <= max_cols) and \
            (not max_rows or rows <= max_rows)
        if fits or p <= MIN_PITCH:
            return dict(meta, width=cols, height=rows, pitch=p)
        p -= 1


def build_meta(frames, fps, ppi, source, unlit=True):
    return layout({
        "mode": MODE, "style": "dot-screen", "fps": fps,
        "resolution": list(frames[0].size), "ppi": ppi, "unlit": unlit,
        "source": source,
    })


def to_grid(arr, keep, gamma, invert):
    """One video frame, already scaled to one pixel per dot -> RGBA image.

    Like a real LED, a dot has a hue and a brightness: the hue goes in rgb at
    full strength and the brightness in alpha, which over black is exactly the
    original color."""
    import numpy as np
    from PIL import Image

    rgb = arr.astype(np.float32) / 255.0
    value = rgb.max(axis=-1)
    hue = rgb / np.maximum(value, 1e-3)[..., None]
    # near black there is no hue to speak of, only noise: go to white
    sure = np.clip(value / 0.2, 0.0, 1.0)[..., None]
    hue = hue * sure + (1.0 - sure)

    lit = 1.0 - value if invert else value
    if gamma != 1.0:
        lit = lit ** gamma
    lit = np.where(lit < FLOOR, 0.0, lit)
    if keep is not None:
        lit = np.where(keep, lit, 0.0)
    rgba = np.dstack([hue, lit]) * 255.0
    return Image.fromarray(rgba.round().astype(np.uint8), "RGBA")


@functools.lru_cache(maxsize=8)
def _dot(p):
    """One dot in its p x p pixel cell, as opacity."""
    import numpy as np

    # at 2 px the dot sits on one whole pixel: centered it would smear
    # evenly over all four and the grid would disappear
    center, radius = (p / 4, 0.44 * p) if p <= 2 else (p / 2, 0.42 * p)
    s = 8
    at = (np.arange(p * s) + 0.5) / s - center
    inside = at[None, :] ** 2 + at[:, None] ** 2 <= radius ** 2
    return inside.reshape(p, s, p, s).mean(axis=(1, 3)).astype(np.float32)


def draw(grid, meta, cw=0, ch=0):
    """A stored frame (PIL image or PNG bytes) -> RGBA picture of the dots,
    exactly meta's width x height cells: `meta` must come from layout()."""
    import numpy as np
    from PIL import Image

    if not (cw and ch):
        cw, ch = CELL
    if isinstance(grid, (bytes, bytearray)):
        grid = Image.open(io.BytesIO(grid))
    a = np.asarray(grid.convert("RGBA"), np.float32)
    p, (ny, nx) = meta["pitch"], a.shape[:2]

    # the lit dot over the unlit one
    lit = a[..., 3:] / 255.0
    off = UNLIT * (1.0 - lit) * bool(meta.get("unlit", True))
    alpha = lit + off
    rgb = (a[..., :3] * lit + np.array(UNLIT_RGB, np.float32) * off) \
        / np.maximum(alpha, 1e-6)

    out = np.zeros((meta["height"] * ch, meta["width"] * cw, 4), np.uint8)
    y, x = (out.shape[0] - ny * p) // 2, (out.shape[1] - nx * p) // 2
    area = out[y:y + ny * p, x:x + nx * p]
    area[..., :3] = rgb.round().astype(np.uint8) \
        .repeat(p, axis=0).repeat(p, axis=1)
    area[..., 3] = (alpha.repeat(p, axis=0).repeat(p, axis=1)[..., 0]
                    * np.tile(_dot(p), (ny, nx)) * 255.0).round()
    return Image.fromarray(out, "RGBA")


def png(img):
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=1)
    return buf.getvalue()


def as_image(meta, frames, max_cols=None, max_rows=None):
    """A stored dot-screen -> the same thing as an "image" animation, drawn
    for the terminal we are in; what player.run_kitty_loop() plays."""
    from concurrent.futures import ThreadPoolExecutor

    from .greet import window_size

    cw, ch = window_size()[2:]
    meta = layout(meta, cw, ch, max_cols, max_rows)
    with ThreadPoolExecutor(4) as pool:  # numpy and zlib release the GIL
        pngs = list(pool.map(lambda f: png(draw(f, meta, cw, ch)), frames))
    return dict(meta, mode="image"), pngs
