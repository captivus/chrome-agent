"""Keep agent browsers off the user's speakers and microphone.

A browser chrome-agent launches neither plays on the user's speakers nor
hears their room unless told otherwise. The page's audio path still runs:
media plays and fires its events, Web Audio renders.

The default (output silent, microphone silent) uses only Chrome's own
switches, with no dependency on any audio server:

- ``--disable-audio-output``: on Linux, Chromium's audio manager becomes a
  FakeAudioManager (media/audio/linux/audio_manager_linux.cc), so no output
  stream reaches PulseAudio, PipeWire or ALSA; media keep playing on fake
  output. (It also removes real input: the fake manager has no devices.)
- ``--disable-audio-input``: input streams are FakeAudioInputStreams
  (media/audio/audio_manager_base.cc); no capture device is opened. With both
  switches a page's ``getUserMedia({audio: true})`` finds no device.

Measured 2026-12-10 on Chrome 158: both switches reach the AudioService
utility process; with them a playing page produced no sink-input and no
source-output on the server, media kept playing, and getUserMedia failed with
NotFoundError.

The opt-ins:

- ``--audio speakers`` (microphone still silent): only ``--disable-audio-input``,
  which replaces the input alone; output goes to the default device.
- ``--mic real`` (output still silent): ``--disable-audio-output`` would remove
  the real microphone too, so output is instead sent to a null sink,
  ``agents_null``, created as the user with ``pactl load-module
  module-null-sink`` when missing, through ``PULSE_SINK`` with
  ``node.dont-reconnect=true`` (a stream whose sink has gone ends instead of
  falling back to the speakers). pactl runs with the environment Chrome gets,
  so both talk to the same server. The sink is used only when the sink object
  checks out: its owner module is a loaded ``module-null-sink``, it was made
  by PipeWire's null-sink factory (where the server reports one), and its
  monitor has the same owner. If it cannot be had within ``SETUP_BUDGET``
  seconds the launch is refused: never the speakers, and never a silently
  dropped microphone the user asked for.
- Both together: ordinary audio.

In every case inherited variables that route libpulse streams or set their
properties (PULSE_SINK, PULSE_SOURCE, PULSE_PROP, PULSE_PROP_*) are removed
from Chrome's environment, so only chrome-agent's own apply.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

SILENT_SINK = "agents_null"
_DESCRIPTION = "agents-null"  # the name other tools here already use for it

AUDIO_CHOICES = ("silent", "speakers")
MIC_CHOICES = ("silent", "real")

CLOSED_OUTPUT_ARGS = ("--disable-audio-output",)
CLOSED_INPUT_ARGS = ("--disable-audio-input",)

DONT_RECONNECT = "node.dont-reconnect=true"

# Seconds the null-sink setup (--mic real only) may take, every pactl call included.
SETUP_BUDGET = 3.0

_NULL_FACTORY = "support.null-audio-sink"
_NO_MODULE = 4294967295  # PA_INVALID_INDEX: the object belongs to no module


class AudioUnavailableError(RuntimeError):
    """The audio routing asked for cannot be set up; the launch must not go ahead."""


def _routing_var(name: str) -> bool:
    """Inherited variables that choose devices or stream properties for libpulse."""
    return name in ("PULSE_SINK", "PULSE_SOURCE", "PULSE_PROP") or name.startswith("PULSE_PROP_")


@dataclass
class AudioPlan:
    """What a launch changes in Chrome's environment and switches for audio."""

    env: dict[str, str] = field(default_factory=dict)
    chrome_args: list[str] = field(default_factory=list)


class _Pactl:
    """pactl calls, with one environment, that together stay inside one time budget."""

    def __init__(self, env: dict[str, str] | None = None, budget: float = SETUP_BUDGET):
        self.env = env
        self.deadline = time.monotonic() + budget

    def run(self, *args: str) -> str | None:
        """stdout of a successful call; None on any failure or once the budget is spent."""
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or shutil.which("pactl") is None:
            return None
        try:
            result = subprocess.run(["pactl", *args], capture_output=True, timeout=remaining, env=self.env)
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        return result.stdout.decode("utf-8", errors="replace")

    def json(self, *args: str) -> list[dict] | None:
        """A JSON listing; None unless it is a list of objects."""
        out = self.run("-f", "json", *args)
        if out is None:
            return None
        try:
            data = json.loads(out)
        except ValueError:
            return None
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            return None
        return data


@dataclass
class _ServerState:
    null_modules: dict[str, str]  # module index -> argument, for every module-null-sink
    sinks: list[dict]
    sources: list[dict]


def _read_state(pactl: _Pactl) -> _ServerState | None:
    """Modules, sinks and sources; None unless all three listings succeed."""
    modules = pactl.run("list", "short", "modules")
    if modules is None:
        return None
    null_modules = {}
    for line in modules.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1] == "module-null-sink":
            null_modules[parts[0].strip()] = parts[2] if len(parts) > 2 else ""
    sinks = pactl.json("list", "sinks")
    if sinks is None:
        return None
    sources = pactl.json("list", "sources")
    if sources is None:
        return None
    return _ServerState(null_modules, sinks, sources)


def _module_names_sink(argument: str, name: str) -> bool:
    return any(t.strip("'\"") == f"sink_name={name}" for t in argument.split())


def _sink_checks_out(state: _ServerState, name: str) -> bool:
    """The sink called ``name`` and its monitor both belong to one loaded null-sink module."""
    sinks = [s for s in state.sinks if s.get("name") == name]
    monitors = [s for s in state.sources if s.get("name") == f"{name}.monitor"]
    if len(sinks) != 1 or len(monitors) != 1:
        return False
    sink, monitor = sinks[0], monitors[0]
    owner = sink.get("owner_module")
    if owner in (None, _NO_MODULE) or str(owner) not in state.null_modules:
        return False
    if monitor.get("owner_module") != owner or sink.get("monitor_source") != f"{name}.monitor":
        return False
    props = sink.get("properties")
    factory = props.get("factory.name") if isinstance(props, dict) else None
    return factory in (None, _NULL_FACTORY)  # None: a real PulseAudio server reports no factory


def ensure_null_sink(pactl: _Pactl, name: str = SILENT_SINK) -> str | None:
    """Make the null sink ``name`` exist and check out. None on success, else why not."""
    state = _read_state(pactl)
    if state is None:
        return "no PulseAudio server answered in time"
    if _sink_checks_out(state, name):
        return None
    if any(_module_names_sink(arg, name) for arg in state.null_modules.values()):
        # Ours is loaded but its sink does not check out: loading another
        # would only add a second module.
        return f"the null-sink module for {name} is loaded but its sink does not check out"
    if any(s.get("name") == name for s in state.sinks) or any(
            s.get("name") == f"{name}.monitor" for s in state.sources):
        return f"a device named {name} exists that is not chrome-agent's null sink"
    if pactl.run("load-module", "module-null-sink", f"sink_name={name}",
                 f"sink_properties=device.description={_DESCRIPTION}") is None:
        return f"could not create the null sink {name}"
    state = _read_state(pactl)
    if state is None:
        return "no PulseAudio server answered in time after creating the null sink"
    if not _sink_checks_out(state, name):
        return f"the null sink {name} just created does not check out"
    return None


def plan_audio(audio: str = "silent", mic: str = "silent", env: dict[str, str] | None = None,
               budget: float = SETUP_BUDGET) -> AudioPlan:
    """Where a new browser's sound goes (see the module docstring).

    ``env`` is the environment Chrome will be started with; the null sink
    (``--mic real`` with silent output only) is checked on the server it names.
    Raises AudioUnavailableError when that sink cannot be had.
    """
    if audio not in AUDIO_CHOICES:
        raise ValueError(f"audio must be one of {AUDIO_CHOICES}, not {audio!r}")
    if mic not in MIC_CHOICES:
        raise ValueError(f"mic must be one of {MIC_CHOICES}, not {mic!r}")
    plan = AudioPlan()
    if audio == "silent" and mic == "silent":
        plan.chrome_args = [*CLOSED_OUTPUT_ARGS, *CLOSED_INPUT_ARGS]
    elif audio == "speakers" and mic == "silent":
        plan.chrome_args = list(CLOSED_INPUT_ARGS)
    elif audio == "silent" and mic == "real":
        problem = (ensure_null_sink(_Pactl(env, budget)) if sys.platform.startswith("linux")
                   else "silent output with a real microphone needs PulseAudio/PipeWire (Linux)")
        if problem is not None:
            raise AudioUnavailableError(
                f"--mic real with silent output needs the null sink {SILENT_SINK}, and {problem}. "
                f"Launch without --mic real (no microphone), or add --audio speakers if the user "
                f"wants to hear it too.")
        plan.env = {"PULSE_SINK": SILENT_SINK, "PULSE_PROP": DONT_RECONNECT,
                    "PULSE_PROP_OVERRIDE": DONT_RECONNECT}
    return plan


def insert_chrome_args(args: list[str], extra: list[str] | tuple[str, ...]) -> None:
    """Put switches right after the executable (``args[0]``), whatever the
    caller passed: after a caller's ``--`` -- or ``' -- '``, which Chrome trims
    -- Chrome reads everything as a URL."""
    args[1:1] = list(extra)


def apply_plan(plan: AudioPlan, env: dict[str, str], args: list[str]) -> None:
    """Apply ``plan`` to a launch's environment and Chrome arguments in place.

    Every inherited variable that routes libpulse streams or sets their
    properties is removed first, so only the plan's own apply. (Connection
    variables such as PULSE_SERVER stay: they say which server, the same one
    the null sink was checked on.)
    """
    for var in [v for v in env if _routing_var(v)]:
        del env[var]
    env.update(plan.env)
    insert_chrome_args(args, plan.chrome_args)


def describe(audio: str, mic: str) -> str:
    out = "silent" if audio == "silent" else "speakers"
    inp = "no microphone" if mic == "silent" else "real microphone"
    return f"{out}, {inp}"
