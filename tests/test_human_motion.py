"""Distribution tests for chrome_agent.human.motion (pure functions, seeded)."""

import math
import random
import statistics

import pytest

from chrome_agent.human import motion
from chrome_agent.human.keys import key_for_char, named_key, neighbours

VIEWPORT = (1280, 800)


def pct(values, p):
    values = sorted(values)
    k = (len(values) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def random_moves(n=400, seed=7):
    rng = random.Random(seed)
    for _ in range(n):
        start = (rng.uniform(0, 1279), rng.uniform(0, 799))
        end = (rng.randint(0, 1279), rng.randint(0, 799))
        yield start, end, rng.choice([8, 20, 40, 120])


# -- determinism ---------------------------------------------------------------

def test_every_function_is_deterministic_given_its_seed():
    calls = [
        lambda r: motion.pointer_path((10, 10), (900, 600), target_w=30, rng=r, viewport=VIEWPORT),
        lambda r: motion.aim_point((100, 100, 80, 30), r),
        lambda r: motion.press_hold(r),
        lambda r: motion.dwell_before_click(r),
        lambda r: motion.keystrokes("Hello, world.\nSecond line!", r),
        lambda r: motion.wheel_ticks(730, r),
        lambda r: motion.wheel_ticks(-400, r, trackpad=True),
        lambda r: motion.reading_pause(300, r),
        lambda r: motion.reading_pause("scan", r),
        lambda r: motion.idle_drift((400, 300), 5.0, r, viewport=VIEWPORT),
    ]
    for call in calls:
        assert call(random.Random(42)) == call(random.Random(42))
        assert call(random.Random(42)) != call(random.Random(43))


# -- pointer -------------------------------------------------------------------

def test_paths_end_exactly_on_target_and_stay_in_viewport():
    for start, end, w in random_moves():
        path = motion.pointer_path(start, end, target_w=w, rng=random.Random(hash((start, end)) & 0xFFFF),
                                   viewport=VIEWPORT)
        assert (path[-1][0], path[-1][1]) == end
        for x, y, dt in path:
            assert 0 <= x <= VIEWPORT[0] - 1 and 0 <= y <= VIEWPORT[1] - 1
            assert dt > 0


def test_path_duration_follows_fitts_law():
    rng = random.Random(1)
    short = [sum(s[2] for s in motion.pointer_path((100, 400), (160, 400), target_w=40, rng=rng)) for _ in range(300)]
    long = [sum(s[2] for s in motion.pointer_path((100, 400), (1100, 400), target_w=10, rng=rng)) for _ in range(300)]
    # MT = a + b*log2(D/W + 1): ID 1.3 bits vs 6.7 bits.
    assert 0.15 < statistics.median(short) < 0.45
    assert 0.65 < statistics.median(long) < 1.6
    assert statistics.median(long) > 2 * statistics.median(short)


def test_sample_interval_is_8_to_17_ms_with_jitter():
    rng = random.Random(2)
    dts = []
    for _ in range(100):
        path = motion.pointer_path((50, 50), (900, 700), target_w=30, rng=rng, viewport=VIEWPORT)
        dts += [s[2] for s in path[1:-1]]
    assert 0.008 <= pct(dts, 10) and pct(dts, 50) <= 0.017
    assert 0.010 < statistics.median(dts) < 0.016


def test_velocity_is_bell_shaped():
    rng = random.Random(3)
    early, middle, late = [], [], []
    for _ in range(200):
        path = motion.pointer_path((100, 400), (900, 400), target_w=40, rng=rng)
        # Use only single-movement paths (no overshoot) for the profile.
        if any(x > 905 for x, _, _ in path):
            continue
        t = 0.0
        prev = (100, 400)
        total = sum(s[2] for s in path)
        for x, y, dt in path:
            t += dt
            v = math.hypot(x - prev[0], y - prev[1]) / dt
            prev = (x, y)
            frac = t / total
            (early if frac < 0.15 else late if frac > 0.85 else middle if 0.4 < frac < 0.6 else []).append(v)
    assert statistics.median(middle) > 2.5 * statistics.median(early)
    assert statistics.median(middle) > 2.5 * statistics.median(late)


def test_paths_bow_to_either_side():
    sides = []
    for seed in range(200):
        path = motion.pointer_path((100, 400), (700, 400), target_w=40, rng=random.Random(seed))
        mid = path[len(path) // 2]
        sides.append(mid[1] - 400)
    assert sum(1 for s in sides if s > 2) > 40
    assert sum(1 for s in sides if s < -2) > 40


def test_long_moves_sometimes_overshoot_and_correct():
    overshoots = 0
    for seed in range(300):
        path = motion.pointer_path((100, 400), (900, 400), target_w=30, rng=random.Random(seed))
        if max(x for x, _, _ in path) > 900 + 0.015 * 800:
            overshoots += 1
            assert path[-1][:2] == (900, 400)
    assert 30 < overshoots < 180
    for seed in range(200):  # short moves never overshoot
        path = motion.pointer_path((100, 400), (250, 400), target_w=30, rng=random.Random(seed))
        assert max(x for x, _, _ in path) <= 252


def test_aim_point_spread_and_clamping():
    rng = random.Random(4)
    box = (100, 200, 120, 40)
    pts = [motion.aim_point(box, rng) for _ in range(2000)]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    assert all(100 <= x <= 220 and 200 <= y <= 240 for x, y in pts)
    assert abs(statistics.mean(xs) - 160) < 2 and abs(statistics.mean(ys) - 220) < 1
    assert 14 < statistics.stdev(xs) < 24  # about w/6 = 20
    assert 4.5 < statistics.stdev(ys) < 8  # about h/6 = 6.7
    assert sum(1 for p in pts if p == (160, 220)) < 0.05 * len(pts)
    tiny = [motion.aim_point((10, 10, 3, 3), rng) for _ in range(200)]
    assert all(10 <= x <= 13 and 10 <= y <= 13 for x, y in tiny)


def test_press_hold_and_dwell_ranges():
    rng = random.Random(5)
    holds = [motion.press_hold(rng) for _ in range(5000)]
    dwells = [motion.dwell_before_click(rng) for _ in range(5000)]
    assert 0.09 <= statistics.median(holds) <= 0.12
    assert min(holds) >= 0.05 and max(holds) <= 0.25
    assert 0.08 <= min(dwells) and max(dwells) <= 0.45
    assert 0.12 < statistics.median(dwells) < 0.3
    # Only the clamps repeat a value; consecutive draws are never equal otherwise.
    for series, (lo, hi) in ((holds, (0.05, 0.25)), (dwells, (0.08, 0.45))):
        assert all(a != b for a, b in zip(series, series[1:]) if lo < a < hi)


# -- keyboard ------------------------------------------------------------------

TEXTS = [
    "The quick brown fox jumps over the lazy dog.",
    "Hello, World! Is this thing on? Yes: it is.\nSecond line, with (parentheses) & \"quotes\".",
    "Café au lait — crème brûlée \U0001F600\U0001F44D\U0001F3FD ok",
    "ALL CAPS and MiXeD CaSe 12345 !@#$% ^&*() _+-= {}[] |\\ ;:'\" ,.<> /?`~",
    "日本語のテキスト mixed with English\n\nand blank lines",
    "aa ll ss oo -- ..  double  spaces",
]


@pytest.mark.parametrize("newline", ["enter", "shift+enter"])
def test_typed_text_after_typos_equals_input(newline):
    for seed in range(300):
        for text in TEXTS:
            actions = motion.keystrokes(text, random.Random(seed), newline=newline, typo_rate=0.05)
            assert motion.apply_keystrokes(actions) == text, (seed, text)


def test_keystroke_actions_are_well_formed():
    actions = motion.keystrokes(TEXTS[1] + TEXTS[2], random.Random(9), typo_rate=0.05)
    held = set()
    for a in actions:
        assert a.dt >= 0
        if a.kind == "down":
            assert a.code not in held, f"{a.code} pressed twice without release"
            held.add(a.code)
        elif a.kind == "up":
            assert a.code in held
            held.discard(a.code)
        else:
            assert a.kind == "insert" and a.text and not held - {"ShiftLeft"}
    assert not held


def _key_downs(actions):
    t, out = 0.0, []
    for a in actions:
        t += a.dt
        if a.kind == "down" and a.key != "Shift":
            out.append((t, a))
    return out


def test_inter_key_intervals():
    text = " ".join(TEXTS[:2]) * 4
    medians = []
    all_iki = []
    for seed in range(40):
        downs = _key_downs(motion.keystrokes(text, random.Random(seed)))
        iki = [b[0] - a[0] for a, b in zip(downs, downs[1:])]
        medians.append(statistics.median(iki))
        all_iki += iki
        assert all(x != y for x, y in zip(iki, iki[1:])), "two identical consecutive intervals"
    assert all(0.11 <= m <= 0.22 for m in medians), medians
    assert pct(all_iki, 5) > 0.04
    assert pct(all_iki, 99) > 0.4  # thinking pauses exist


def test_bigrams_fast_punctuation_slow_and_sentence_pauses():
    rng = random.Random(11)
    fast, after_punct, word_start, plain, sentence = [], [], [], [], []
    text = "the then there, other. hand and in on. ah oh, ix qz! "
    for _ in range(60):
        downs = _key_downs(motion.keystrokes(text * 3, rng, wpm=55, typo_rate=0))
        for (t0, a), (t1, b) in zip(downs, downs[1:]):
            gap = t1 - t0
            if (a.text + b.text).lower() in motion.COMMON_BIGRAMS:
                fast.append(gap)
            elif a.text in ",.!":
                after_punct.append(gap)
            elif a.text == " ":
                word_start.append(gap)
            else:
                plain.append(gap)
        for i, (t, a) in enumerate(downs[2:], start=2):
            if downs[i - 1][1].text == " " and downs[i - 2][1].text in ".!":
                sentence.append(t - downs[i - 1][0])
    assert statistics.median(fast) < statistics.median(plain) < statistics.median(after_punct)
    assert statistics.median(word_start) > statistics.median(fast)
    assert sum(1 for g in sentence if g > 0.4) > 0.3 * len(sentence)


def test_key_holds_and_rollover():
    actions = motion.keystrokes(TEXTS[0] * 6, random.Random(12), typo_rate=0)
    t, downs, holds, overlaps = 0.0, {}, [], 0
    pressed = 0
    for a in actions:
        t += a.dt
        if a.kind == "down":
            if pressed:
                overlaps += 1
            pressed += 1
            downs[a.code] = t
        elif a.kind == "up":
            pressed -= 1
            if a.key != "Shift":
                holds.append(t - downs[a.code])
    assert 0.05 - 1e-9 <= min(holds) and max(holds) <= 0.13 + 1e-9
    assert 0.07 < statistics.median(holds) < 0.1
    assert overlaps > 5  # some next key goes down before the last comes up


def test_typos_are_neighbouring_keys_and_corrected():
    seen = 0
    for seed in range(200):
        actions = motion.keystrokes("typing a reasonably long sentence here", random.Random(seed), typo_rate=0.02)
        downs = [a for a in actions if a.kind == "down" and a.key not in ("Shift",)]
        for i, a in enumerate(downs):
            if a.key == "Backspace" and (i == 0 or downs[i - 1].key != "Backspace"):
                seen += 1
                # Find the wrong key: the first of the run being erased.
                run = 0
                while downs[i + run].key == "Backspace":
                    run += 1
                wrong = downs[i - run]
                right = downs[i + run]
                assert wrong.key in neighbours(right.key)
    assert seen > 50


def test_untypable_characters_become_inserts():
    actions = motion.keystrokes("ok \U0001F600 café 日本", random.Random(1), typo_rate=0)
    inserts = [a.text for a in actions if a.kind == "insert"]
    assert inserts == ["\U0001F600", "é", "日本"]


def test_newline_modes():
    enter = motion.keystrokes("a\nb", random.Random(1), typo_rate=0)
    assert not any(a.key == "Shift" for a in enter)
    shift = motion.keystrokes("a\nb", random.Random(1), typo_rate=0, newline="shift+enter")
    order = [(a.kind, a.key) for a in shift if a.key in ("Shift", "Enter")]
    assert order[:2] == [("down", "Shift"), ("down", "Enter")]
    with pytest.raises(ValueError):
        motion.keystrokes("x", random.Random(1), newline="ctrl+enter")


def test_key_table():
    assert key_for_char("A")[:4] == ("A", "KeyA", 65, True)
    assert key_for_char("!")[:4] == ("!", "Digit1", 49, True)
    assert key_for_char("?")[:4] == ("?", "Slash", 191, True)
    assert key_for_char("é") is None
    assert named_key("esc").key == "Escape" and named_key("Enter").text == "\r"


# -- wheel, reading, drift ---------------------------------------------------------

def test_wheel_notches_and_flick_gaps():
    rng = random.Random(13)
    gaps = []
    for _ in range(100):
        ticks = motion.wheel_ticks(1200, rng)
        assert all(d == 100 for d, _ in ticks) and len(ticks) == 12
        gaps += [dt for _, dt in ticks[1:]]
    within = [g for g in gaps if g < 0.2]
    between = [g for g in gaps if g >= 0.2]
    assert within and between
    assert 0.03 <= min(within) and max(within) <= 0.12
    assert 0.3 <= min(between) and max(between) <= 1.5
    assert all(d == -100 for d, _ in motion.wheel_ticks(-300, rng))


def test_trackpad_deltas_are_small_and_sum_to_total():
    rng = random.Random(14)
    for total in (240, -900, 1500):
        ticks = motion.wheel_ticks(total, rng, trackpad=True)
        assert abs(sum(d for d, _ in ticks) - total) <= 1
        assert max(abs(d) for d, _ in ticks) < 100
        assert len(ticks) > 8


def test_reading_pause():
    rng = random.Random(15)
    short = [motion.reading_pause(40, rng) for _ in range(500)]
    long = [motion.reading_pause(800, rng) for _ in range(500)]
    assert 1.5 < statistics.median(short) < 4 and 30 < statistics.median(long) < 60
    for kind, (lo, hi) in motion.READING_KINDS.items():
        values = [motion.reading_pause(kind, rng) for _ in range(300)]
        assert lo <= min(values) and max(values) <= hi
    with pytest.raises(ValueError):
        motion.reading_pause("stare", rng)


def test_idle_drift_is_small_slow_and_within_time():
    rng = random.Random(16)
    for _ in range(50):
        steps = motion.idle_drift((640, 400), 8.0, rng, viewport=VIEWPORT)
        assert sum(s[2] for s in steps) <= 8.0
        assert all(abs(x - 640) < 120 and abs(y - 400) < 120 for x, y, _ in steps)
        assert all(0 <= x < 1280 and 0 <= y < 800 for x, y, _ in steps)
    assert motion.idle_drift((5, 5), 0.2, rng) == []


ROLLOVER_TEXTS = ["aba", "abab", "the theme", "anna", "a1a!a", "Aa aA", "xyx yxy", "noon", "lol lol", "ABA"]


@pytest.mark.parametrize("wpm", [45, 70, 100, 140])
def test_no_key_is_pressed_while_it_is_still_down(wpm):
    """Rollover never presses a key that is down: it is released first."""
    for seed in range(1500):
        for text in ROLLOVER_TEXTS:
            held = set()
            for a in motion.keystrokes(text, random.Random(seed), wpm=wpm, typo_rate=0.05):
                if a.kind == "down":
                    assert a.code not in held, (seed, text, wpm, a)
                    held.add(a.code)
                elif a.kind == "up":
                    held.discard(a.code)


# -- idle drift reads as resting, not scribbling ------------------------------------------

def _bursts(steps, gap=0.3):
    """Split drift steps into movements: a step after a wait of more than ``gap`` s starts one."""
    bursts = []
    for x, y, dt in steps:
        if not bursts or dt > gap:
            bursts.append([])
        bursts[-1].append((x, y, dt))
    return bursts


def _idle_stats(seed, seconds=60.0, start=(800.0, 500.0)):
    steps = motion.idle_drift(start, seconds, random.Random(seed), viewport=(1600, 1000))
    bursts = _bursts(steps)
    moving = sum(dt for b in bursts for _, _, dt in b[1:]) + sum(min(b[0][2], 0.02) for b in bursts)
    length, prev = 0.0, start
    for x, y, _ in steps:
        length += math.hypot(x - prev[0], y - prev[1])
        prev = (x, y)
    angles, prev = [], start
    for b in bursts:
        end = b[-1][:2]
        if math.hypot(end[0] - prev[0], end[1] - prev[1]) >= 2:
            angles.append(math.atan2(end[1] - prev[1], end[0] - prev[0]))
        prev = end
    turns = [abs((b - a + math.pi) % (2 * math.pi) - math.pi) for a, b in zip(angles, angles[1:])]
    return steps, bursts, moving, length, turns


def test_idle_drift_is_mostly_still_with_few_small_drifts():
    counts, lengths, still = [], [], []
    for seed in range(300):
        steps, bursts, moving, length, _ = _idle_stats(seed)
        assert sum(s[2] for s in steps) <= 60.0
        assert all(0 <= x <= 1599 and 0 <= y <= 999 for x, y, _ in steps)
        counts.append(len(bursts))
        lengths.append(length)
        still.append(1 - moving / 60.0)
    assert statistics.median(counts) <= 8
    assert statistics.median(lengths) <= 150 and max(lengths) <= 700
    assert min(still) >= 0.8


def test_short_pauses_usually_have_no_drift():
    empty = sum(1 for seed in range(300)
                if not motion.idle_drift((800, 500), 1.4, random.Random(seed), viewport=(1600, 1000)))
    assert empty >= 0.8 * 300


def test_successive_drift_directions_are_correlated():
    turns = []
    for seed in range(300):
        turns += _idle_stats(seed)[4]
    assert len(turns) > 200
    # Independent random directions turn by 90 degrees on average.
    assert statistics.mean(turns) < math.radians(45)
    assert statistics.median(turns) < math.radians(40)
