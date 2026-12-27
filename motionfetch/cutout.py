"""Cut the background out of a frame and leave the content whole.

Keying by color alone hollows out a white character drawn on white. Here the
background is only what can be reached from the border of the picture, so the
same color inside a closed shape stays:

    1. the background color is the one that fills most of the border
    2. flood in from the border over that color; small breaks in an outline
       do not let it through
    3. drop the specks left floating, and turn the blended pixels along the
       edge into real transparency, or they would show as a halo

It needs a plain background. A photo or a detailed scene has no color to
follow, and is left alone.
"""

import numpy as np
from PIL import Image

MAX_DIST = 441.7      # black to white
MIN_BORDER = 0.35     # share of the border a color needs to be "the" background
SPECK = 0.00015       # of the picture; anything smaller left alone is noise


def _border(a):
    """The outline of the picture, clockwise from the top left corner."""
    return np.concatenate(
        (a[0], a[1:, -1], a[-1, -2::-1], a[-2:0:-1, 0])
    )


def _distance(arr, rgb):
    diff = arr.astype(np.float32) - np.asarray(rgb, np.float32)
    return np.sqrt((diff * diff).sum(axis=-1))


def find_background(arr, tol):
    """-> the color that fills most of the border, or None if none does."""
    edge = _border(arr).reshape(-1, 3)
    bins = (edge >> 4).astype(np.int32)
    bins = bins[:, 0] << 8 | bins[:, 1] << 4 | bins[:, 2]
    top = np.bincount(bins).argmax()
    rgb = np.median(edge[bins == top], axis=0)
    near = _distance(edge, rgb) <= tol
    if near.mean() < MIN_BORDER:
        return None
    return tuple(int(v) for v in np.median(edge[near], axis=0))


def _regions(mask):
    """-> (region number of every pixel, how many regions + 1). 0 = outside
    the mask. Works on runs of pixels along the rows, not on single pixels:
    a frame has a few thousand of them, so this takes milliseconds."""
    first = mask.copy()
    first[:, 1:] &= ~mask[:, :-1]
    runs = np.cumsum(first.ravel(), dtype=np.int32).reshape(mask.shape)
    n = int(runs[-1, -1]) + 1
    runs[~mask] = 0
    # which runs touch the one below, each pair once
    touch = mask[:-1] & mask[1:]
    once = touch.copy()
    once[:, 1:] &= ~(touch[:, :-1] & ~first[:-1, 1:] & ~first[1:, 1:])
    a, b = runs[:-1][once], runs[1:][once]
    root = np.arange(n, dtype=np.int32)
    while True:
        ra, rb = root[a], root[b]
        if np.array_equal(ra, rb):
            break
        np.minimum.at(root, np.maximum(ra, rb), np.minimum(ra, rb))
        while True:
            up = root[root]
            if np.array_equal(up, root):
                break
            root = up
    return root[runs], n


def _spread(a, by):
    """Every pixel takes the largest value within `by` pixels (a square)."""
    for _ in range(by):
        b = a.copy()
        np.maximum(b[1:], a[:-1], out=b[1:])
        np.maximum(b[:-1], a[1:], out=b[:-1])
        a = b.copy()
        np.maximum(a[:, 1:], b[:, :-1], out=a[:, 1:])
        np.maximum(a[:, :-1], b[:, 1:], out=a[:, :-1])
    return a


def _drop_specks(mask):
    ids, n = _regions(mask)
    small = np.bincount(ids.ravel(), minlength=n) < max(4, SPECK * mask.size)
    return mask & ~small[ids]


def _seeds(mask):
    """Where the flood may enter: stretches of the border that hold a corner
    or are long. A neck that runs out of the picture is neither, and going
    in through it would empty the head."""
    h, w = mask.shape
    edge = _border(mask)
    n = len(edge)
    keep = np.zeros(n, bool)
    if edge.all():
        keep[:] = True
    else:
        corners = {0, w - 1, w + h - 2, 2 * w + h - 3}
        shift = int(np.flatnonzero(~edge)[0])  # start outside of any stretch
        ring = np.roll(edge, -shift).astype(np.int8)
        step = np.diff(np.concatenate(([0], ring, [0])))
        for a, b in zip(np.flatnonzero(step == 1), np.flatnonzero(step == -1)):
            where = (np.arange(a, b) + shift) % n
            if b - a >= 0.1 * n or corners & set(where.tolist()):
                keep[where] = True
    seeds = np.zeros_like(mask)
    seeds[0] = keep[:w]
    seeds[1:, -1] = keep[w:w + h - 1]
    seeds[-1, -2::-1] = keep[w + h - 1:2 * w + h - 2]
    seeds[-2:0:-1, 0] = keep[2 * w + h - 2:]
    return seeds


def _outside(near):
    """The part of the background color that surrounds the content."""
    gap = max(1, min(near.shape) // 160)
    # a dotted or grainy background is still background
    near = ~_drop_specks(~near)
    # shrink the way through, so a break in a line up to 2 x gap wide is shut
    way = ~_spread(~near, gap)
    ids, n = _regions(way)
    reached = np.zeros(n, bool)
    reached[ids[_seeds(near) & way]] = True
    reached[0] = False
    out = reached[ids]
    # and back to full size, without crossing a line
    for _ in range(gap + 1):
        out = _spread(out, 1) & near
    # corners too tight for the way through leave a crumb of background
    ids, n = _regions(near & ~out)
    tiny = np.bincount(ids.ravel(), minlength=n) <= (2 * gap + 1) ** 2
    beside = np.zeros(n, bool)
    beside[ids[_spread(out, 2)]] = True
    crumb = tiny & beside
    crumb[0] = False
    return out | crumb[ids]


def cut(arr, rgb, tol, inside=False):
    """arr (h, w, 3) uint8 -> RGBA uint8 without the background."""
    dist = _distance(arr, rgb)
    near = dist <= tol
    gone = near if inside else _outside(near)
    content = _drop_specks(~gone)

    # Along the edge a pixel is part content, part background. The strongest
    # color next to it is taken as the content, which gives the share.
    band = content & _spread(~content, 2)
    full = _spread(dist, 2)
    share = np.where(band, dist / np.maximum(full, 1), 1.0).clip(0, 1)
    # the background's own color, seen from inside, is content after all
    share = np.where(band & near, 1.0, share)
    bg = np.asarray(rgb, np.float32)
    clean = bg + (arr - bg) / np.maximum(share, 0.05)[..., None]
    rgba = np.dstack((
        np.where(content[..., None], clean, 0).clip(0, 255),
        np.where(content, share * 255, 0),
    ))
    return rgba.round().astype(np.uint8)


class Cutout:
    """Cuts frame after frame. With no color given it finds the background by
    itself, and looks again only when it has changed."""

    def __init__(self, rgb=None, tolerance=15, inside=False):
        self.fixed = rgb is not None
        self.rgb = rgb
        self.tol = MAX_DIST * float(tolerance) / 100
        self.inside = inside
        self.found = False  # did any frame have a background to remove?

    def __call__(self, arr):
        """-> RGBA picture, or None when the frame has no plain background."""
        if not self.fixed:
            edge = _border(arr)
            if self.rgb is None or \
                    (_distance(edge, self.rgb) <= self.tol).mean() < 0.25:
                self.rgb = find_background(arr, self.tol) or self.rgb
        if self.rgb is None:
            return None
        self.found = True
        return Image.fromarray(cut(arr, self.rgb, self.tol, self.inside),
                               "RGBA")
