"""Human-like pointer path, click dwell, and wheel splitting helpers.

Aligned with Yukari-dsh-plugin ``host/browser/lib/human.js``: generates pure
event data (no I/O) so unit tests can inject a deterministic RNG.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Mapping
from typing import Any, Optional

Rng = Callable[[], float]


def _clamp(value: float, low: float, high: float) -> float:
    return min(high, max(low, value))


def _unit(rng: Rng) -> float:
    try:
        val = float(rng())
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(val):
        return 0.0
    return _clamp(val, 0.0, 1.0)


def _cubic(a: float, b: float, c: float, d: float, t: float) -> float:
    rest = 1.0 - t
    return (rest**3) * a + 3.0 * (rest**2) * t * b + 3.0 * rest * (t**2) * c + (t**3) * d


def _allocate(total: float, weights: list[float]) -> list[int]:
    """Split ``total`` into integers proportionally; the last slot absorbs rounding."""
    total_int = round(total)
    denom = sum(weights) or 1.0
    used = 0
    out: list[int] = []
    last = len(weights) - 1
    for idx, weight in enumerate(weights):
        if idx == last:
            out.append(total_int - used)
        else:
            part = round(total_int * weight / denom)
            used += part
            out.append(part)
    return out


def _micro_moves(
    target: dict[str, float],
    width: float,
    height: float,
    rng: Rng,
) -> list[dict[str, Any]]:
    count = 2 + int(_unit(rng) * 5)
    points: list[dict[str, Any]] = []
    for idx in range(count):
        is_last = idx == count - 1
        radius = 0.0 if is_last else 1.0 + _unit(rng) * 3.0
        angle = _unit(rng) * math.pi * 2.0
        points.append(
            {
                "x": target["x"] if is_last else _clamp(target["x"] + math.cos(angle) * radius, 0.0, width - 1.0),
                "y": target["y"] if is_last else _clamp(target["y"] + math.sin(angle) * radius, 0.0, height - 1.0),
                "delay": 8 + round(_unit(rng) * 16.0),
            }
        )
    return points


def pointer_path(
    start: Optional[Mapping[str, Any]],
    target: Mapping[str, Any],
    bounds: Optional[Mapping[str, Any]] = None,
    rng: Rng = random.random,
) -> list[dict[str, Any]]:
    """Build a smooth Bezier pointer path ending exactly on ``target``."""
    b = bounds or {}
    width = max(1.0, float(b.get("width") or 1.0))
    height = max(1.0, float(b.get("height") or 1.0))
    s = {
        "x": _clamp(float((start or {}).get("x") or 0.0), 0.0, width - 1.0),
        "y": _clamp(float((start or {}).get("y") or 0.0), 0.0, height - 1.0),
    }
    t_pt = {
        "x": _clamp(float(target.get("x") or 0.0), 0.0, width - 1.0),
        "y": _clamp(float(target.get("y") or 0.0), 0.0, height - 1.0),
    }
    dx = t_pt["x"] - s["x"]
    dy = t_pt["y"] - s["y"]
    distance = math.hypot(dx, dy)
    if distance < 2.0:
        return _micro_moves(t_pt, width, height, rng)

    dir_x = dx / distance
    dir_y = dy / distance
    can_overshoot = (
        distance > 80.0
        and 4.0 < t_pt["x"] < width - 5.0
        and 4.0 < t_pt["y"] < height - 5.0
    )
    overshoot = (1.0 + _unit(rng) * 3.0) if can_overshoot else 0.0
    aim = {"x": t_pt["x"] + dir_x * overshoot, "y": t_pt["y"] + dir_y * overshoot}

    steps = int(_clamp(round(distance / 28.0), 14.0, 40.0))
    bend = min(60.0, distance * (0.05 + _unit(rng) * 0.07)) * (-1.0 if _unit(rng) < 0.5 else 1.0)
    normal_x = -dir_y
    normal_y = dir_x
    c1 = {
        "x": s["x"] + (aim["x"] - s["x"]) * 0.3 + normal_x * bend,
        "y": s["y"] + (aim["y"] - s["y"]) * 0.3 + normal_y * bend,
    }
    c2 = {
        "x": s["x"] + (aim["x"] - s["x"]) * 0.7 - normal_x * bend * 0.6,
        "y": s["y"] + (aim["y"] - s["y"]) * 0.7 - normal_y * bend * 0.6,
    }

    raw_points: list[dict[str, float]] = []
    for idx in range(1, steps + 1):
        t = idx / steps
        eased = t * t * (3.0 - 2.0 * t)
        jitter_x = 0.0 if idx == steps else (_unit(rng) - 0.5) * 1.2
        jitter_y = 0.0 if idx == steps else (_unit(rng) - 0.5) * 1.2
        raw_points.append(
            {
                "x": _clamp(_cubic(s["x"], c1["x"], c2["x"], aim["x"], eased) + jitter_x, 0.0, width - 1.0),
                "y": _clamp(_cubic(s["y"], c1["y"], c2["y"], aim["y"], eased) + jitter_y, 0.0, height - 1.0),
            }
        )
    if overshoot > 0.0:
        raw_points.append(
            {"x": t_pt["x"] + dir_x * overshoot * 0.35, "y": t_pt["y"] + dir_y * overshoot * 0.35}
        )
        raw_points.append({"x": t_pt["x"], "y": t_pt["y"]})
    else:
        raw_points[-1] = {"x": t_pt["x"], "y": t_pt["y"]}

    weights = [0.6 + _unit(rng) * 0.8 for _ in raw_points]
    if len(weights) >= 3:
        pause_at = max(1, min(len(weights) - 2, int(len(weights) * (0.25 + _unit(rng) * 0.35))))
        weights[pause_at] += 2.0 + _unit(rng)
    duration = min(600, round(_clamp(220.0 + distance * 0.35, 260.0, 550.0) * (0.85 + _unit(rng) * 0.3)))
    delays = _allocate(duration, weights)
    return [{"x": pt["x"], "y": pt["y"], "delay": max(0, delays[i])} for i, pt in enumerate(raw_points)]


def click_dwell(rng: Rng = random.random) -> dict[str, int]:
    """Pause after landing and button hold duration in milliseconds."""
    return {
        "beforePress": 60 + round(_unit(rng) * 80.0),
        "hold": 55 + round(_unit(rng) * 65.0),
    }


def wheel_steps(delta_x: float, delta_y: float, rng: Rng = random.random) -> list[dict[str, int]]:
    """Split a wheel delta into 3-6 consistent chunks whose sum equals the original."""
    x = float(delta_x) if isinstance(delta_x, (int, float)) and math.isfinite(delta_x) else 0.0
    y = float(delta_y) if isinstance(delta_y, (int, float)) and math.isfinite(delta_y) else 0.0
    if x == 0.0 and y == 0.0:
        return []
    count = int(_clamp(round(max(abs(x), abs(y)) / 120.0), 3.0, 6.0))
    weights = [0.6 + _unit(rng) * 0.8 for _ in range(count)]
    xs = _allocate(x, weights)
    ys = _allocate(y, weights)
    return [
        {"deltaX": xs[i], "deltaY": ys[i], "delay": 25 + round(_unit(rng) * 35.0)}
        for i in range(count)
    ]


__all__ = ["click_dwell", "pointer_path", "wheel_steps"]
