"""Human motion and timing: pure functions of a seeded ``random.Random``.

Nothing here does I/O or reads a clock. Each function takes an ``rng`` and is
deterministic given its seed, so a run can be replayed and the distributions
tested. ``HumanSession`` (session.py) turns the results into CDP Input events.

Models (sources are the standard ones in HCI and motor-control work):

- Pointer movement: total time from Fitts' law, MT = a + b*log2(D/W + 1), with
  log-normal noise; position along the path follows the minimum-jerk profile
  s(t) = 10t^3 - 15t^4 + 6t^5 (a bell-shaped speed); the path bows to one side
  and carries a little tremor; long moves sometimes overshoot and correct.
- Key timing: log-normal inter-key intervals around the typist's speed,
  modulated by common bigrams, punctuation and word starts; holds of 50-130 ms
  with natural rollover; neighbouring-key typos corrected with Backspace.
- Wheel: fixed notches in flicks, or small trackpad deltas.
"""

import math
import random
from typing import NamedTuple, Sequence

from .keys import KeyInfo, key_for_char, neighbours

Point = tuple[float, float]
PathStep = tuple[float, float, float]  # x, y, seconds since the previous step


# ---------------------------------------------------------------------------
# Pointer
# ---------------------------------------------------------------------------

def _box(box) -> tuple[float, float, float, float]:
    """(x, y, w, h) from a tuple/list or a dict with x/y and w/h or width/height."""
    if isinstance(box, dict):
        return (float(box["x"]), float(box["y"]),
                float(box.get("w", box.get("width", 0))), float(box.get("h", box.get("height", 0))))
    x, y, w, h = box
    return float(x), float(y), float(w), float(h)


def aim_point(box, rng: random.Random) -> tuple[int, int]:
    """Where a person aims inside ``box``: a 2-D normal around the centre.

    The spread is about a sixth of the box's size on each axis, clamped so the
    point stays inside the box (one pixel in from the edge when the box allows).
    Whole CSS pixels, as a mouse reports them.
    """
    x, y, w, h = _box(box)
    cx, cy = x + w / 2, y + h / 2

    def axis(c: float, lo: float, size: float) -> int:
        lo_i, hi_i = math.ceil(lo + min(1.0, size / 4)), math.floor(lo + size - min(1.0, size / 4))
        if hi_i < lo_i:
            return int(round(c))
        v = int(round(rng.gauss(c, max(size / 6, 0.5))))
        return min(max(v, lo_i), hi_i)

    return axis(cx, x, w), axis(cy, y, h)


def fitts_time(distance: float, target_w: float, rng: random.Random) -> float:
    """Movement time in seconds for a move of ``distance`` px to a target ``target_w`` px wide."""
    a = rng.uniform(0.10, 0.20)
    b = rng.uniform(0.10, 0.18)
    index = math.log2(distance / max(target_w, 1.0) + 1.0)
    return (a + b * index) * rng.lognormvariate(0.0, 0.12)


def _min_jerk(tau: float) -> float:
    return tau * tau * tau * (10 - 15 * tau + 6 * tau * tau)


def _sample_times(total: float, rng: random.Random) -> list[float]:
    """Cumulative sample times 8-17 ms apart (jittered), ending exactly at ``total``."""
    times, t = [], 0.0
    while True:
        step = rng.uniform(0.008, 0.017)
        if t + step >= total - 0.004:
            times.append(total)
            return times
        t += step
        times.append(t)


def _clamp(p: Point, viewport: tuple[float, float] | None) -> Point:
    x, y = p
    if viewport is None:
        return max(x, 0.0), max(y, 0.0)
    w, h = viewport
    return min(max(x, 0.0), w - 1), min(max(y, 0.0), h - 1)


def _submove(start: Point, end: Point, duration: float, rng: random.Random,
             viewport, bow_frac: float, tremor: float) -> list[PathStep]:
    """One aimed movement from start to end along a bowed minimum-jerk path."""
    sx, sy = start
    ex, ey = end
    dx, dy = ex - sx, ey - sy
    dist = math.hypot(dx, dy)
    nx, ny = (-dy / dist, dx / dist) if dist else (0.0, 0.0)
    bow = dist * bow_frac
    steps: list[PathStep] = []
    prev_t = 0.0
    for t in _sample_times(max(duration, 0.02), rng):
        tau = t / max(duration, 0.02)
        s = _min_jerk(min(tau, 1.0))
        off = bow * math.sin(math.pi * s)
        jitter = (1.0 - s) * tremor
        x = sx + dx * s + nx * off + rng.gauss(0, jitter)
        y = sy + dy * s + ny * off + rng.gauss(0, jitter)
        steps.append((x, y, t - prev_t))
        prev_t = t
    # Exactly on the end point, whatever the noise did.
    x, y, dt = steps[-1]
    steps[-1] = (ex, ey, dt)
    return [(*_clamp((x, y), viewport), dt) if i < len(steps) - 1 else (x, y, dt)
            for i, (x, y, dt) in enumerate(steps)]


def _whole_pixels(steps: list[PathStep], end: Point) -> list[PathStep]:
    """Round to whole pixels (as a mouse reports) and drop moves that go nowhere.

    A dropped step's time is carried into the next one, so the total duration
    is kept. The last step is the exact end point.
    """
    out: list[PathStep] = []
    carry = 0.0
    last = None
    for i, (x, y, dt) in enumerate(steps):
        final = i == len(steps) - 1
        p = end if final else (float(round(x)), float(round(y)))
        if p == last and not final:
            carry += dt
            continue
        if p == last and final and out:
            out[-1] = (p[0], p[1], out[-1][2])
            continue
        out.append((p[0], p[1], dt + carry))
        carry = 0.0
        last = p
    return out


def pointer_path(
    start: Point,
    end: Point,
    *,
    target_w: float = 20.0,
    rng: random.Random,
    viewport: tuple[float, float] | None = None,
) -> list[PathStep]:
    """A human mouse movement from ``start`` to ``end``.

    Returns ``[(x, y, dt), ...]``: the mouseMoved positions in order, each with
    the seconds to wait before it (since the previous one, or since the start
    for the first). The last entry is exactly ``end``. With ``viewport`` (w, h)
    every intermediate point is kept inside it.
    """
    sx, sy = start
    ex, ey = end
    dist = math.hypot(ex - sx, ey - sy)
    if dist < 1.0:
        return [(ex, ey, rng.uniform(0.008, 0.017))]

    side = rng.choice((-1.0, 1.0))
    bow_frac = side * rng.uniform(0.02, 0.10)
    # Tremor shows on a sweep, not on a nudge of a few pixels: a tiny move is
    # a short smooth glide, so the tremor scales down with the distance.
    tremor = rng.uniform(0.2, 0.6) * min(1.0, dist / 60.0)

    if dist > 300 and rng.random() < 0.35:
        # Overshoot by 2-8% (a little off-line too), then a short correction.
        frac = rng.uniform(0.02, 0.08)
        ux, uy = (ex - sx) / dist, (ey - sy) / dist
        over = _clamp((ex + ux * dist * frac + rng.gauss(0, 3),
                       ey + uy * dist * frac + rng.gauss(0, 3)), viewport)
        d1 = math.hypot(over[0] - sx, over[1] - sy)
        first = _submove(start, over, fitts_time(d1, target_w * 2, rng), rng, viewport, bow_frac, tremor)
        first[-1] = (*_clamp(first[-1][:2], viewport), first[-1][2])
        d2 = math.hypot(ex - over[0], ey - over[1])
        second = _submove(over, end, fitts_time(d2, target_w, rng) * 0.8, rng, viewport,
                          rng.uniform(-0.05, 0.05), tremor * 0.5)
        # The pause while the eye catches the miss.
        x, y, dt = second[0]
        second[0] = (x, y, dt + rng.uniform(0.04, 0.14))
        steps = first + second
    else:
        steps = _submove(start, end, fitts_time(dist, target_w, rng), rng, viewport, bow_frac, tremor)
    return _whole_pixels(steps, (ex, ey))


def press_hold(rng: random.Random) -> float:
    """Seconds between mouse press and release: log-normal, median ~0.105 s, 0.05-0.25 s."""
    return min(max(rng.lognormvariate(math.log(0.105), 0.28), 0.05), 0.25)


def dwell_before_click(rng: random.Random) -> float:
    """Seconds the pointer rests on a target before pressing: 0.08-0.45 s."""
    return min(max(rng.lognormvariate(math.log(0.18), 0.40), 0.08), 0.45)


# ---------------------------------------------------------------------------
# Keyboard
# ---------------------------------------------------------------------------

class KeyAction(NamedTuple):
    """One keyboard action.

    ``kind`` is "down", "up" or "insert". For "down"/"up", ``key``/``code`` are
    the KeyboardEvent key and code and ``text`` the text the key inserts ("" for
    none, "\\r" for Enter). For "insert", ``text`` is committed as a whole
    (Input.insertText) and key/code are "". ``dt`` is the seconds to wait before
    this action (since the previous one).
    """
    kind: str
    key: str
    code: str
    text: str
    dt: float


COMMON_BIGRAMS = frozenset("""
th he in er an re on at en nd ti es or te of ed is it al ar st to nt ng se ha as ou io le ve co me de hi ri ro ic ne ea
ra ce li ch ll be ma si om ur
""".split())
_SENTENCE_END = ".!?"
_PUNCT = ".,!?;:"


class _Stroke(NamedTuple):
    kind: str            # "key" or "insert"
    info: KeyInfo | None
    text: str            # the char/run this stroke stands for ("" for Backspace)
    pre: float           # extra pause before it (thinking, noticing a typo)
    factor: float        # interval multiplier (backspaces are quick)


def _units(text: str) -> list[tuple[str, str]]:
    """Split text into ("key", char) and ("insert", run-of-untypable-chars)."""
    units, i = [], 0
    while i < len(text):
        if key_for_char(text[i]) is not None:
            units.append(("key", text[i]))
            i += 1
            continue
        j = i
        while j < len(text) and key_for_char(text[j]) is None:
            j += 1
        units.append(("insert", text[i:j]))
        i = j
    return units


def keystrokes(
    text: str,
    rng: random.Random,
    *,
    wpm: float | None = None,
    typo_rate: float | None = None,
    newline: str = "enter",
) -> list[KeyAction]:
    """The key actions a person makes typing ``text``.

    ``wpm`` defaults to a typist between 45 and 70 words a minute, ``typo_rate``
    to 1-2% of letters. ``newline`` is "enter" or "shift+enter". Characters a US
    keyboard cannot type become ``insert`` actions. Applying the actions
    (``apply_keystrokes``) gives back ``text`` exactly.
    """
    if newline not in ("enter", "shift+enter"):
        raise ValueError("newline must be 'enter' or 'shift+enter'")
    wpm = wpm if wpm is not None else rng.uniform(45, 70)
    typo_rate = typo_rate if typo_rate is not None else rng.uniform(0.01, 0.02)
    enter = key_for_char("\n")
    if newline == "shift+enter":
        enter = enter._replace(shift=True)

    def info_for(char: str) -> KeyInfo:
        return enter if char == "\n" else key_for_char(char)

    units = _units(text)
    strokes: list[_Stroke] = []
    i = 0
    while i < len(units):
        kind, chunk = units[i]
        if kind == "insert":
            strokes.append(_Stroke("insert", None, chunk, rng.uniform(0.3, 1.2), 1.0))
            i += 1
            continue
        near = neighbours(chunk) if chunk.isalpha() else []
        if near and rng.random() < typo_rate:
            # Type a neighbour, carry on for 0-3 characters, notice, erase, retype.
            wrong = rng.choice(near)
            more = 0
            limit = rng.randint(0, 3)
            while (more < limit and i + 1 + more < len(units)
                   and units[i + 1 + more][0] == "key" and units[i + 1 + more][1] != "\n"):
                more += 1
            strokes.append(_Stroke("key", key_for_char(wrong), wrong, 0.0, 1.0))
            for k in range(more):
                c = units[i + 1 + k][1]
                strokes.append(_Stroke("key", info_for(c), c, 0.0, 1.0))
            backspace = key_for_char("\b") or _backspace()
            for b in range(more + 1):
                strokes.append(_Stroke("key", backspace, "", rng.uniform(0.25, 0.75) if b == 0 else 0.0, 0.6))
            for k in range(more + 1):
                c = units[i + k][1]
                strokes.append(_Stroke("key", info_for(c), c, rng.uniform(0.05, 0.2) if k == 0 else 0.0, 1.0))
            i += more + 1
            continue
        strokes.append(_Stroke("key", info_for(chunk), chunk, 0.0, 1.0))
        i += 1

    return _time_strokes(strokes, rng, base=0.8 * 60.0 / (5.0 * wpm))


def _backspace() -> KeyInfo:
    from .keys import NAMED_KEYS
    return NAMED_KEYS["Backspace"]


def _interval(prev: str, prev2: str, char: str, shift: bool, base: float, rng: random.Random) -> tuple[float, float]:
    """(inter-key interval, extra thinking pause) before typing ``char``."""
    m = base
    if (prev + char).lower() in COMMON_BIGRAMS:
        m *= 0.7
    if prev and prev in _PUNCT:
        m *= 1.45
    elif prev == " " or prev == "\n":
        m *= 1.25  # word start
    if shift:
        m *= 1.1
    interval = max(0.04, m * rng.lognormvariate(0.0, 0.30))
    pause = 0.0
    if prev == "\n" and rng.random() < 0.6:
        pause = rng.uniform(0.4, 1.5)
    elif prev == " " and prev2 in _SENTENCE_END and prev2 and rng.random() < 0.5:
        pause = rng.uniform(0.4, 1.5)
    elif rng.random() < 0.01:
        pause = rng.uniform(0.4, 1.0)  # a stray hesitation mid-text
    return interval, pause


def _time_strokes(strokes: list[_Stroke], rng: random.Random, base: float) -> list[KeyAction]:
    events: list[tuple[float, int, str, str, str, str]] = []
    seq = 0

    def add(t: float, kind: str, key: str, code: str, text: str) -> None:
        nonlocal seq
        events.append((t, seq, kind, key, code, text))
        seq += 1

    t = 0.0               # time of the latest key-down (or insert)
    last_up = 0.0         # when the latest key went up
    released: dict[str, float] = {}  # when each key last went up
    shift_held = False
    prev = prev2 = ""     # the last two characters typed (for timing)
    first = True
    for s in strokes:
        if s.kind == "insert":
            start = max(t, last_up)
            if shift_held:
                up = max(last_up, t) + rng.uniform(0.01, 0.05)
                add(up, "up", "Shift", "ShiftLeft", "")
                shift_held = False
                start = up
            when = start + (0.0 if first else base * rng.lognormvariate(0.0, 0.3)) + s.pre
            add(when, "insert", "", "", s.text)
            t = last_up = when
            prev2, prev = prev, s.text[-1:]
            first = False
            continue

        info = s.info
        if first:
            gap = 0.0
        else:
            gap, pause = _interval(prev, prev2, s.text, info.shift, base * s.factor, rng)
            gap += pause
        down = t + gap + s.pre
        if shift_held and not info.shift:
            up = max(last_up, t) + rng.uniform(0.01, 0.05)
            add(up, "up", "Shift", "ShiftLeft", "")
            shift_held = False
            down = max(down, up + rng.uniform(0.02, 0.06))
        if info.shift and not shift_held:
            shift_down = max(t + 0.005, down - rng.uniform(0.04, 0.10))
            add(shift_down, "down", "Shift", "ShiftLeft", "")
            shift_held = True
            down = max(down, shift_down + rng.uniform(0.03, 0.06))
        if info.code in released and down <= released[info.code]:
            # A key that is still down cannot be pressed again: rollover may
            # overlap different keys, never the same one.
            down = released[info.code] + rng.uniform(0.02, 0.05)
        hold = min(max(rng.lognormvariate(math.log(0.085), 0.25), 0.05), 0.13)
        add(down, "down", info.key, info.code, info.text)
        add(down + hold, "up", info.key, info.code, "")
        t, last_up = down, max(last_up, down + hold)
        released[info.code] = down + hold
        if s.text:
            prev2, prev = prev, s.text
        first = False
    if shift_held:
        add(last_up + rng.uniform(0.01, 0.05), "up", "Shift", "ShiftLeft", "")

    events.sort(key=lambda e: (e[0], e[1]))
    actions, now = [], 0.0
    for when, _, kind, key, code, text in events:
        actions.append(KeyAction(kind, key, code, text, when - now))
        now = when
    return actions


def apply_keystrokes(actions: Sequence[KeyAction]) -> str:
    """The text a field holds after ``actions``: key text, Backspaces, inserts."""
    out: list[str] = []
    for a in actions:
        if a.kind == "insert":
            out.extend(a.text)
        elif a.kind == "down" and a.key == "Backspace":
            if out:
                out.pop()
        elif a.kind == "down" and a.text:
            out.append("\n" if a.text == "\r" else a.text)
    return "".join(out)


# ---------------------------------------------------------------------------
# Wheel, reading, idling
# ---------------------------------------------------------------------------

def wheel_ticks(
    total_dy: float,
    rng: random.Random,
    *,
    trackpad: bool = False,
    notch: float = 100.0,
) -> list[tuple[float, float]]:
    """Wheel deltas adding up to about ``total_dy``: ``[(delta_y, dt), ...]``.

    A mouse wheel turns in fixed notches (``notch`` px each), in flicks of a few
    notches 30-120 ms apart with 0.3-1.5 s between flicks. ``trackpad`` gives
    many small deltas that swell and ease off within each swipe.
    """
    sign = 1.0 if total_dy >= 0 else -1.0
    remaining = abs(total_dy)
    out: list[tuple[float, float]] = []
    if not trackpad:
        n = max(1, int(round(remaining / notch)))
        while n > 0:
            flick = min(n, rng.randint(2, 6))
            for k in range(flick):
                if not out:
                    dt = rng.uniform(0.02, 0.08)
                elif k == 0:
                    dt = rng.uniform(0.3, 1.5)
                else:
                    dt = min(max(rng.lognormvariate(math.log(0.06), 0.35), 0.03), 0.12)
                out.append((sign * notch, dt))
            n -= flick
        return out
    while remaining > 0.5:
        swipe = min(remaining, rng.uniform(150, 500))
        k = rng.randint(8, 20)
        weights = [math.sin(math.pi * (j + 0.5) / k) for j in range(k)]
        total_w = sum(weights)
        parts = [max(1, int(round(swipe * w / total_w))) for w in weights]
        parts[-1] = max(1, parts[-1] + int(round(swipe)) - sum(parts))
        for j, d in enumerate(parts):
            if not out:
                dt = rng.uniform(0.02, 0.08)
            elif j == 0:
                dt = rng.uniform(0.3, 1.2)
            else:
                dt = rng.uniform(0.012, 0.022)
            out.append((sign * d, dt))
        remaining -= sum(parts)
    return out


READING_KINDS = {
    "glance": (0.3, 0.9),    # check that something appeared
    "confirm": (0.5, 1.5),   # look over a field or button before pressing
    "decide": (1.0, 3.5),    # choose between options
    "scan": (0.8, 2.5),      # find something on a screen
    "read": (2.0, 6.0),      # read a passage
}


def reading_pause(what, rng: random.Random) -> float:
    """Seconds a person looks at a screen before acting.

    ``what`` is a number of characters to read (at 14-24 characters a second,
    plus a moment to orient) or a kind from READING_KINDS.
    """
    if isinstance(what, (int, float)) and not isinstance(what, bool):
        cps = rng.uniform(14, 24)
        return min(0.25 + float(what) / cps * rng.lognormvariate(0.0, 0.2), 60.0)
    if what not in READING_KINDS:
        raise ValueError(f"unknown reading kind {what!r}; one of {', '.join(READING_KINDS)} or a character count")
    lo, hi = READING_KINDS[what]
    return lo * (hi / lo) ** rng.random()


class DriftState:
    """What a resting hand carries from one pause to the next.

    ``heading`` is the way the last drift went (radians); ``rest_point`` is
    where the last aimed move or scroll left the pointer; ``rest_left`` is
    how much of the current rest spell is still to run (None: start a new
    one). A session keeps one of these so successive pauses continue the same
    slow slide around the same spot instead of each starting afresh.
    """

    def __init__(self, heading: float, rest_point: Point) -> None:
        self.heading = heading
        self.rest_point = (float(rest_point[0]), float(rest_point[1]))
        self.rest_left: float | None = None

    def rest_at(self, point: Point) -> None:
        """An aimed move, click or scroll: the hand now rests here."""
        self.rest_point = (float(point[0]), float(point[1]))
        self.rest_left = None


# A resting hand stays near where it was put: drifts bend back toward the
# rest point (aiming SKIRT degrees to one side of it), more the further out,
# and never end beyond DRIFT_REACH px from it.
DRIFT_REACH = 45.0
SKIRT = 45  # degrees


def _angle_diff(a: float, b: float) -> float:
    """The signed turn from b to a, in (-pi, pi]."""
    return (a - b + math.pi) % (2 * math.pi) - math.pi


def idle_drift(
    pos: Point,
    seconds: float,
    rng: random.Random,
    *,
    viewport: tuple[float, float] | None = None,
    state: DriftState | None = None,
) -> list[PathStep]:
    """The pointer while a person looks at the screen: mostly at rest.

    Rest spells of 2-9 s with no movement at all; about one spell in three
    ends in a drift. A drift is small (3-15 px), or now and then (about one
    in eight) a lazy repositioning of 20-45 px, and heads near the way the
    last one went (within +-50 degrees), so drifts read as a slow slide
    rather than a jitter. The hand stays near its rest point: the heading
    bends back toward it in proportion to the square of the distance out,
    and no drift ends beyond DRIFT_REACH px from it.

    With ``state`` (a DriftState) the heading, the rest point and the spell
    in progress carry over from the previous call and are updated; without
    one, this call starts afresh with ``pos`` as the rest point. A pause
    shorter than what is left of a rest spell has no drift. The steps' total
    time never exceeds ``seconds``; the caller waits out the rest.
    """
    if state is None:
        state = DriftState(rng.uniform(0, 2 * math.pi), pos)
    out: list[PathStep] = []
    cur = (float(pos[0]), float(pos[1]))
    used = 0.0      # time accounted for, including rests not yet in ``out``
    carried = 0.0   # rest time not yet attached to a step
    while True:
        rest = state.rest_left if state.rest_left is not None else rng.uniform(2.0, 9.0)
        if used + rest > seconds:
            state.rest_left = used + rest - seconds
            return out
        state.rest_left = None
        used += rest
        carried += rest
        if rng.random() >= 1 / 3:
            continue  # this spell ends without moving
        heading = state.heading + math.radians(rng.uniform(-50, 50))
        ax, ay = state.rest_point
        away = math.hypot(cur[0] - ax, cur[1] - ay)
        if away > 0.5:
            # Bend toward the rest point, more the further out: a turn of
            # the hand (at most 90 degrees a drift), so the slide curves round.
            home = math.atan2(ay - cur[1], ax - cur[0])
            # Aim to pass beside the rest point rather than straight at it, on
            # the side the hand is already turning to: the slide curves round
            # in a loop instead of bouncing back and forth.
            side = 1.0 if _angle_diff(heading, home) >= 0 else -1.0
            home += side * math.radians(SKIRT)
            pull = min(1.0, away / DRIFT_REACH) ** 2
            heading += max(-math.pi / 2, min(math.pi / 2, pull * _angle_diff(home, heading)))
        state.heading = heading
        long = rng.random() < 1 / 8
        dist = rng.uniform(20, 45) if long else rng.uniform(3, 15)
        ux, uy = math.cos(heading), math.sin(heading)
        # Go no further than DRIFT_REACH from the rest point along this heading.
        px, py = cur[0] - ax, cur[1] - ay
        along = px * ux + py * uy
        room = -along + math.sqrt(max(0.0, along * along - (px * px + py * py) + DRIFT_REACH ** 2))
        dist = min(dist, max(0.0, room))
        dest = _clamp((round(cur[0] + dist * ux), round(cur[1] + dist * uy)), viewport)
        if math.hypot(dest[0] - cur[0], dest[1] - cur[1]) < 1:
            if dist >= 1:
                state.heading = heading + math.pi  # at a viewport edge: turn back
            continue
        path = pointer_path(cur, dest, target_w=80.0 if long else 40.0, rng=rng, viewport=viewport)
        # A drift is lazier than an aimed move.
        path = [(x, y, dt * 1.6) for x, y, dt in path]
        span = sum(p[2] for p in path)
        if used + span > seconds:
            state.rest_left = 0.0  # the hand moves as the next pause begins
            return out
        x, y, dt = path[0]
        path[0] = (x, y, dt + carried)
        out.extend(path)
        used += span
        carried = 0.0
        cur = dest
