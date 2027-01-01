"""CLI entry point for chrome-agent.

Routes to operational commands (launch, status, attach, help, cleanup)
and one-shot CDP method calls (<instance> Domain.method '{"params": ...}').

Iteration 2: instance name routing, target specifiers, attach mode.

Usage: chrome-agent <command> [args...]
"""

import asyncio
import json
import os
import re
import sys

from .audio import AUDIO_CHOICES, MIC_CHOICES, describe as describe_audio


# Operational commands -- checked first during routing
OPERATIONAL_COMMANDS = {
    "launch", "status", "attach", "help", "cleanup", "stop", "guide", "completions",
    "save", "restore", "snapshots", "keep", "move", "human",
}

DISPLAY_CHOICES = ("virtual", "desktop")


# Target-selection flags and the resolution each one forces. Bare --target maps
# to None: "decide by shape", handled in one place by attach.resolve_target
# rather than guessed separately at each call site.
TARGET_FLAGS = {
    "--target": None,
    "--target-id": "id",
    "--target-index": "index",
    "--url": "url",
}


def _extract_flags(argv: list[str]) -> tuple[list[str], str | None, str | None]:
    """Extract the target-selection flags from argv before routing.

    Returns (remaining_args, target_spec, target_by), where target_by is "id",
    "index" or "url" for an explicit flag and None for bare --target (resolved
    by shape when the targets are known). Flags can appear anywhere in argv.
    """
    remaining = []
    seen: list[tuple[str, str]] = []
    i = 0
    while i < len(argv):
        if argv[i] in TARGET_FLAGS and i + 1 < len(argv):
            seen.append((argv[i], argv[i + 1]))
            i += 2
        else:
            remaining.append(argv[i])
            i += 1

    if len(seen) > 1:
        names = ", ".join(flag for flag, _ in seen)
        print(f"Error: specify only one target selector (got {names})", file=sys.stderr)
        sys.exit(1)

    if not seen:
        return remaining, None, None

    flag, spec = seen[0]
    return remaining, spec, TARGET_FLAGS[flag]


def _print_guide(args: list[str]) -> None:
    """Print the bundled agent guide (AGENTS.md), or just its path.

    The guide ships inside the package, so it is available from any install
    without a checkout. `--path` prints the file location instead of its
    contents, which is usually what an agent wants: reading the file with its
    own tools beats paging 20+ KB through stdout.
    """
    from importlib.resources import files

    guide = files("chrome_agent").joinpath("AGENTS.md")
    if "--path" in args:
        print(guide)
    else:
        print(guide.read_text(encoding="utf-8"), end="")


def _run_completions(args: list[str]) -> None:
    """Print shell completions, or the live data the completion draws on.

    `zsh` prints the completion function (ship it to a directory on $fpath as
    _chrome-agent, or source it after compinit). `instances` prints one
    `name:description` line per registered instance -- the format zsh's
    _describe consumes -- and is what the completion calls on every Tab, so the
    names offered are the ones actually registered rather than a snapshot.
    """
    if not args:
        print("Error: completions requires a shell or data name", file=sys.stderr)
        print("Usage: chrome-agent completions <zsh | instances>", file=sys.stderr)
        sys.exit(1)

    what = args[0]

    if what == "zsh":
        from importlib.resources import files

        script = files("chrome_agent").joinpath("completions.zsh")
        print(script.read_text(encoding="utf-8"), end="")
        return

    if what in ("methods", "events"):
        _print_protocol_completions(
            kind="commands" if what == "methods" else "events",
            instance_name=args[1] if len(args) > 1 else None,
        )
        return

    if what == "instances":
        from .instance_status import get_instance_status, placement_label

        for status in get_instance_status():
            if not status.alive:
                description = f"port {status.port} -- DEAD"
            else:
                count = len(status.targets)
                description = f"port {status.port} -- {count} tab{'' if count == 1 else 's'}"
                label = placement_label(status.placement)
                if label:
                    description += f", {label}"
            print(f"{status.name}:{description}")
        return

    if what == "snapshots":
        from .snapshot import list_versions

        latest = {}
        for version in list_versions():
            latest[version.name] = version
        for name, version in latest.items():
            info = version.info
            print(f"{name}:{info.get('tabs', 0)} tabs, port {info.get('port')}, saved {info.get('saved_at', '')[:16].replace('T', ' ')} UTC")
        return

    print(f"Error: unknown completions target: {what}", file=sys.stderr)
    print(
        "Usage: chrome-agent completions <zsh | instances | snapshots | methods | events> [<instance>]",
        file=sys.stderr,
    )
    sys.exit(1)


def _print_protocol_completions(*, kind: str, instance_name: str | None) -> None:
    """Print `Domain.member:description` lines for the live protocol.

    Read from the running browser rather than a bundled list, so the candidates
    match the protocol *this* Chrome implements -- including surface newer than
    any snapshot shipped with chrome-agent. Any live instance answers, since the
    schema is identical across instances of the same browser.

    The result is cached on disk, keyed by the browser version the registry
    already records -- so a hit needs no browser contact at all, and a Chrome
    upgrade invalidates it by changing the key. The fetch itself is only ~7 ms
    and would not justify a cache for Tab alone; what does is that zsh runs
    completion on every *keystroke* when autosuggestions use the completion
    strategy, so an uncached lookup means a process spawn and an HTTP round
    trip per character typed.

    Prints nothing and exits 0 when no browser is reachable -- at Tab time the
    right answer is no candidates, not an error in the middle of a command line.
    """
    from .protocol import fetch_protocol_schema

    resolved = _resolve_instance_for_protocol(instance_name=instance_name)
    if resolved is None:
        return
    port, browser_version = resolved

    cache = _protocol_cache_path(browser_version=browser_version, kind=kind)
    if cache is not None and cache.exists():
        try:
            sys.stdout.write(cache.read_text(encoding="utf-8"))
            return
        except OSError:
            pass  # unreadable cache is not a reason to fail; re-fetch below

    try:
        schema = fetch_protocol_schema(port=port)
    except (ConnectionError, RuntimeError, OSError):
        return

    lines = []
    for domain in schema.get("domains", []):
        name = domain.get("domain", "")
        for member in domain.get(kind, []):
            # _describe splits each line on its FIRST colon, so colons inside a
            # description are harmless; newlines are not -- a CDP description
            # can run to several lines, and each would read as its own bogus
            # candidate. Join rather than truncate to the first line: CDP wraps
            # its prose at arbitrary points, so a first-line cut ends mid
            # sentence and reads as a bug in the menu.
            description = " ".join((member.get("description") or "").split())
            lines.append(f"{name}.{member.get('name', '')}:{description}")

    text = "".join(f"{line}\n" for line in lines)
    sys.stdout.write(text)

    if cache is not None:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            # Write via a temp file in the same directory and rename, so a
            # completion racing this one never reads a half-written cache.
            temp = cache.with_name(f"{cache.name}.{os.getpid()}.tmp")
            temp.write_text(text, encoding="utf-8")
            os.replace(temp, cache)
        except OSError:
            pass  # a cache we cannot write is not an error worth surfacing


def _resolve_instance_for_protocol(
    *, instance_name: str | None
) -> tuple[int, str] | None:
    """Resolve to (port, browser_version), or None when nothing can answer.

    Any live instance will do when none is named: the protocol schema is a
    property of the browser build, not of the instance.
    """
    from .registry import enumerate_instances, lookup

    try:
        if instance_name is not None:
            info = lookup(instance_name=instance_name)
            return (info.port, info.browser_version) if info.alive else None
        for info in enumerate_instances():
            if info.alive:
                return info.port, info.browser_version
    except Exception:
        return None
    return None


def _protocol_cache_path(*, browser_version: str, kind: str):
    """Where the protocol completions for this browser build are cached.

    None when the registry has no version to key on -- better to re-fetch every
    time than to serve one browser's protocol under another's name.
    """
    import re
    from pathlib import Path

    if not browser_version:
        return None
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(
        os.path.expanduser("~"), ".cache"
    )
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", browser_version)
    return Path(base) / "chrome-agent" / f"protocol-{safe}-{kind}.txt"


def _print_static_usage() -> None:
    """Print static usage when no browser is available for protocol listing."""
    print("chrome-agent -- CLI for AI agents to control Chrome via CDP\n")
    print("Usage: chrome-agent <command> [args...]\n")
    print("Operational commands:")
    print("  launch [--display virtual|desktop] [--keep] [--headless] [--port PORT]")
    print("         [--audio silent|speakers] [--mic silent|real]")
    print("         [--fingerprint PATH] [--no-window-border] [--quiet-page] [--workspace N|spare]")
    print("         [--webgl software|card]  WebGL for a site that refuses a browser without it. Use software.")
    print("             Off by default. Chromium: \"SwiftShader is a high security risk due to JIT-ed code running")
    print("             in Chromium's GPU process\"; it \"is not intended for running untrusted content\".")
    print("             Use a throwaway browser, never one with a signed-in session.")
    print("         [-- CHROME_ARGS]                                       Launch Chrome")
    print("  status [<instance>]                                    List instances: display, owner, tabs")
    print("  status --unregistered                                  List chrome-agent browsers missing from the registry")
    print("  attach <instance> [+Event ...] [TARGET]                Attach for events")
    print("  help [<instance>] [Domain | Domain.method]             Protocol discovery")
    print("  stop <instance>                                        Stop a browser (its profile is deleted)")
    print("  stop <instance> --target-id ID                         Close one tab (or any TARGET selector)")
    print("  stop --orphans                                         Stop browsers whose agent session has exited")
    print("  keep <instance>                                        Release from its agent session: runs until stopped")
    print("  move <instance> --to desktop|virtual                   Move a browser between your screen and a virtual display")
    print("  cleanup                                                Remove stale instances")
    print("  cleanup --unregistered                                 Stop chrome-agent browsers missing from the registry")
    print("  save <instance>... | --all [--stop] [--as NAME]        Snapshot sessions (profile, tabs, cookies)")
    print("  restore [<name[@stamp]>...] [--all] [--any-port]       Bring saved sessions back")
    print("  restore <name[@stamp]> --as NEW                        Bring one back under a new name")
    print("  restore ... [--display virtual|desktop] [--keep]       From an agent: virtual display, owned (as launch)")
    print("  restore ... [--audio speakers] [--mic real]            Sound as for launch (silent by default)")
    print("  snapshots [list|show|rm|export-key|import-key]         Manage saved snapshots")
    print("  human <instance> <action> ... [--seed N] [--record FILE]   Act as a person: real input,")
    print("         human timing (move, click, scroll, type, paste, choose-file, key, read, ...)")
    print("  guide [--path]                                         Print this tool's agent guide")
    print("  completions <zsh|instances|methods|events> [<instance>]  Shell completion and its data")
    print()
    print("  --version, -V                                          Show version and exit")
    print()
    print("Instance patterns (quote them -- the shell expands an unquoted glob first):")
    print("  '<glob>'               Any instance argument may be a glob (*, ?, [abc])")
    print("                         status and stop act on every match;")
    print("                         attach, help and one-shots require it to match exactly one")
    print()
    print("Target selectors (TARGET -- pick one; usable on attach, stop and one-shots):")
    print("  --target SPEC          Tab number if SPEC is fewer than 8 digits, else a target-id prefix")
    print("  --target-id ID         Always a target-id prefix (the `id` or `full_id` from status)")
    print("  --target-index N       Always a tab number: the Nth tab on screen, as status numbers it")
    print("  --url SUBSTRING        The tab whose URL contains SUBSTRING")
    print()
    print("CDP one-shot commands:")
    print("  <instance> Domain.method '{\"param\": \"value\"}'         Send a single CDP command")
    print("  Domain.method '{\"param\": \"value\"}'                    (auto-selects instance)")
    print()
    print("Display and lifetime (see `chrome-agent guide`):")
    print("  Launched from an agent session (Claude Code, Codex), a browser goes on a virtual X")
    print("  display chrome-agent manages, and is stopped when that session ends. From your own")
    print("  terminal it goes on your desktop and runs until stopped. A service, cron or a detached")
    print("  script has no terminal: virtual display, runs until stopped. --display and --keep override;")
    print("  CHROME_AGENT_DISPLAY=virtual|desktop sets the default.")
    print()
    print("Sound: every browser starts with Chrome's audio output and input disabled (fake streams),")
    print("  wherever it is displayed. --audio speakers lets the user hear it; --mic real gives it")
    print("  the user's microphone (output then goes to a silent null sink). Only when the user asks.")
    print()
    print("Examples:")
    print("  chrome-agent launch --headless")
    print("  chrome-agent status")
    print("  chrome-agent attach mysite-01 +Page.loadEventFired")
    print("  chrome-agent mysite-01 Page.navigate '{\"url\": \"https://example.com\"}'")
    print("  chrome-agent help Page.navigate")
    print("  chrome-agent stop 'mysite-*'")


def _default_display() -> str:
    """Where a headed browser goes when ``--display`` is not given.

    ``CHROME_AGENT_DISPLAY`` wins when set. Otherwise a launch from an agent
    session goes on a managed virtual display, so it never lands on the
    user's screen and takes their focus; one from the user's own terminal
    goes on their desktop, as it always has. One that no terminal controls (a
    service, cron, a detached script) was not typed by anybody, and goes on a
    virtual display too: the user's services inherit their DISPLAY. An agent that already runs on a
    virtual display (``DISPLAY=:95`` with an Xvfb behind it) keeps using it,
    unless an older chrome-agent started it, open to every account.
    """
    from .desktop import virtual_display_server
    from .owner import has_terminal, is_agent_session

    chosen = os.environ.get("CHROME_AGENT_DISPLAY", "").strip().lower()
    if chosen:
        if chosen not in DISPLAY_CHOICES:
            print(f"Error: CHROME_AGENT_DISPLAY must be virtual or desktop, not {chosen!r}", file=sys.stderr)
            sys.exit(1)
        return chosen
    if not sys.platform.startswith("linux"):
        return "desktop"
    current = os.environ.get("DISPLAY")
    if not is_agent_session():
        if has_terminal() or (current and virtual_display_server(current)):
            return "desktop"  # i.e. the inherited DISPLAY; a script may have started a virtual one for itself
        return "virtual"
    from .virtual_display import is_open_to_others  # Linux only

    if current and virtual_display_server(current) and not is_open_to_others(current):
        return "desktop"  # i.e. the inherited DISPLAY, already a virtual one
    return "virtual"


def _restore_display() -> str | None:
    """Where a restored headed browser goes when ``--display`` is not given;
    None means where it was saved.

    The same rule as ``launch``: a restore made by an agent goes on a managed
    virtual display whatever display the snapshot was saved on -- restore is
    how agents get logged-in sessions back, so it must not put one on the
    user's screen either, nor may a service. A person restoring from their own terminal gets
    the session back where it was saved, as documented.
    ``CHROME_AGENT_DISPLAY`` overrides both.
    """
    from .owner import has_terminal, is_agent_session

    if os.environ.get("CHROME_AGENT_DISPLAY", "").strip() or (
        sys.platform.startswith("linux") and (is_agent_session() or not has_terminal())
    ):
        return _default_display()
    return None


def _parse_choice(args: list[str], i: int, choices: tuple[str, ...]) -> str:
    if i + 1 >= len(args) or args[i + 1] not in choices:
        print(f"Error: {args[i]} takes {' or '.join(choices)}", file=sys.stderr)
        sys.exit(1)
    return args[i + 1]


def _parse_display(args: list[str], i: int) -> str:
    if i + 1 >= len(args) or args[i + 1] not in DISPLAY_CHOICES:
        print("Error: --display takes virtual or desktop", file=sys.stderr)
        sys.exit(1)
    return args[i + 1]


async def _run_launch(args: list[str]) -> None:
    """Launch a browser with CDP enabled."""
    from .launcher import WEBGL_ARGS, BrowserNotFoundError, launch_browser
    from .owner import describe, find_owner

    fingerprint_path = None
    headless = False
    port_override = None
    window_border = True
    webgl = None
    quiet_page = False
    display = None
    keep = False
    workspace = None
    audio = mic = "silent"
    extra_args = []
    i = 0
    while i < len(args):
        if args[i] == "--":
            # Everything after -- is passed through to Chrome
            extra_args = args[i + 1:]
            break
        elif args[i] == "--display":
            display = _parse_display(args, i)
            i += 2
        elif args[i] == "--workspace":
            from .workspace import WorkspaceError, parse_workspace
            try:
                if i + 1 >= len(args):
                    raise WorkspaceError("--workspace takes a workspace number (0, 1, ...) or spare")
                workspace = parse_workspace(args[i + 1])
            except WorkspaceError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                sys.exit(1)
            i += 2
        elif args[i] == "--keep":
            keep = True
            i += 1
        elif args[i] == "--audio":
            audio = _parse_choice(args, i, AUDIO_CHOICES)
            i += 2
        elif args[i] == "--mic":
            mic = _parse_choice(args, i, MIC_CHOICES)
            i += 2
        elif args[i] == "--fingerprint" and i + 1 < len(args):
            fingerprint_path = args[i + 1]
            i += 2
        elif args[i] == "--headless":
            headless = True
            i += 1
        elif args[i] == "--webgl":
            webgl = _parse_choice(args, i, tuple(WEBGL_ARGS))
            i += 2
        elif args[i] == "--no-window-border":
            window_border = False
            i += 1
        elif args[i] == "--quiet-page":
            # Implies --no-window-border; recorded so one-shots refuse
            # page-observable commands (quiet.py). There is no way to allow
            # page script on a quiet-page instance.
            quiet_page = True
            window_border = False
            i += 1
        elif args[i] == "--port" and i + 1 < len(args):
            try:
                port_override = int(args[i + 1])
            except ValueError:
                print(f"Error: invalid port: {args[i + 1]}", file=sys.stderr)
                sys.exit(1)
            i += 2
        else:
            print(f"Error: unknown launch option: {args[i]}", file=sys.stderr)
            sys.exit(1)

    display = display or _default_display()
    owner = None if keep else find_owner()

    try:
        result = await launch_browser(
            port_override=port_override,
            fingerprint=fingerprint_path,
            headless=headless,
            extra_args=extra_args,
            window_border=window_border,
            **({"webgl": webgl} if webgl else {}),
            display=display,
            owner=owner,
            audio=audio,
            mic=mic,
            quiet_page=quiet_page,
            **({"workspace": workspace} if workspace is not None else {}),
        )
    except (BrowserNotFoundError, RuntimeError, TimeoutError, PermissionError) as exc:  # incl. VirtualDisplayError, WorkspaceError
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    from .desktop import virtual_display_server

    on_virtual = not headless and bool(result.display) and (
        display == "virtual" or virtual_display_server(result.display) is not None
    )
    where = "headless" if headless else f"{'virtual' if on_virtual else 'desktop'} {result.display or ''}".strip()
    if sys.stdout.isatty():
        print(f"Browser launched: {result.name}")
        print(f"  Port:    {result.port}")
        print(f"  PID:     {result.pid}")
        print(f"  Version: {result.browser_version}")
        print(f"  Display: {where}")
        print(f"  Audio:   {describe_audio(audio, mic)}")
        print(f"  Owner:   {describe(owner) + ' (stopped when it exits)' if owner else 'none -- runs until stopped'}")
        if quiet_page:
            print("  Quiet:   page untouched (no border/title/script); page script refused")
        if getattr(result, "placement", None) is not None:
            p = result.placement
            print(f"  Workspace: {p['workspace']} (asked {p['requested']})"
                  + ("; moved after it was shown (may have flashed)" if p["flash"] else "; placed before shown")
                  + ("" if p["focus_unchanged"] else "; FOCUS CHANGED")
                  + ("" if p["pointer_unchanged"] else "; POINTER MOVED"))
    else:
        report = {
            "name": result.name,
            "port": result.port,
            "pid": result.pid,
            "browser_version": result.browser_version,
            "display": None if headless else {
                "kind": "virtual" if on_virtual else "desktop", "display": result.display,
            },
            "owner": None if owner is None else {
                k: v for k, v in owner.items() if k in ("kind", "pid", "session")
            },
            "audio": {"output": audio, "mic": mic},
        }
        if quiet_page:
            report["quiet_page"] = True
        if getattr(result, "placement", None) is not None:
            report["placement"] = result.placement
        print(json.dumps(report))


def _run_status(args: list[str]) -> None:
    """List running browser instances and their targets."""
    from .instance_status import (
        format_status_json,
        format_status_text,
        get_instance_status,
    )
    from .registry import InstanceNotFoundError
    from .unregistered import describe, find_unregistered

    if "--unregistered" in args:
        found = find_unregistered()
        if not sys.stdout.isatty():
            print(json.dumps([b.to_dict() for b in found], indent=2))
        elif not found:
            print("No unregistered chrome-agent browsers")
        else:
            print(f"{len(found)} chrome-agent browser(s) not in the registry:")
            for browser in found:
                print(f"  {describe(browser)}")
            print("Stop them with: chrome-agent cleanup --unregistered")
        return

    instance_name = args[0] if args else None

    try:
        statuses = get_instance_status(
            instance_name=instance_name, order_tabs=True, visibility=True, passive_unowned=True,
        )
    except InstanceNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    # Browsers chrome-agent launched that fell out of the registry: invisible
    # below, unreachable by name, and never stopped with an owner. Reported as
    # a note (on stderr, so the JSON on stdout keeps its shape).
    unregistered = find_unregistered() if instance_name is None else []
    note = (
        f"Note: {len(unregistered)} chrome-agent browser(s) are running but not in the registry "
        f"(see chrome-agent status --unregistered; stop with chrome-agent cleanup --unregistered)"
        if unregistered else None
    )

    if not statuses and instance_name is None:
        print("No instances registered. Launch one with: chrome-agent launch")
        if note:
            print(note, file=sys.stderr)
        return

    if sys.stdout.isatty():
        print(format_status_text(statuses))
    else:
        print(format_status_json(statuses))
    if note:
        print(note, file=sys.stderr)


async def _run_attach(args: list[str], target_spec: str | None, target_by: str | None) -> None:
    """Attach to a browser instance for event observation."""
    from .attach import run_attach

    if not args:
        print("Error: attach requires an instance name", file=sys.stderr)
        print("Usage: chrome-agent attach <instance> [+Event ...]", file=sys.stderr)
        sys.exit(1)

    from .registry import (
        AmbiguousInstanceError,
        InstanceNotFoundError,
        resolve_instance_name,
    )

    try:
        instance_name = resolve_instance_name(name_or_pattern=args[0])
    except (AmbiguousInstanceError, InstanceNotFoundError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    subscriptions = [arg[1:] for arg in args[1:] if arg.startswith("+")]

    try:
        await run_attach(
            instance_name=instance_name,
            subscriptions=subscriptions,
            target_spec=target_spec,
            target_by=target_by,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


def _run_help(args: list[str]) -> None:
    """Protocol discovery / help.

    Disambiguation: if the first arg exists in the registry, treat it
    as an instance name. Otherwise treat it as a domain query.
    """
    from .protocol import discover_protocol

    if not args:
        try:
            discover_protocol()
        except ConnectionError:
            _print_static_usage()
        return

    # Try to disambiguate: is args[0] an instance name or a domain query?
    instance_name = None
    query = None

    from .registry import AmbiguousInstanceError, resolve_instance_name

    try:
        # Resolves a literal name or a single-match glob; a pattern matching
        # several instances is an error rather than a silent pick, even though
        # the protocol schema is identical across them.
        instance_name = resolve_instance_name(name_or_pattern=args[0])
        query = args[1] if len(args) > 1 else None
    except AmbiguousInstanceError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception:
        # Not in registry -- treat as domain query
        query = args[0]

    try:
        discover_protocol(instance_name=instance_name, query=query)
    except ConnectionError:
        # A query was given (a Domain/method to look up), but no browser could
        # answer it. Emit a clear, actionable error instead of silently falling
        # through to the generic usage banner.
        if instance_name:
            print(f"Error: browser for instance '{instance_name}' is not responding", file=sys.stderr)
        else:
            print(
                "Error: no running browser to query for protocol help. "
                "Start one with: chrome-agent launch",
                file=sys.stderr,
            )
        sys.exit(1)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


STOP_USAGE = ("chrome-agent stop <instance> "
              "[--target-id ID | --target SPEC | --target-index N | --url SUBSTRING]")


def _run_stop(args: list[str], target_spec: str | None, target_by: str | None) -> None:
    """Stop one or more browser instances, or close a specific tab.

    The instance argument may be a glob pattern, in which case every matching
    instance is stopped -- the matched names are printed first, so a broad
    pattern leaves a record of what it swept up. A target selector closes one
    tab, which is only meaningful against a single browser, so it is refused
    when the pattern matches several.
    """
    from .registry import InstanceNotFoundError, resolve_instance_names, stop

    if "--orphans" in args:
        if len(args) > 1 or target_spec is not None:
            print("Error: stop --orphans takes no instance or target", file=sys.stderr)
            sys.exit(1)
        _stop_orphans()
        return

    if not args:
        print("Error: stop requires an instance name", file=sys.stderr)
        print(f"Usage: {STOP_USAGE}", file=sys.stderr)
        sys.exit(1)

    # Exactly one positional argument: the instance. Anything else is refused
    # before a single instance is looked at. Ignoring it is how
    # `stop INSTANCE TABID` once stopped the whole browser -- deleting its
    # profile and an unsaved signed-in session with it -- when the caller
    # meant to close one tab. A tab is named only by a selector flag.
    if len(args) > 1:
        extra = args[1:]
        print(f"Error: stop takes one instance and no other arguments; got {' '.join(extra)!r}. "
              "Nothing was stopped.", file=sys.stderr)
        if len(extra) == 1 and extra[0] in TARGET_FLAGS:
            print(f"{extra[0]} needs a value.", file=sys.stderr)
        elif len(extra) == 1 and not extra[0].startswith("-"):
            print(f"To close one tab: chrome-agent stop {args[0]} --target-id {extra[0]}", file=sys.stderr)
        print(f"Usage: {STOP_USAGE}", file=sys.stderr)
        sys.exit(1)

    try:
        matched = resolve_instance_names(name_or_pattern=args[0])
    except InstanceNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    if len(matched) > 1:
        if target_spec is not None:
            names = ", ".join(matched)
            print(
                f"Error: a target selector closes one tab, but pattern "
                f"'{args[0]}' matches {len(matched)} instances: {names}",
                file=sys.stderr,
            )
            sys.exit(1)
        print(f"Pattern '{args[0]}' matched {len(matched)} instances:")
        print(f"  {', '.join(matched)}")
        failures = 0
        for name in matched:
            try:
                print(stop(instance_name=name))
            except Exception as exc:
                print(f"Error stopping {name}: {exc}", file=sys.stderr)
                failures += 1
        if failures:
            sys.exit(1)
        return

    instance_name = matched[0]

    # If a target specifier was provided, resolve it to a target ID
    resolved_target_id = None
    if target_spec is not None:
        from .attach import resolve_page_target
        from .cdp_client import CDPClient, get_ws_url
        from .registry import lookup

        try:
            info = lookup(instance_name=instance_name)
        except InstanceNotFoundError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)

        async def _resolve():
            browser_ws = get_ws_url(port=info.port, target_type="browser")
            async with CDPClient(ws_url=browser_ws) as cdp:
                # The quiet keyword only for a quiet-page instance: a default
                # instance resolves exactly as before.
                quiet = {"quiet": instance_name} if info.quiet_page else {}
                return await resolve_page_target(cdp, target_spec, target_by, **quiet)

        import asyncio
        try:
            resolved_target_id = asyncio.run(_resolve())
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)

    try:
        result = stop(instance_name=instance_name, target_id=resolved_target_id)
        print(result)
    except InstanceNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


def _stop_orphans() -> None:
    """Stop every instance whose owning agent session has exited.

    The supervisor normally does this on its own within seconds; this is the
    manual sweep for when it could not (its process was killed). Only a
    definite "owner gone" counts -- an owner that cannot be checked from here
    (it ran in another PID namespace) is left alone.
    """
    from .instance_status import get_instance_status
    from .owner import describe
    from .registry import stop

    orphans = [s for s in get_instance_status() if s.orphaned]
    if not orphans:
        print("No orphaned instances (every running instance's owner is still there, or it has none)")
        return
    print(f"Stopping {len(orphans)} orphaned instance(s):")
    failures = 0
    for status in orphans:
        print(f"  {status.name} (owner {describe(status.owner)} has exited)")
        try:
            print(f"  {stop(instance_name=status.name)}")
        except Exception as exc:
            print(f"Error stopping {status.name}: {exc}", file=sys.stderr)
            failures += 1
    if failures:
        sys.exit(1)


def _stop_unregistered() -> None:
    """Stop every browser on a chrome-agent profile that the registry lacks.

    Each is verified again (pid, start time, profile) right before it is
    signalled; its stale supervisors are stopped first, then the browser,
    then its profile directory is removed.
    """
    from .unregistered import describe, find_unregistered, stop_unregistered

    found = find_unregistered()
    if not found:
        print("No unregistered chrome-agent browsers")
        return
    print(f"Stopping {len(found)} chrome-agent browser(s) not in the registry:")
    failures = 0
    for browser in found:
        print(f"  {describe(browser)}")
        try:
            message = stop_unregistered(browser)
        except Exception as exc:
            message = f"Error: {exc}"
        print(f"    {message}")
        if not message.startswith("Stopped"):
            failures += 1
    if failures:
        sys.exit(1)


def _run_keep(args: list[str]) -> None:
    """Release instances from their agent session, so they run until stopped."""
    from .owner import describe
    from .registry import InstanceNotFoundError, resolve_instance_names, set_owner

    if not args:
        print("Error: keep requires an instance name", file=sys.stderr)
        print("Usage: chrome-agent keep <instance|glob>", file=sys.stderr)
        sys.exit(1)
    try:
        names = resolve_instance_names(name_or_pattern=args[0])
    except InstanceNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    for name in names:
        previous = set_owner(instance_name=name, owner=None)
        if previous:
            print(f"Kept {name}: no longer tied to {describe(previous)}; it runs until stopped")
        else:
            print(f"{name} has no owner already; it runs until stopped")


def _run_move(args: list[str]) -> None:
    """Move a running browser between the user's desktop and a virtual display."""
    from .registry import InstanceNotFoundError, resolve_instance_name
    from .snapcrypto import SnapshotKeyError
    from .snapshot import SnapshotError, move_instance
    from .virtual_display import VirtualDisplayError

    to = None
    names = []
    i = 0
    while i < len(args):
        if args[i] == "--to" and i + 1 < len(args):
            to = args[i + 1]
            i += 2
        elif args[i].startswith("-"):
            print(f"Error: unknown move option: {args[i]}", file=sys.stderr)
            sys.exit(1)
        else:
            names.append(args[i])
            i += 1
    if len(names) != 1 or to not in DISPLAY_CHOICES:
        print("Usage: chrome-agent move <instance> --to desktop|virtual", file=sys.stderr)
        sys.exit(1)
    try:
        name = resolve_instance_name(name_or_pattern=names[0])
        report = move_instance(name, to)
    except (InstanceNotFoundError, SnapshotError, SnapshotKeyError, VirtualDisplayError,
            RuntimeError, TimeoutError, ConnectionError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    where = f"virtual display {report['display']}" if to == "virtual" else "the desktop"
    if sys.stdout.isatty():
        print(f"Moved {report['name']} to {where} (port {report['port']}, {report['tabs']} tabs)")
        for warning in report["warnings"]:
            print(f"  warning: {warning}")
    else:
        # The snapshot it went through is already deleted; do not name it.
        print(json.dumps({"moved": report["name"], "to": to,
                          **{k: v for k, v in report.items() if k != "snapshot"}}))


def _run_cleanup(args: list[str] | None = None) -> None:
    """Clean up stale instances and session directories.

    ``--unregistered`` instead stops the browsers running on chrome-agent
    profiles that are missing from the registry (see unregistered.py).
    """
    from .launcher import cleanup_sessions

    args = args or []
    if args == ["--unregistered"]:
        _stop_unregistered()
        return
    if args:
        print("Usage: chrome-agent cleanup [--unregistered]", file=sys.stderr)
        sys.exit(1)

    removed = cleanup_sessions()
    if removed:
        print(f"Cleaned up {len(removed)} stale instance(s): {', '.join(removed)}")
    else:
        print("No stale instances found")
    if sys.platform == "win32":
        return  # no virtual displays there
    from .virtual_display import rearm_keepers
    rearmed = rearm_keepers()
    if rearmed:
        print(f"Re-armed the keeper of virtual display(s) {', '.join(rearmed)} "
              f"(each is removed once no browser uses it)")


# ---------------------------------------------------------------------------
# Session snapshots: save / restore / snapshots
# ---------------------------------------------------------------------------

def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def _human_age(version) -> str:
    from .snapshot import version_age

    seconds = int(version_age(version).total_seconds())
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def _local_time(iso: str) -> str:
    from datetime import datetime

    return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M")


def _print_tabs(state: dict, indent: str = "  ") -> None:
    windows = state.get("windows", [])
    for w, window in enumerate(windows):
        if len(windows) > 1:
            print(f"{indent}window {w + 1}:")
        for tab in window["tabs"]:
            mark = "*" if tab.get("active") else " "
            title = tab.get("title") or ""
            print(f"{indent}{mark} {title[:50]:50}  {tab['url'][:90]}")


def _confirm(prompt: str) -> bool:
    try:
        return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _run_save(args: list[str]) -> None:
    """Save running instances as snapshots."""
    from .registry import InstanceNotFoundError, enumerate_instances, resolve_instance_names
    from .snapcrypto import SnapshotKeyError
    from .snapshot import (
        SnapshotError,
        latest_version,
        plan_save,
        read_state,
        save_instance,
        write_batch,
    )

    save_all = stop = False
    decision = None
    snapshot_name = None
    patterns = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--all":
            save_all = True
        elif arg == "--stop":
            stop = True
        elif arg in ("--overwrite", "--keep-both"):
            if decision and decision != arg:
                print("Error: --overwrite and --keep-both are mutually exclusive", file=sys.stderr)
                sys.exit(1)
            decision = arg
        elif arg == "--as" and i + 1 < len(args):
            snapshot_name = args[i + 1]
            i += 1
        elif arg.startswith("-"):
            print(f"Error: unknown save option: {arg}", file=sys.stderr)
            sys.exit(1)
        else:
            patterns.append(arg)
        i += 1

    if save_all == bool(patterns):
        print("Error: name the instance(s) to save, or pass --all", file=sys.stderr)
        print("Usage: chrome-agent save <instance|glob>... [--stop] [--as NAME] [--overwrite|--keep-both]", file=sys.stderr)
        print("       chrome-agent save --all [--stop] [--overwrite|--keep-both]", file=sys.stderr)
        sys.exit(1)

    if save_all:
        names = [i.name for i in enumerate_instances() if i.alive]
        if not names:
            print("No running instances to save.")
            return
    else:
        names = []
        for pattern in patterns:
            try:
                names += [n for n in resolve_instance_names(name_or_pattern=pattern) if n not in names]
            except InstanceNotFoundError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                sys.exit(1)
    if snapshot_name and len(names) > 1:
        print("Error: --as names a single snapshot, but several instances were selected", file=sys.stderr)
        sys.exit(1)

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    saved, failures = [], 0
    for name in names:
        target_name = snapshot_name or name
        try:
            plan = plan_save(name)
            existing = latest_version(target_name)
            replace = None
            if existing is not None:
                if decision == "--overwrite":
                    replace = existing
                elif decision is None and interactive:
                    print(f"\n{target_name} already has a snapshot, saved {_local_time(existing.info['saved_at'])} "
                          f"({_human_age(existing)}, {existing.info.get('mode')}):")
                    try:
                        _print_tabs(read_state(existing), indent="    ")
                    except (SnapshotKeyError, OSError) as exc:
                        print(f"    (tabs unreadable: {exc})")
                    if _confirm(f"Overwrite it? (No keeps both, as timestamped versions)"):
                        replace = existing
            version = save_instance(plan, stop=stop, snapshot_name=snapshot_name, replace=replace)
        except (SnapshotError, SnapshotKeyError, InstanceNotFoundError, ConnectionError, RuntimeError) as exc:
            print(f"Error saving {name}: {exc}", file=sys.stderr)
            failures += 1
            continue
        saved.append(version)
        info = version.info
        what = "replaced previous" if replace else ("kept previous too" if existing else "new")
        if sys.stdout.isatty():
            print(f"Saved {name} -> {version.ref}  ({info['tabs']} tabs, {info['cookies']} cookies, "
                  f"{_human_size(info['size_bytes'])}, {info['mode']}{', browser stopped' if stop else ''}; {what})")
        else:
            print(json.dumps({"instance": name, "snapshot": version.ref, "replaced": bool(replace),
                              **{k: info[k] for k in ("tabs", "cookies", "size_bytes", "mode", "port")}}))

    if save_all and saved:
        write_batch(saved)
        if sys.stdout.isatty():
            print(f"\nSaved {len(saved)} of {len(names)} instance(s). Restore them all with: chrome-agent restore --all")
    if failures:
        sys.exit(1)


def _run_restore(args: list[str]) -> None:
    """Restore snapshots as running instances."""
    from .snapcrypto import SnapshotKeyError
    from .snapshot import (
        SnapshotError,
        batch_versions,
        latest_batch,
        list_versions,
        resolve_refs,
        restore_version,
    )

    restore_all = here = any_port = replace_profile = start_display = keep = False
    reattach = True
    desktop_mode = None
    display = None
    audio = mic = "silent"
    new_name = None
    refs = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--all":
            restore_all = True
        elif arg == "--here":
            here = True
        elif arg == "--any-port":
            any_port = True
        elif arg == "--no-reattach":
            reattach = False
        elif arg == "--replace-profile":
            replace_profile = True
        elif arg == "--start-display":
            start_display = True
        elif arg == "--display":
            display = _parse_display(args, i)
            i += 1
        elif arg == "--keep":
            keep = True
        elif arg == "--audio":
            audio = _parse_choice(args, i, AUDIO_CHOICES)
            i += 1
        elif arg == "--mic":
            mic = _parse_choice(args, i, MIC_CHOICES)
            i += 1
        elif arg == "--desktop" and i + 1 < len(args) and args[i + 1] in ("saved", "terminal"):
            desktop_mode = args[i + 1]
            i += 1
        elif arg == "--as":
            if i + 1 >= len(args) or args[i + 1].startswith("-") or not args[i + 1].strip():
                print("Error: --as needs the name to restore the session under", file=sys.stderr)
                sys.exit(1)
            new_name = args[i + 1]
            i += 1
        elif arg.startswith("-"):
            print(f"Error: unknown restore option: {arg}", file=sys.stderr)
            sys.exit(1)
        else:
            refs.append(arg)
        i += 1

    if new_name and (restore_all or not refs):
        print("Error: --as renames a single session; name the snapshot to restore", file=sys.stderr)
        sys.exit(1)

    cwd = os.getcwd()
    try:
        if restore_all:
            if refs:
                print("Error: --all restores the last `save --all` batch; do not also name snapshots", file=sys.stderr)
                sys.exit(1)
            batch = latest_batch()
            if batch is None:
                print("Error: no `save --all` batch found. Restore by name: chrome-agent restore <name>", file=sys.stderr)
                sys.exit(1)
            versions = batch_versions(batch)
            desktop_mode = desktop_mode or "saved"
        elif refs:
            versions = []
            for ref in refs:
                versions += [v for v in resolve_refs(ref) if v not in versions]
            desktop_mode = desktop_mode or "terminal"
        else:
            here = True
            latest = {}
            for v in list_versions():
                latest[v.name] = v
            versions = list(latest.values())
            desktop_mode = desktop_mode or "terminal"
        if here:
            versions = [v for v in versions if v.info.get("origin_dir") == cwd]
        if new_name and len(versions) > 1:
            print(f"Error: --as renames a single session, but {len(versions)} snapshots matched: "
                  f"{', '.join(v.ref for v in versions)}", file=sys.stderr)
            sys.exit(1)
    except SnapshotError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    if not versions:
        print(f"Error: no snapshots {'in that batch ' if restore_all else ''}were launched from {cwd}"
              if here else "Error: nothing to restore", file=sys.stderr)
        print("See what is saved with: chrome-agent snapshots", file=sys.stderr)
        sys.exit(1)

    # Ascending desktop order, so dynamic workspaces fill in as they would
    # have been (see desktop.py); windows with no recorded desktop go last.
    versions.sort(key=lambda v: (v.info.get("desktop") is None, v.info.get("desktop") or 0, v.name))

    # Placement and ownership follow the caller, exactly as for launch: an
    # agent's restore goes on a virtual display and belongs to its session
    # (--display desktop / --keep say otherwise); a person's comes back
    # where it was saved and runs until stopped.
    from .owner import describe, find_owner

    display = display or _restore_display()
    owner = None if keep else find_owner()

    failures = 0
    for version in versions:
        try:
            report = restore_version(
                version, any_port=any_port, desktop_mode=desktop_mode, reattach=reattach,
                replace_profile=replace_profile, start_display=start_display,
                instance_name=new_name, display=display, owner=owner, audio=audio, mic=mic,
            )
        except (SnapshotError, SnapshotKeyError, RuntimeError, TimeoutError, ConnectionError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            failures += 1
            continue
        if sys.stdout.isatty():
            on = f", on virtual display {report['display']}" if report.get("display") else ""
            print(f"Restored {report['snapshot']} as {report['name']} on port {report['port']} "
                  f"({report['tabs']} tabs, {report['windows']} window(s), {report['cookies']} cookies{on})")
            if report.get("owner"):
                print(f"  owner: {describe(report['owner'])} (stopped when it exits; --keep to keep it)")
            for warning in report["warnings"]:
                print(f"  warning: {warning}")
            for sub in report["subscriptions"]:
                print(f"  observer {sub['status']}: {sub['command']}")
        else:
            print(json.dumps(report))
    if failures:
        sys.exit(1)


def _run_snapshots(args: list[str]) -> None:
    """List, inspect and delete snapshots; back up the encryption key."""
    from .snapcrypto import SnapshotKeyError, export_key, import_key
    from .snapshot import (
        SnapshotError,
        list_versions,
        parse_age,
        read_state,
        remove_version,
        resolve_refs,
        snapshot_root,
        version_age,
    )

    sub = args[0] if args else "list"
    rest = args[1:]
    if sub not in ("list", "show", "rm", "export-key", "import-key"):
        sub, rest = "list", args  # `snapshots <glob>` lists

    try:
        if sub == "list":
            versions = list_versions(pattern=rest[0] if rest else None)
            if not sys.stdout.isatty():
                print(json.dumps([{"snapshot": v.ref, **v.info} for v in versions]))
                return
            if not versions:
                print("No snapshots saved. Save one with: chrome-agent save <instance>")
                return
            latest = {}
            for v in versions:
                latest[v.name] = v.stamp
            home = os.path.expanduser("~")
            for v in versions:
                info = v.info
                origin = (info.get("origin_dir") or "?").replace(home, "~", 1)
                mark = " " if latest[v.name] == v.stamp else "-"
                print(f"{mark} {v.ref:52} {_local_time(info['saved_at'])} ({_human_age(v):>7})  "
                      f"{info.get('tabs', 0):>3} tabs  {_human_size(info.get('size_bytes', 0)):>9}  "
                      f"port {info.get('port')}  {info.get('mode', '')}  {origin}")
            total = sum(v.info.get("size_bytes", 0) for v in versions)
            print(f"\n{len(versions)} snapshot version(s), {_human_size(total)} in {snapshot_root()}")
            if any(latest[v.name] != v.stamp for v in versions):
                print("('-' marks an older version; restoring by name uses the latest)")
            return

        if sub == "show":
            if not rest:
                print("Usage: chrome-agent snapshots show <name[@stamp]>", file=sys.stderr)
                sys.exit(1)
            for version in resolve_refs(rest[0]):
                state = read_state(version)
                info = version.info
                print(f"{version.ref}")
                print(f"  saved     {_local_time(info['saved_at'])} ({_human_age(version)}), {info.get('mode')}")
                print(f"  instance  {state['instance']} on port {state['port']}, {state.get('browser_version')}")
                print(f"  origin    {state.get('origin_dir')}")
                if state.get("profile_override"):
                    print(f"  profile   {state['profile_override']} (custom --user-data-dir)")
                launch = state.get("launch", {})
                flags = " ".join(launch.get("chrome_args", [])) or "(none)"
                print(f"  launch    {'headless' if launch.get('headless') else 'headed'}, "
                      f"border {'on' if launch.get('window_border') else 'off'}, flags: {flags}")
                virtual = launch.get("virtual_display")
                if virtual:
                    print(f"  display   {virtual['display']} (virtual: {' '.join(virtual['server'])})")
                desks = sorted(set(state.get("desktops", {}).values()))
                if desks:
                    print(f"  desktop   {', '.join(str(d + 1) for d in desks)} (1-based)")
                print(f"  size      {_human_size(info.get('size_bytes', 0))} "
                      f"({info.get('profile_files')} profile files, {len(state.get('cookies', []))} cookies)")
                print("  tabs (* = active):")
                _print_tabs(state, indent="    ")
                subs = state.get("subscriptions", [])
                if subs:
                    print("  observers:")
                    for s in subs:
                        if s.get("wrapper"):
                            how = f"writes {s['stdout']}" if s.get("stdout") else "output was piped"
                            print(f"    (in a shell, {how}) {' '.join(s['wrapper']['argv'])[:200]}")
                        else:
                            out = f" >> {s['stdout']}" if s.get("stdout") else "  (output was piped)"
                            print(f"    chrome-agent {' '.join(s['argv'])}{out}")
            return

        if sub == "rm":
            yes = "--yes" in rest or "-y" in rest
            older = None
            refs = []
            j = 0
            while j < len(rest):
                if rest[j] in ("--yes", "-y"):
                    pass
                elif rest[j] == "--older-than" and j + 1 < len(rest):
                    older = parse_age(rest[j + 1])
                    j += 1
                else:
                    refs.append(rest[j])
                j += 1
            if not refs and older is None:
                print("Usage: chrome-agent snapshots rm <name|name@stamp|glob>... [--older-than AGE] [--yes]", file=sys.stderr)
                sys.exit(1)
            if refs:
                victims = []
                for ref in refs:
                    name, _, stamp = ref.partition("@")
                    matches = [v for v in list_versions(pattern=name) if not stamp or v.stamp == stamp]
                    if not matches:
                        raise SnapshotError(f"No snapshot matches '{ref}'")
                    victims += [v for v in matches if v not in victims]
            else:
                victims = list_versions()
            if older is not None:
                victims = [v for v in victims if version_age(v) > older]
            if not victims:
                print("Nothing to delete.")
                return
            print(f"{'Deleting' if yes else 'Will delete'} {len(victims)} snapshot version(s):")
            for v in victims:
                print(f"  {v.ref}  ({_local_time(v.info['saved_at'])}, {v.info.get('tabs')} tabs, "
                      f"{_human_size(v.info.get('size_bytes', 0))})")
            if not yes:
                if not (sys.stdin.isatty() and sys.stdout.isatty()):
                    print("Error: deleting snapshots needs --yes when not run interactively", file=sys.stderr)
                    sys.exit(1)
                if not _confirm("Delete these?"):
                    print("Nothing deleted.")
                    return
            for v in victims:
                remove_version(v)
            print(f"Deleted {len(victims)} snapshot version(s).")
            return

        if sub == "export-key":
            print(export_key())
            return

        if sub == "import-key":
            text = sys.stdin.read()
            import_key(text, replace="--replace" in rest)
            print("Snapshot key stored in the OS keyring.")
            return
    except (SnapshotError, SnapshotKeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


def _params_as_typed(method: str) -> dict | None:
    """The JSON object after ``method`` on this command's own command line, or None.

    Windows gives a program one string, which it cuts into arguments itself, and there a double quote only holds
    words together. PowerShell 5 hands over '{"expression": "1 + 1"}' without protecting its quotes, so the argument
    arrives in pieces and without them; the string still has it whole.
    """
    from .windows import own_command_line
    return _object_in(own_command_line().partition(method)[2])


def _object_in(line: str) -> dict | None:
    text = line[line.find("{"):line.rfind("}") + 1]
    for candidate in (text, text.replace('\\"', '"')):  # with the backslashes that people add for PowerShell
        try:
            found = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(found, dict):
            return found
    return None


async def _run_cdp_one_shot(
    instance_name: str | None,
    method: str,
    params_str: str | None,
    target_spec: str | None,
    target_by: str | None,
) -> None:
    """Send a single CDP command via browser-level WS + Target.attachToTarget."""
    from .attach import AmbiguousTargetError, TargetNotFoundError
    from .cdp_client import CDPClient, get_ws_url
    from .errors import CDPError

    # Resolve instance
    if instance_name is not None:
        from .registry import (
            AmbiguousInstanceError,
            InstanceNotFoundError,
            lookup,
            resolve_instance_name,
        )
        try:
            resolved = resolve_instance_name(name_or_pattern=instance_name)
            info = lookup(instance_name=resolved)
        except (AmbiguousInstanceError, InstanceNotFoundError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        port = info.port
        quiet_name = resolved if info.quiet_page else None
    else:
        # Default instance resolution: auto-select single live instance
        from .registry import enumerate_instances
        instances = enumerate_instances()
        live = [i for i in instances if i.alive]
        if len(live) == 0:
            print("Error: no instances registered. Launch one with: chrome-agent launch", file=sys.stderr)
            sys.exit(1)
        elif len(live) > 1:
            names = ", ".join(i.name for i in live)
            print(f"Error: multiple instances running. Specify one: {names}", file=sys.stderr)
            sys.exit(1)
        port = live[0].port
        quiet_name = live[0].name if live[0].quiet_page else None

    # Parse params
    params = None
    if params_str is not None:
        try:
            params = json.loads(params_str)
        except json.JSONDecodeError as exc:
            params = _params_as_typed(method) if sys.platform == "win32" else None
            if params is None:
                print(f"Error: invalid JSON parameters: {exc}", file=sys.stderr)
                sys.exit(1)
        if not isinstance(params, dict):
            print("Error: parameters must be a JSON object", file=sys.stderr)
            sys.exit(1)

    # A --quiet-page instance: refuse what a page could notice, before any
    # connection is made (quiet.py).
    if quiet_name is not None:
        from .attach import _uses_numbers
        from .quiet import QuietPageRefusal, check, tab_number_refusal
        try:
            check(method, quiet_name, params)
            if target_spec is not None and _uses_numbers(target_spec, target_by):
                raise QuietPageRefusal(tab_number_refusal(quiet_name))
        except QuietPageRefusal as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)

    # Connect to browser-level WebSocket
    try:
        browser_ws_url = get_ws_url(port=port, target_type="browser")
    except (ConnectionError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    try:
        async with CDPClient(ws_url=browser_ws_url) as cdp:
            # Resolve target
            from .attach import resolve_page_target
            from .errors import NoPageError
            try:
                quiet = {"quiet": quiet_name} if quiet_name else {}
                target_id = await resolve_page_target(cdp, target_spec, target_by, **quiet)
            except NoPageError:
                print("Error: no page targets in browser", file=sys.stderr)
                sys.exit(1)

            # Create isolated session
            session_result = await cdp.send(
                method="Target.attachToTarget",
                params={"targetId": target_id, "flatten": True},
            )
            session_id = session_result["sessionId"]

            try:
                result = await cdp.send(
                    method=method,
                    params=params,
                    session_id=session_id,
                )
                print(json.dumps(result, indent=2))
            finally:
                try:
                    await cdp.send(
                        method="Target.detachFromTarget",
                        params={"sessionId": session_id},
                    )
                except Exception:
                    pass

    except (AmbiguousTargetError, TargetNotFoundError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    except CDPError as exc:
        print(f"CDP error {exc.code}: {exc.message}", file=sys.stderr)
        sys.exit(1)
    except ConnectionError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


# A CDP method: a capitalised domain, a dot, a lowercase-first identifier.
_CDP_METHOD = re.compile(r"^[A-Z][A-Za-z0-9]*\.[a-z][A-Za-z0-9]*$")


def _looks_like_method(arg: str) -> bool:
    """Whether an argument reads as a CDP Domain.method (PascalCase domain, one dot)."""
    return (
        "." in arg
        and arg.count(".") == 1
        and arg.split(".")[0].isidentifier()
        and arg.split(".")[0][:1].isupper()
    )


def main() -> None:
    """CLI entry point."""
    if sys.platform == "win32":
        # Output that goes to a file or a pipe gets the code page of the computer there, which cannot write
        # every character of the guide, or of a page.
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            if stream is not None:
                stream.reconfigure(encoding="utf-8")

    # Phase 0: Extract the target-selection flags before routing
    args, target_spec, target_by = _extract_flags(sys.argv[1:])

    if args and args[0] in ("--version", "-V"):
        from . import __version__
        print(f"chrome-agent {__version__}")
        sys.exit(0)

    if not args or args[0] in ("-h", "--help"):
        _print_static_usage()
        sys.exit(0)

    command = args[0]
    rest = args[1:]

    # `human` came after instances could already be named "human": for such
    # an instance, `chrome-agent human Domain.method` stays a one-shot to it,
    # as it was before the subcommand existed.
    shadowed_instance = False
    if command == "human" and rest and _CDP_METHOD.match(rest[0]):
        from .registry import enumerate_instances
        names = {i.name for i in enumerate_instances(probe_ports=False)}
        # Only when "human" is an instance and the next argument is a CDP
        # method, not itself an instance (instance names may contain dots).
        shadowed_instance = "human" in names and rest[0] not in names

    # Route operational commands first
    if command in OPERATIONAL_COMMANDS and not shadowed_instance:
        if command == "launch":
            asyncio.run(_run_launch(args=rest))
        elif command == "status":
            _run_status(args=rest)
        elif command == "attach":
            asyncio.run(_run_attach(args=rest, target_spec=target_spec, target_by=target_by))
        elif command == "help":
            _run_help(args=rest)
        elif command == "stop":
            _run_stop(args=rest, target_spec=target_spec, target_by=target_by)
        elif command == "cleanup":
            _run_cleanup(args=rest)
        elif command == "guide":
            _print_guide(args=rest)
        elif command == "completions":
            _run_completions(args=rest)
        elif command == "save":
            _run_save(args=rest)
        elif command == "restore":
            _run_restore(args=rest)
        elif command == "snapshots":
            _run_snapshots(args=rest)
        elif command == "keep":
            _run_keep(args=rest)
        elif command == "move":
            _run_move(args=rest)
        elif command == "human":
            from .human.cli import run_human
            run_human(args=rest, target_spec=target_spec, target_by=target_by)
        return

    # Disambiguate "instance name" vs "bare Domain.method":
    #   - Registered instance names (e.g. from a directory basename like
    #     "aroundchicago.tech-01") may contain dots, so a naive "." check
    #     misroutes them as CDP methods.
    #   - Resolve by checking the registry first. If the first arg matches a
    #     known instance, route as instance. Otherwise, apply the
    #     Domain.method heuristic (PascalCase domain + dot + camelCase method).
    #   - A glob pattern is always an instance argument: method names are not
    #     globbable, so a wildcard is unambiguous intent to select instances.
    from .registry import enumerate_instances, is_pattern

    known_instances = {i.name for i in enumerate_instances()}
    is_known_instance = command in known_instances or is_pattern(command)
    looks_like_method = _looks_like_method(command)

    if not is_known_instance and looks_like_method:
        method = command
        params_str = rest[0] if rest else None
        asyncio.run(_run_cdp_one_shot(
            instance_name=None,
            method=method,
            params_str=params_str,
            target_spec=target_spec,
            target_by=target_by,
        ))
        return

    # Otherwise: first arg is instance name, second should be a CDP method
    instance_name = command
    if not rest or "." not in rest[0]:
        print(f"Error: expected Domain.method after instance name '{instance_name}'", file=sys.stderr)
        print("Usage: chrome-agent <instance> Domain.method '{\"params\"}'", file=sys.stderr)
        sys.exit(1)

    method = rest[0]
    params_str = rest[1] if len(rest) > 1 else None
    asyncio.run(_run_cdp_one_shot(
        instance_name=instance_name,
        method=method,
        params_str=params_str,
        target_spec=target_spec,
        target_by=target_by,
    ))
