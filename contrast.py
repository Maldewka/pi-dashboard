#!/usr/bin/env python3
"""WCAG 2.x contrast helpers for seasonal theme palettes (stdlib only)."""

from __future__ import annotations

import re

RGBA = tuple[float, float, float, float]

_HEX = re.compile(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_RGB = re.compile(r"^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*(?:,\s*([\d.]+)\s*)?\)$")


def parse_color(value: str) -> RGBA:
    v = str(value).strip()
    m = _HEX.match(v)
    if m:
        h = m.group(1)
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        a = int(h[6:8], 16) / 255 if len(h) == 8 else 1.0
        return (r, g, b, a)
    m = _RGB.match(v)
    if m:
        r, g, b = (float(m.group(i)) for i in (1, 2, 3))
        a = float(m.group(4)) if m.group(4) is not None else 1.0
        return (r, g, b, a)
    raise ValueError(f"unsupported color: {value!r}")


def over(top: RGBA, bottom: RGBA) -> RGBA:
    """Composite ``top`` (may be translucent) over an opaque ``bottom``."""
    a = top[3]
    return tuple(top[i] * a + bottom[i] * (1 - a) for i in range(3)) + (1.0,)  # type: ignore[return-value]


def relative_luminance(c: RGBA) -> float:
    def lin(v: float) -> float:
        v = v / 255.0
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = lin(c[0]), lin(c[1]), lin(c[2])
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(fg: str | RGBA, bg: str | RGBA) -> float:
    f = parse_color(fg) if isinstance(fg, str) else fg
    b = parse_color(bg) if isinstance(bg, str) else bg
    if b[3] < 1:
        raise ValueError("background must be opaque")
    if f[3] < 1:
        f = over(f, b)
    l1, l2 = relative_luminance(f), relative_luminance(b)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)
