"""Agent browsers are silent by default (audio.py).

pactl is faked at the subprocess level, so decoding, timeouts and the time
budget are exercised as they run. A real libpulse client checks the
environment's property precedence when one is available.
"""

import json
import os
import shutil
import subprocess
import time

import pytest

from chrome_agent import audio

SPEAKERS = "alsa_output.pci-0000_00_1f.3.analog-stereo"
NO_MODULE = 4294967295
CLOSED = ["--disable-audio-output", "--disable-audio-input"]
MIC_REAL = dict(audio="silent", mic="real")


class FakeServer:
    """Just enough of a PulseAudio server, as `pactl` shows it."""

    def __init__(self):
        self.modules = {}  # index -> (name, argument)
        self.sinks = [self._sink(SPEAKERS, NO_MODULE, factory="api.alsa.pcm.sink")]
        self.sources = [self._source(f"{SPEAKERS}.monitor", NO_MODULE)]
        self.next_index = 536870913
        self.calls = []
        self.hang = {}  # command key -> seconds it takes (beyond the timeout: TimeoutExpired)
        self.fail = set()
        self.raw = {}  # command key -> raw stdout bytes
        self.reachable = True
        self.envs = []

    @staticmethod
    def _sink(name, owner, factory="support.null-audio-sink", monitor=None):
        return {"name": name, "owner_module": owner, "monitor_source": monitor or f"{name}.monitor",
                "properties": {"factory.name": factory, "node.name": name}}

    @staticmethod
    def _source(name, owner):
        return {"name": name, "owner_module": owner}

    def add_null(self, sink_name, node_name=None):
        idx = self.next_index
        self.next_index += 1
        arg = f"sink_name={sink_name}" + (f" sink_properties=node.name={node_name}" if node_name else "")
        self.modules[idx] = ("module-null-sink", arg)
        name = node_name or sink_name
        self.sinks.append(self._sink(name, idx))
        self.sources.append(self._source(f"{name}.monitor", idx))
        return idx

    def key(self, args):
        if args[:3] == ("list", "short", "modules"):
            return "modules"
        if args[:4] == ("-f", "json", "list", "sinks"):
            return "sinks"
        if args[:4] == ("-f", "json", "list", "sources"):
            return "sources"
        if args[:2] == ("load-module", "module-null-sink"):
            return "load"
        raise AssertionError(f"unexpected pactl call {args}")

    def run(self, argv, capture_output=True, timeout=None, env=None):
        assert argv[0] == "pactl"
        args = tuple(argv[1:])
        key = self.key(args)
        self.calls.append((key, args, timeout))
        self.envs.append(env)
        assert timeout is not None and timeout > 0
        if key in self.hang:
            time.sleep(min(self.hang[key], timeout))
            if self.hang[key] >= timeout:
                raise subprocess.TimeoutExpired(argv, timeout)
        if not self.reachable or key in self.fail:
            return subprocess.CompletedProcess(argv, 1, b"", b"Connection failure")
        if key in self.raw:
            out = self.raw[key]
        elif key == "modules":
            out = "".join(f"{i}\t{n}\t{a}\t\n" for i, (n, a) in self.modules.items()).encode()
        elif key == "sinks":
            out = json.dumps(self.sinks).encode()
        elif key == "sources":
            out = json.dumps(self.sources).encode()
        else:
            self.add_null(args[2].split("=", 1)[1])
            out = b"536870913\n"
        return subprocess.CompletedProcess(argv, 0, out, b"")

    def loads(self):
        return [c[1][2] for c in self.calls if c[0] == "load"]


@pytest.fixture
def server(monkeypatch):
    fake = FakeServer()
    monkeypatch.setattr(audio.subprocess, "run", fake.run)
    monkeypatch.setattr(audio.shutil, "which", lambda name: "/usr/bin/pactl")
    monkeypatch.setattr(audio.sys, "platform", "linux")
    return fake


def launched(plan, inherited=None, argv=None):
    env = dict(inherited or {})
    args = list(argv or ["chrome", "--remote-debugging-port=1"])
    audio.apply_plan(plan, env, args)
    return env, args


HOSTILE = {
    "PULSE_SINK": SPEAKERS, "PULSE_SOURCE": "alsa_input.yeti",
    "PULSE_PROP": "node.dont-reconnect=false",
    "PULSE_PROP_OVERRIDE": "node.dont-reconnect=false",
    "PULSE_PROP_node.dont-reconnect": "false",
    "PULSE_PROP_media.role": "music",
    "PULSE_SERVER": "unix:/run/user/1000/pulse/native",
    "HOME": "/h",
}


# --- the default: Chrome's own switches, no audio server involved ---------------

def test_default_is_chromes_switches_only(server):
    plan = audio.plan_audio(env=dict(HOSTILE))
    assert server.calls == []  # no pactl, no null sinks
    env, args = launched(plan, HOSTILE)
    assert args == ["chrome", *CLOSED, "--remote-debugging-port=1"]
    # No PULSE_* routing or properties at all; the connection variable is left alone.
    assert env == {"PULSE_SERVER": "unix:/run/user/1000/pulse/native", "HOME": "/h"}


def test_default_on_any_platform(monkeypatch):
    monkeypatch.setattr(audio.sys, "platform", "darwin")
    assert audio.plan_audio().chrome_args == CLOSED


def test_speakers_with_silent_mic_closes_input_only(server):
    plan = audio.plan_audio(audio="speakers")
    assert server.calls == []
    env, args = launched(plan, HOSTILE)
    assert args == ["chrome", "--disable-audio-input", "--remote-debugging-port=1"]
    assert not any(k.startswith(("PULSE_SINK", "PULSE_SOURCE", "PULSE_PROP")) for k in env)


def test_both_opt_ins_are_ordinary_audio(server):
    plan = audio.plan_audio(audio="speakers", mic="real")
    assert server.calls == []
    env, args = launched(plan, HOSTILE)
    assert args == ["chrome", "--remote-debugging-port=1"]
    assert env == {"PULSE_SERVER": "unix:/run/user/1000/pulse/native", "HOME": "/h"}


def test_bad_choice_rejected():
    with pytest.raises(ValueError):
        audio.plan_audio(audio="loud")
    with pytest.raises(ValueError):
        audio.plan_audio(mic="on")


# --- switches go right after the executable -----------------------------------

@pytest.mark.parametrize("terminator", ["--", " -- ", "\t--\n"])
def test_switches_follow_the_executable_whatever_the_caller_passed(terminator):
    args = ["chrome", "--remote-debugging-port=1", "--foo", terminator, "about:blank"]
    audio.apply_plan(audio.plan_audio(), {}, args)
    assert args[:3] == ["chrome", *CLOSED]
    assert args[3:] == ["--remote-debugging-port=1", "--foo", terminator, "about:blank"]


# --- --mic real with silent output: the validated null sink ----------------------

def test_mic_real_uses_the_null_sink(server):
    plan = audio.plan_audio(**MIC_REAL)
    assert server.loads() == ["sink_name=agents_null"]
    env, args = launched(plan, HOSTILE)
    assert args == ["chrome", "--remote-debugging-port=1"]  # no switch: the real mic stays
    assert env == {
        "PULSE_SINK": "agents_null",
        "PULSE_PROP": "node.dont-reconnect=true",
        "PULSE_PROP_OVERRIDE": "node.dont-reconnect=true",
        "PULSE_SERVER": "unix:/run/user/1000/pulse/native",
        "HOME": "/h",
    }
    assert {c[0] for c in server.calls} <= {"modules", "sinks", "sources", "load"}


def test_mic_real_reuses_the_existing_sink(server):
    server.add_null("agents_null")
    audio.plan_audio(**MIC_REAL)
    audio.plan_audio(**MIC_REAL)
    assert server.loads() == []


def test_mic_real_checks_the_server_chrome_will_use(server):
    # env_overrides (e.g. a restore's) are applied before validation: pactl
    # gets exactly the environment Chrome gets.
    chrome_env = {"PULSE_SERVER": "unix:/elsewhere/native", "HOME": "/h"}
    audio.plan_audio(**MIC_REAL, env=chrome_env)
    assert server.envs and all(e == chrome_env for e in server.envs)


def refused(server):
    with pytest.raises(audio.AudioUnavailableError) as exc:
        audio.plan_audio(**MIC_REAL, budget=0.5)
    assert "--mic real" in str(exc.value)
    return exc.value


def test_mic_real_refused_without_a_server(server):
    server.reachable = False
    refused(server)
    assert server.loads() == []


def test_mic_real_refused_off_linux(monkeypatch):
    monkeypatch.setattr(audio.sys, "platform", "darwin")
    with pytest.raises(audio.AudioUnavailableError):
        audio.plan_audio(**MIC_REAL)


def test_renamed_null_module_and_impostor_sink_are_refused(server):
    # A null module asked for agents_null but its node was renamed, while a
    # real (non-null) sink took the name.
    server.add_null("agents_null", node_name="elsewhere")
    server.sinks.append(server._sink("agents_null", NO_MODULE, factory="api.alsa.pcm.sink"))
    server.sources.append(server._source("agents_null.monitor", NO_MODULE))
    refused(server)
    assert server.loads() == []  # ours is loaded: never a second one


def test_sink_owned_by_another_module_is_refused(server):
    server.modules[7] = ("module-loopback", "sink=" + SPEAKERS)
    server.sinks.append(server._sink("agents_null", 7))
    server.sources.append(server._source("agents_null.monitor", 7))
    refused(server)
    assert server.loads() == []


def test_monitor_with_another_owner_is_refused(server):
    server.add_null("agents_null")
    next(s for s in server.sources if s["name"] == "agents_null.monitor")["owner_module"] = NO_MODULE
    refused(server)


def test_non_null_factory_is_refused(server):
    server.add_null("agents_null")
    next(s for s in server.sinks if s["name"] == "agents_null")["properties"]["factory.name"] = "loopback"
    refused(server)


def test_plain_pulseaudio_without_factory_passes(server):
    server.add_null("agents_null")
    for s in server.sinks:
        s["properties"].pop("factory.name")
    assert audio.plan_audio(**MIC_REAL).env["PULSE_SINK"] == "agents_null"


# --- pactl failures (--mic real) ---------------------------------------------

def test_no_load_when_modules_listing_shows_ours_but_sinks_listing_times_out(server):
    server.add_null("agents_null")
    server.hang["sinks"] = 10
    for _ in range(2):
        refused(server)
    assert server.loads() == []


def test_failed_sinks_listing_never_loads(server):
    server.fail.add("sinks")
    refused(server)
    assert server.loads() == []


def test_undecodable_output_is_survived(server):
    server.add_null("agents_null")
    good = "".join(f"{i}\t{n}\t{a}\t\n" for i, (n, a) in server.modules.items()).encode()
    server.raw["modules"] = b"99\tmodule-x\tname=\xff\xfe\t\n" + good
    assert audio.plan_audio(**MIC_REAL).env["PULSE_SINK"] == "agents_null"
    server.raw["sinks"] = b"[\xff\xfe"
    refused(server)


@pytest.mark.parametrize("listing", [b"[null]", b"[1, \"x\"]", b"{}", b"[{\"name\": \"a\"}, null]"])
@pytest.mark.parametrize("key", ["sinks", "sources"])
def test_listing_with_non_objects_is_a_failed_listing(server, key, listing):
    server.add_null("agents_null")
    server.raw[key] = listing
    refused(server)
    assert server.loads() == []


def test_sink_without_properties_object_does_not_raise(server):
    server.add_null("agents_null")
    next(s for s in server.sinks if s["name"] == "agents_null")["properties"] = None
    assert audio.plan_audio(**MIC_REAL).env["PULSE_SINK"] == "agents_null"


def test_one_budget_for_all_of_setup(server):
    for key in ("modules", "sinks", "sources"):
        server.hang[key] = 0.25  # each answers, slowly
    start = time.monotonic()
    with pytest.raises(audio.AudioUnavailableError):
        audio.plan_audio(**MIC_REAL, budget=0.6)
    assert time.monotonic() - start < 0.6 + 0.2
    timeouts = [c[2] for c in server.calls]
    assert all(t <= 0.6 for t in timeouts) and timeouts == sorted(timeouts, reverse=True)


# --- inherited libpulse variables, with a real client ---------------------------

@pytest.mark.skipif(not (shutil.which("pactl") and shutil.which("pacat")),
                    reason="needs a PulseAudio client and server")
def test_libpulse_resolves_dont_reconnect_true(tmp_path):
    """A real libpulse client started with the launch's environment, under the
    hostile inheritance, carries node.dont-reconnect=true. It records (from a
    silent null-sink monitor made for this test) -- nothing plays, and no
    microphone is opened."""
    if subprocess.run(["pactl", "info"], capture_output=True).returncode != 0:
        pytest.skip("no PulseAudio server")
    name = "agents_test_prop"  # fixed: WirePlumber saves volume state per sink name
    mod = subprocess.run(["pactl", "load-module", "module-null-sink", f"sink_name={name}"],
                         capture_output=True, text=True)
    assert mod.returncode == 0, mod.stderr
    try:
        env = dict(os.environ, PULSE_PROP_OVERRIDE="node.dont-reconnect=false",
                   PULSE_PROP="node.dont-reconnect=false")
        plan = audio.AudioPlan(env={"PULSE_PROP": audio.DONT_RECONNECT,
                                    "PULSE_PROP_OVERRIDE": audio.DONT_RECONNECT})
        audio.apply_plan(plan, env, ["x"])
        env["PULSE_SOURCE"] = f"{name}.monitor"
        rec = subprocess.Popen(["pacat", "--record", "--raw", "--client-name=ca-test-prop"],
                               env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            found = None
            for _ in range(50):
                outs = json.loads(subprocess.run(["pactl", "-f", "json", "list", "source-outputs"],
                                                 capture_output=True, text=True).stdout or "[]")
                mine = [o for o in outs if o.get("properties", {}).get("application.process.id") == str(rec.pid)]
                if mine:
                    found = mine[0]["properties"].get("node.dont-reconnect")
                    break
                time.sleep(0.1)
        finally:
            rec.terminate()
            rec.wait(timeout=5)
        assert found == "true"
    finally:
        subprocess.run(["pactl", "unload-module", mod.stdout.strip()], capture_output=True)


