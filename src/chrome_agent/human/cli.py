"""`chrome-agent human <instance> <action> ...`: one HumanSession per command.

Actions:
  move X Y                      move the pointer
  click X Y [W H]               click a point, or aim inside a box
  scroll DY [X Y]               wheel by about DY px (at X Y)
  type TEXT                     type with real keys (TEXT "-" reads stdin)
  paste TEXT                    clipboard + Ctrl+V (TEXT "-" reads stdin)
  choose-file X Y [W H] PATH... click a file control and pick files
  key NAME [MOD...]             one key press, e.g. key Enter, key a Control
  read [SECONDS|KIND]           look at the screen, pointer drifting
  navigate URL                  open URL as if typed in the address bar
  address                       the page's URL (from the browser)
  screenshot PATH               save a PNG
  viewport                      the visible page size

Options: --seed N, --record FILE (JSONL of CDP commands), --url PART or
--target-id ID (tab numbers are not taken), --wpm N, --typo-rate R,
--newline enter|shift+enter, --trackpad.
"""

import asyncio
import json
import sys

USAGE = "Usage: chrome-agent human <instance> <action> [args...] [--seed N] [--record FILE] [--url PART | --target-id ID]"


def _fail(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def _numbers(args: list[str], count: int, what: str) -> list[float]:
    try:
        return [float(a) for a in args[:count]]
    except ValueError:
        _fail(f"{what} takes {count} numbers")


def run_human(args: list[str], target_spec: str | None, target_by: str | None) -> None:
    from ..registry import AmbiguousInstanceError, InstanceNotFoundError, resolve_instance_name

    options = {"seed": None, "record": None, "wpm": None, "typo-rate": None, "newline": "enter"}
    trackpad = False
    positional: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--") and arg[2:] in options:
            if i + 1 >= len(args):
                _fail(f"{arg} needs a value")
            options[arg[2:]] = args[i + 1]
            i += 2
        elif arg == "--trackpad":
            trackpad = True
            i += 1
        else:
            positional.append(arg)
            i += 1
    if len(positional) < 2:
        print(__doc__, file=sys.stderr)
        _fail("human needs an instance and an action")

    url_part = target_id = None
    if target_spec is not None:
        if target_by == "url":
            url_part = target_spec
        elif target_by == "id" or (target_by is None and not (target_spec.isdigit() and len(target_spec) < 8)):
            target_id = target_spec
        else:
            _fail("human chooses a tab by --target-id ID or --url PART, not by number")

    try:
        instance = resolve_instance_name(name_or_pattern=positional[0])
    except (AmbiguousInstanceError, InstanceNotFoundError) as exc:
        _fail(str(exc))

    try:
        seed = int(options["seed"]) if options["seed"] is not None else None
        wpm = float(options["wpm"]) if options["wpm"] is not None else None
        typo = float(options["typo-rate"]) if options["typo-rate"] is not None else None
    except ValueError:
        _fail("--seed takes an integer; --wpm and --typo-rate take numbers")
    if options["newline"] not in ("enter", "shift+enter"):
        _fail("--newline takes enter or shift+enter")

    action, rest = positional[1], positional[2:]
    try:
        result = asyncio.run(_act(
            instance, action, rest, url_part=url_part, target_id=target_id, seed=seed,
            record=options["record"], wpm=wpm, typo=typo, newline=options["newline"], trackpad=trackpad,
        ))
    except SystemExit:
        raise
    except Exception as exc:  # HumanError, QuietPageRefusal, CDP and connection errors
        _fail(str(exc) or type(exc).__name__)
    print(json.dumps(result))


def _text_arg(rest: list[str], action: str) -> str:
    if not rest:
        _fail(f"{action} needs TEXT (or - to read stdin)")
    return sys.stdin.read() if rest == ["-"] else " ".join(rest)


async def _act(instance, action, rest, *, url_part, target_id, seed, record, wpm, typo, newline, trackpad):
    from .session import HumanSession

    async with HumanSession(instance, url_part=url_part, target_id=target_id, seed=seed, record=record) as h:
        out: dict = {"instance": instance, "action": action}
        if action == "move":
            if len(rest) != 2:
                _fail("move takes X Y")
            x, y = _numbers(rest, 2, "move")
            out["moves"] = await h.move_to(x, y)
        elif action == "click":
            if len(rest) not in (2, 4):
                _fail("click takes X Y [W H]")
            target = _numbers(rest, len(rest), "click")
            out["at"] = list(await h.click(tuple(target)))
        elif action == "scroll":
            if len(rest) not in (1, 3):
                _fail("scroll takes DY [X Y]")
            nums = _numbers(rest, len(rest), "scroll")
            out["ticks"] = await h.scroll(nums[0], at=tuple(nums[1:]) if len(nums) == 3 else None,
                                          trackpad=trackpad)
        elif action == "type":
            text = _text_arg(rest, "type")
            out["actions"] = await h.type_text(text, wpm=wpm, typo_rate=typo, newline=newline)
            out["chars"] = len(text)
        elif action == "paste":
            text = _text_arg(rest, "paste")
            await h.paste(text)
            out["chars"] = len(text)
        elif action == "choose-file":
            numeric = 0
            for a in rest[:4]:
                try:
                    float(a)
                    numeric += 1
                except ValueError:
                    break
            if numeric not in (2, 4) or len(rest) <= numeric:
                _fail("choose-file takes X Y [W H] PATH...")
            target = _numbers(rest, numeric, "choose-file")
            await h.choose_file(tuple(target), rest[numeric:])
            out["files"] = rest[numeric:]
        elif action == "key":
            if not rest:
                _fail("key takes NAME [MODIFIER...]")
            await h.key(rest[0], modifiers=rest[1:])
        elif action == "read":
            what = rest[0] if rest else "read"
            try:
                out["seconds"] = await h.pause(float(what))
            except ValueError:
                out["seconds"] = await h.pause(what)
        elif action == "navigate":
            if len(rest) != 1:
                _fail("navigate takes URL")
            await h.navigate_typed(rest[0])
            out["url"] = await h.address()
        elif action == "address":
            out["url"] = await h.address()
        elif action == "screenshot":
            if len(rest) != 1:
                _fail("screenshot takes PATH")
            data = await h.screenshot()
            with open(rest[0], "wb") as f:
                f.write(data)
            out["path"], out["bytes"] = rest[0], len(data)
        elif action == "viewport":
            out.update(await h.viewport())
        else:
            _fail(f"unknown human action: {action}\n{__doc__}")
        out["pointer"] = list(h.pos)
        return out
