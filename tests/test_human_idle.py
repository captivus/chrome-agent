"""A whole session of reading: 40 consecutive read() calls with no aimed move.

HumanSession runs against a stand-in for the browser (it records the mouse
events and skips the waiting), so minutes of reading take milliseconds.
"""

import asyncio
import math
import statistics

import pytest

from chrome_agent.human.session import HumanSession
from chrome_agent.registry import InstanceInfo

VIEWPORT = (1280.0, 800.0)
START = (640.0, 420.0)


def _session(seed: int) -> tuple[HumanSession, list]:
    h = HumanSession("idle-01", seed=seed)
    h.info = InstanceInfo(name="idle-01", port=1, pid=1, browser_version="x")
    h.pos = START
    steps_per_call: list = []

    async def send(method, params=None):
        return {}

    async def viewport():
        return VIEWPORT

    async def no_wait(start, offset):
        return None

    original_follow = h._follow

    async def follow(steps):
        steps_per_call.append(list(steps))
        await original_follow(steps)

    h._send = send
    h._viewport_size = viewport
    h._wait_schedule = no_wait
    h._follow = follow
    return h, steps_per_call


def _drifts(steps_per_call):
    """Each drift as (start point, end point), across all calls in order."""
    drifts, pos = [], START
    for steps in steps_per_call:
        current = None
        for x, y, dt in steps:
            if current is None or dt > 0.3:  # a rest before it: a new drift
                if current:
                    drifts.append(current)
                current = [pos, (x, y)]
            else:
                current[1] = (x, y)
            pos = (x, y)
        if current:
            drifts.append(current)
    return drifts


def _simulate(seed: int):
    h, steps_per_call = _session(seed)

    async def run():
        for _ in range(40):
            await h.pause(h.rng.uniform(3.0, 10.0))
    asyncio.run(run())
    return h, steps_per_call


@pytest.mark.parametrize("seed", range(40))
def test_forty_reads_stay_near_the_rest_point(seed):
    _, steps_per_call = _simulate(seed)
    points = [(x, y) for steps in steps_per_call for x, y, _ in steps]
    assert all(math.hypot(x - START[0], y - START[1]) <= 60 for x, y in points)
    length, prev = 0.0, START
    for p in points:
        length += math.hypot(p[0] - prev[0], p[1] - prev[1])
        prev = p
    assert length <= 600


def test_drift_direction_carries_across_reads():
    turns = []
    for seed in range(40):
        drifts = _drifts(_simulate(seed)[1])
        angles = [math.atan2(b[1] - a[1], b[0] - a[0]) for a, b in drifts if math.dist(a, b) >= 2]
        turns += [abs((b - a + math.pi) % (2 * math.pi) - math.pi) for a, b in zip(angles, angles[1:])]
    assert len(turns) > 200
    assert statistics.mean(turns) < math.radians(45)


def test_an_aimed_move_sets_a_new_rest_point():
    h, steps_per_call = _session(7)

    async def run():
        await h.move_to(200, 600)
        steps_per_call.clear()
        for _ in range(40):
            await h.pause(h.rng.uniform(3.0, 10.0))
    asyncio.run(run())
    points = [(x, y) for steps in steps_per_call for x, y, _ in steps]
    assert points and all(math.hypot(x - 200, y - 600) <= 60 for x, y in points)


def test_tiny_drifts_are_smooth_glides():
    """A drift under 15 px goes one way: no step doubles back along it."""
    from chrome_agent.human import motion
    import random

    backs = 0
    for seed in range(300):
        rng = random.Random(seed)
        dist = rng.uniform(3, 15)
        angle = rng.uniform(0, 2 * math.pi)
        end = (round(500 + dist * math.cos(angle)), round(400 + dist * math.sin(angle)))
        path = motion.pointer_path((500, 400), end, target_w=40, rng=rng)
        ux, uy = (end[0] - 500) / math.dist((500, 400), end), (end[1] - 400) / math.dist((500, 400), end)
        prev = (500, 400)
        for x, y, _ in path:
            if (x - prev[0]) * ux + (y - prev[1]) * uy < -0.5:
                backs += 1
            prev = (x, y)
    assert backs <= 15


def test_the_resting_hand_carries_over_to_the_next_command(tmp_path):
    """`chrome-agent human read` as separate commands continues the same slide."""
    from chrome_agent.human import motion
    from chrome_agent.human.session import load_drift, load_pointer, save_pointer

    registry = str(tmp_path / "registry.json")
    drift = motion.DriftState(1.25, (300, 200))
    save_pointer("idle-01", "/profile", (310.0, 190.0), registry, drift=drift)
    assert load_pointer("idle-01", "/profile", registry) == (310.0, 190.0)
    again = load_drift("idle-01", "/profile", registry)
    assert (again.heading, again.rest_point) == (1.25, (300.0, 200.0))
    assert load_drift("idle-01", "/other-profile", registry) is None
    save_pointer("idle-01", "/profile", (310.0, 190.0), registry)
    assert load_drift("idle-01", "/profile", registry) is None
