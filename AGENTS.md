# chrome-agent

Drive a real Chrome through the Chrome DevTools Protocol (CDP), from the terminal, for AI agents.

Install: `uv tool install chrome-agent` (or `pip install chrome-agent`). Requires Google Chrome or Chromium, and on Linux Xvfb for agent launches (they go on a virtual display). Runtime dependencies: `websockets`, plus `cryptography` and `keyring` for encrypted session snapshots; no Playwright, no browser downloads.

## What it is

Address a Chrome **instance by name**, and send it **any CDP command** or **stream any CDP event**. Two channels:

- **One-shot** (`chrome-agent <inst> Domain.method '{json}'`) — act: send one command, print the result, disconnect (~70 ms).
- **Attach** (`chrome-agent attach <inst> +Event …`) — observe: hold a connection and stream events as JSON lines.

**The full protocol, tracked live.** chrome-agent forwards your `Domain.method` straight to Chrome — nothing is validated against a bundled schema. Any command, event, or domain your installed Chrome supports works, **including protocol surface newer than this build** (e.g. `CrashReportContext` isn't among the bundled bindings, yet `chrome-agent <inst> CrashReportContext.getEntries` returns a normal result over the CLI). So **`help <inst> [Domain[.method]]`, read live from the browser, is the authoritative, version-correct reference** — prefer it over any static list. The typed Python classes are a point-in-time snapshot, not a gate.

**`experimental` ≠ unstable.** Most of the live protocol is flagged experimental (domains carry the flag and their members inherit it), and it's tempting to avoid it — don't. Experimental items break at roughly the same rate as the stable core; what predicts churn is how actively a *domain* is developed, and CDP's busiest domains (Network, Runtime, Page, DOM) are stable-status. The one real experimental signal is **removal/rename**, and even that is rare. Practical posture: **use whatever capability you need regardless of flag; pin the Chrome version you test against; re-verify signatures via `help` on upgrade.**

## Operating a page: sense ⇄ act

An agent does two things in a loop: it **senses** the page and it **acts** on it. **Sensing is the default, continuous mode; acting is the intermittent intervention.** After you act you're sensing again — and that perception is both your confirmation of the act *and* your orientation for the next one. There is no separate "verify" step; **the next sense is the verification.**

**Sense — two channels.** Match the channel to the question:

- **See what the page *says*** — `DOM`, `Accessibility`, `CSS`, `DOMSnapshot`. Structured reads are the primary, high-fidelity channel for content/structure/state. Use a **screenshot** (`Page.captureScreenshot`) for what the page *looks like* — layout, an image, a CAPTCHA; it is the *last resort* for reading content (pixels are lossy, OCR-like).
- **Hear what the page *reports*** — `Network` (what it fetched: requests, responses, bodies), `Runtime` (console output, uncaught exceptions), `Log`, `Audits`.

**Act — trusted operation.** `Input` (mouse/keyboard/touch/gesture events Chrome marks **trusted**), `Page` (navigate, reload, dialogs), `Runtime` (`evaluate`, `callFunctionOn`).

**The discipline:** sense across **more than one channel**, and **never trust an act's return value — trust the next sense.** An action that "succeeded" with no error can still have done nothing; only an observed effect proves it. For an irreversible action (send/submit), the cleanest observed effect is the action surface *disappearing* from the DOM (the compose pane gone), not the button's return. Screenshot before asserting a page "is empty / requires login / is broken." Derive identifiers from data (DOM/state), not from pixels.

**Sense page-readiness before you act.** After `Page.navigate`, wait on an observable condition — `attach +Page.loadEventFired`, or poll `document.readyState === "complete"` (or the target element) via `Runtime.evaluate` in a short retry loop — not a fixed sleep; acting on a half-loaded page reads stale state. Minimal poll: `chrome-agent mysite-01 Runtime.evaluate '{"expression":"document.readyState","returnByValue":true}'` until it returns `"complete"`.

**Most work is sense-dominant.** Four ways to engage a page — only one of them acts:

- **Drive the UI** — locate → act → sense (below).
- **Read what it already loaded** — the DOM, and (when the framework exposes it) its in-memory state, which is more authoritative than the painted DOM.
- **Be the authenticated client** — `Runtime.evaluate` running `fetch()` *inside* the logged-in page inherits its session; call same-origin APIs with zero credential handling.
- **Observe** — `attach` and watch `Network`/`Page`/console events.

### Acting trustworthily

**Two ways to "click," not interchangeable.** A synthetic `element.click()` (via `Runtime.evaluate`) is fabricated in page JS. A trusted `Input.dispatchMouseEvent` enters Chrome's native pipeline at the compositor and reaches what synthetic clicks can't: cross-origin iframes, capture-phase-intercepted overlays, shadow-DOM overlays, UIs that gate on event trust. **Escalation rule:** when a synthetic click *silently no-ops*, escalate to real `Input` events — don't debug selectors or the DOM. Don't over-escalate; plain `click()` is fine on ordinary UIs.

**The drive-the-UI loop (the tactile special case of sense ⇄ act):**

```bash
# Sense -- locate: center coords (use the OUTER element; inner nodes can return {0,0,0,0})
chrome-agent mysite-01 Runtime.evaluate '{"expression":"(()=>{const r=document.querySelector(\"#submit\").getBoundingClientRect();return{x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)};})()","returnByValue":true}'
# Act -- a real click is press + release (trusted)
chrome-agent mysite-01 Input.dispatchMouseEvent '{"type":"mousePressed","x":400,"y":300,"button":"left","clickCount":1}'
chrome-agent mysite-01 Input.dispatchMouseEvent '{"type":"mouseReleased","x":400,"y":300,"button":"left","clickCount":1}'
# Sense again -- confirm via an independent channel
chrome-agent mysite-01 Runtime.evaluate '{"expression":"document.querySelector(\"#result\").textContent","returnByValue":true}'
```

**On macOS and Windows** there is no virtual display and no owner: your browser opens on the user's screen, so say so, and stop it when you are done. In Windows PowerShell 5 write each double quote of a JSON argument as `\"` (`'{\"expression\": \"document.title\"}'`); Git Bash needs no change.

**A browser on the virtual display has no window focus** (`document.hasFocus()` is false), so `Input.dispatchKeyEvent` keys go nowhere: the field stays empty and a button that waits for input stays disabled, with no error. Before typing with real keys, send `Page.bringToFront` and `Emulation.setFocusEmulationEnabled '{"enabled":true}'` (in the same connection that types), then check `document.hasFocus()`. Found 2026-11-29 on a sign-in code page; do not fall back to submitting the form by script, which a site may reject.

**Real input goes to a visible page only.** On a hidden page (`document.visibilityState` is `"hidden"`: a background tab, or a window that is covered or minimized) every `Input.dispatchMouseEvent` waits for a frame that never comes and returns after 5 s, and page timers slow to once a second. A step that takes 8 s on a visible page has taken 100 s on a hidden one. A background tab is hidden in any Chrome: send `Page.bringToFront` to the tab before clicking or typing in it. A browser on the virtual display stays visible however many other browsers cover it (chrome-agent launches it with `--disable-backgrounding-occluded-windows`, since 2026-11-30). `chrome-agent status <instance>` marks a hidden tab `(hidden)` and warns `HIDDEN` when no tab in a window is visible. A browser launched before the fix shows the warning when covered; stop it and launch again (save and restore keep its sign-ins).

Typing: `Input.insertText '{"text":"..."}'`, `Input.dispatchKeyEvent` (`keyDown`/`keyUp`). React-controlled inputs need the native setter so React sees the change:

```bash
chrome-agent mysite-01 Runtime.evaluate '{"expression":"(()=>{const el=document.querySelector(\"#email\");const set=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,\"value\").set;set.call(el,\"a@b.com\");el.dispatchEvent(new Event(\"input\",{bubbles:true}));})()"}'
```

### Acting as a person: `human` and `--quiet-page`

Some sites watch for automated input: they look at *how* a page is driven, not just what is done -- a click with no pointer movement before it, keys 0 ms apart, text that arrives in one `insertText`, a title prefix or an injected element, script run in the page through `Runtime`. For those, drive the page with ordinary input at a person's pace and leave the page itself alone:

```bash
chrome-agent launch --quiet-page                 # nothing drawn or injected; page script refused
chrome-agent human mysite-01 navigate https://example.com/   # as if typed in the address bar (once)
chrome-agent human mysite-01 click 380 220 120 36     # moves there on a curved path, rests, presses, holds, releases
chrome-agent human mysite-01 type "Hello there"       # key by key: real key/code, human rhythm, the odd typo fixed
chrome-agent human mysite-01 paste "A longer note"    # X clipboard + Ctrl+V: a real paste event
chrome-agent human mysite-01 choose-file 40 230 260 36 /path/report.pdf  # real click, chooser answered
chrome-agent human mysite-01 scroll 600 [X Y]         # wheel notches in flicks
chrome-agent human mysite-01 key Enter [Control ...]  # one key, modifiers held around it
chrome-agent human mysite-01 read [SECONDS|glance|scan|read|decide]   # look a while; the pointer drifts
chrome-agent human mysite-01 screenshot /path/s.png   # also: address, viewport
```

Each `human` command is one held connection to one tab (`--url PART` or `--target-id ID`; tab numbers are not taken) and prints a JSON line. The pointer position is kept between commands (in `human-pointer.json` next to the registry), so the next move starts where the last ended. While reading, the pointer behaves like a hand resting on a mouse: still most of the time, with an occasional small slide that keeps its direction from one `read` to the next and stays within about 45 px of where the last move, click or scroll left it. `--seed N` makes the motion reproducible; `--record FILE` appends every CDP command sent, timestamped, as JSONL; `type` takes `--wpm`, `--typo-rate` and `--newline enter|shift+enter` (TEXT `-` reads stdin). From Python: `from chrome_agent.human import HumanSession` (`async with HumanSession(name, url_part=...) as h:` then `h.click(...)`, `h.type_text(...)`, `h.paste(...)`, `h.choose_file(...)`, `h.ax_find(role=, name=, name_re=)` for controls and their boxes from the accessibility tree, `h.viewport()`, `h.screenshot()`, `h.address()`, `h.send(method, params)` for other sensing); `chrome_agent.human.motion` has the models as pure functions.

**What the page can observe.** Every event is trusted (`isTrusted: true`), the same events a person's mouse and keyboard make: pointermove/mousemove along a minimum-jerk path whose duration follows Fitts' law (8-17 ms apart, sometimes overshooting a far target and correcting), mousedown/up with a ~0.1 s hold, keydown/keyup with `key`, `code` and `keyCode`, rollover between keys, a `paste` event carrying `clipboardData`, wheel events in notches, and an ordinary `change` after a file is chosen. Characters a US keyboard cannot type (emoji, accented letters, CJK) arrive as one `insertText`, as from an emoji picker or IME. Focus is emulated (`document.hasFocus()` is true), since a browser on the virtual display has no window focus. A navigation made by `navigate` is `typed`, like an address bar; prefer clicking links after that.

**Timing.** A move takes as long as Fitts' law gives for its distance and target size (about 0.4-0.9 s across a page); the pointer rests 0.08-0.45 s on a target before pressing. Typing runs at 45-70 words a minute (or `--wpm`), faster on common letter pairs, slower at the start of a word, after punctuation and on shifted keys, often pausing at the end of a sentence or line, with about 1-2% typos that are noticed and corrected (`--typo-rate`, 0 for none). `read` waits a time drawn for the kind of look: `glance` 0.3-0.9 s, `scan` 0.8-2.5 s, `decide` 1-3.5 s, `read` 2-6 s, or the SECONDS given. Wheel scrolling comes in notches of 100 px, a few at a time with pauses between (`--trackpad` gives smooth small deltas instead).

**What it cannot.** Nothing runs in the page: no `Runtime.*`, no `scrollIntoView`, no injected script, no title prefix, border or badge, no helper extension. Reading is done from what the browser itself knows: screenshots, the accessibility tree and layout boxes (`DOM.getBoxModel`, `Accessibility.queryAXTree`), `Target.getTargetInfo` for the URL. Those leave no trace a page can see.

**`--webgl software`** gives pages WebGL, which a browser on a virtual display otherwise lacks. Use it only when a site refuses the browser without it, in a throwaway browser, never one with a signed-in session: Chromium calls it "a high security risk" that "is not intended for running untrusted content". `save` does not record it. `card` (the graphics card) also works but overrides Chrome's blocked-driver list, so prefer `software`. The arguments are `WEBGL_ARGS` in `launcher.py`.

**`--quiet-page`** implies `--no-window-border` and is recorded in the registry (`quiet_page: true`, shown by `status`; kept by `save`/`restore`). For a quiet-page instance chrome-agent refuses, with a message: every one-shot `Runtime.*` except `Runtime.getIsolateId`, every `Debugger.*`, `Page.addScriptToEvaluateOnNewDocument`, `Emulation.setUserAgentOverride` and `Emulation.setDeviceMetricsOverride` (an identity change on a signed-in session), `DOM.setFileInputFiles` outside `human choose-file`, `Page.navigate` and `Target.createTarget` to a `javascript:` URL (parsed as a browser does: case-insensitive, tabs and newlines ignored; `data:` and `blob:` are allowed, as they load a new document rather than run script in this one), tab selection by number (it loads the tab-order extension), and `attach` subscriptions to Runtime, Debugger or Fetch events. Beyond those, anything that changes the page's document, styles, storage or what it reads is refused by domain: in `DOM`, `CSS`, `DOMStorage`, `IndexedDB`, `CacheStorage`, `Storage`, `Emulation`, `Network`, `Fetch`, `DeviceOrientation`, `Animation`, `ServiceWorker` and `Page`, only an explicit list of read-only commands is allowed (getters, `describeNode`, `querySelector`, `getBoxModel`, `captureScreenshot`, `navigate`, `reload`, ...), so a mutator a later Chrome adds is refused by default; Observation-only commands in those domains stay allowed (`Network.enableReportingApi`, `Storage.track*`/`untrack*` and the `set*Tracking` switches). Domains that can fill forms, pause or profile the page's script, emulate devices or credentials, or load extensions are refused outright: `Autofill`, `BluetoothEmulation`, `SmartCardEmulation`, `WebAuthn`, `Console`, `DOMDebugger` (except `getEventListeners`), `EventBreakpoints`, `Extensions`, `HeapProfiler`, `Profiler`, `Memory` (except its getters), `Security` (except enable/disable), `FedCm.resetCooldown`, `HeadlessExperimental`. `Browser` permission and privacy-sandbox overrides, `Network.setUserAgentOverride`, `Target.exposeDevToolsProtocol` and `Target.sendMessageToTarget` are refused by name. Some allowed commands are refused with an injecting parameter: `Page.reload` with `scriptToEvaluateOnLoad`, `Page.navigate` with a `referrer`, `Page.captureScreenshot` with `captureBeyondViewport`, `Target.setAutoAttach`/`autoAttachRelated` with `waitForDebuggerOnStart`. Other domains (`Input`, `Accessibility`, `Target`, `DOMSnapshot`, `Overlay`, `Tracing`, `Log`, ...) are allowed. The lists are in `src/chrome_agent/quiet.py`. `status` reads its tabs from `/json` only (no extension, no visibility check), and `save` marks each window's first tab active instead of asking the pages. There is no `--allow-page-script`: quiet is quiet. To inspect such a page with script, use a separate, default instance.

**Known limits.** Pastes on one X server take turns (a lock per server, held from setting the clipboard to clearing it; `:95`, `:95.0`, `unix:95` and `localhost:95` are one server), so concurrent pastes never swap texts. In a field with `maxlength` that is already full, a typo correction can erase text that was there before: the wrong key is refused by the field, but its Backspace still deletes. Use `--typo-rate 0` (or `paste`) for such fields. `paste` needs `xclip` and a browser on an X display (not `--headless`). `type` knows the US keyboard layout only. Scrolling with `human` does not bring an off-screen control into view by itself: scroll, then find the control again.

Use `human` and `--quiet-page` for sites that watch for automated input, or whenever a page should see nothing but ordinary input. For ordinary pages the plain Input loop above is faster and fine.

## Beyond driving the UI

Often you shouldn't click through the UI at all — these compose standard CDP/JS through the one-shot or attach channel (verify the one you need against your target):

- **Authenticated HTTP client.** `Runtime.evaluate` running `fetch()` *inside* the logged-in page inherits its session — same-origin API calls, zero credential handling. Pass **`awaitPromise:true`** (wait for the promise) and **`returnByValue:true`** (get the JSON, not a handle); without `awaitPromise` it returns before the data resolves.
- **API discovery.** `performance.getEntriesByType("resource")` recovers the backend endpoints the page already called — post-hoc, no live `Network` subscription. After 2–3 guessed endpoints 404, stop guessing and **observe one real request** via `attach +Network.responseReceived` (authoritative filename is in `content-disposition`).
- **Cookie handoff for bulk.** `Network.getCookies '{"urls":["https://host/"]}'` extracts the session into a `Cookie:` header so a faster external client (`curl`) can fan out a large transfer outside the CDP channel.
- **File upload without a dialog.** `DOM.setFileInputFiles` sets file paths on a `<input type=file>` with no OS picker. Identify the input by **`backendNodeId`** — the stable node handle that survives across one-shot calls (`nodeId`/`objectId` go stale between calls).
- **Reach into shadow DOM / cross-origin iframes.** `DOM.getDocument '{"depth":-1,"pierce":true}'` traverses shadow roots and iframes a main-frame `querySelector` can't see; `DOM.getNodeForLocation '{"x":…,"y":…,"includeUserAgentShadowDOM":true}'` returns the node under a coordinate. Trusted `Input` coordinates are **viewport-relative** — Chrome routes the event to whatever target is under them, *including inside a cross-origin iframe*, with no iframe-relative math.
- **Exact-size PDF.** `Page.printToPDF` with explicit `paperWidth`/`paperHeight` (inches) + zero margins + `printBackground:true` (the `--print-to-pdf` CLI flag ignores `@page` size and emits US Letter).

## The two channels (mechanics)

```bash
# Observe: hold a connection, stream subscribed events as JSON lines. Run it in the background.
chrome-agent attach mysite-01 +Page.loadEventFired +Network.requestWillBeSent > /tmp/events.jsonl &
chrome-agent mysite-01 Page.navigate '{"url":"https://example.com"}'
cat /tmp/events.jsonl
```

The attach stream is one JSON object per line — a ready line, then one per event:

```jsonl
{"status": "ready", "sessionId": "C0BEA5F2...", "target": "D71C0575..."}
{"method": "Network.requestWillBeSent", "params": { ... }}
{"method": "Page.loadEventFired", "params": {"timestamp": 27222.68}}
```

Each attach session has **isolated subscriptions** (others don't see yours); add/remove mid-session via stdin (`+Event`/`-Event`). One-shots **can't intercept `Network`** (they detach immediately) — use `attach`, or the Python API, for anything needing a persistent session. CDP observes **consequences** (navigations, network), not **causes** (clicks, scroll, keystrokes). If only one instance is live, the name can be omitted.

## Reacting to events as they happen (Monitor)

Backgrounding `attach` into a file gives you a log you have to remember to read. Handing `attach` to **Claude Code's Monitor tool** instead turns the same stream into notifications that interject into your session as events occur — you keep working, and the page tells you when something happened. No polling, no `sleep`, no re-checking.

```
Monitor tool:
  command:     "chrome-agent attach mysite-01 +Page.frameNavigated +Page.loadEventFired
                +Runtime.exceptionThrown +Network.loadingFailed 2>&1"
  description: "mysite-01 — navigation + errors"
  persistent:  true
```

That is the whole mechanism. `TaskStop` on the returned task id ends it; so does ending the session.

**Run both channels at once** — they use separate CDP sessions and don't interfere:

| | channel | use it for |
| :-- | :-- | :-- |
| **push** | Monitor + `attach` | *when* something happens — navigation, errors, API calls, loads |
| **pull** | one-shot `chrome-agent <inst> Domain.method` | *what* something is — DOM, screenshot, page state |

Heuristic: need to know **when** → push; need to know **what** → pull. So a click verified by push looks like this — you dispatch the input, then the consequences arrive on their own:

```
you:      chrome-agent mysite-01 Input.dispatchMouseEvent   (click submit)
monitor:  Network.requestWillBeSent  → POST /api/orders
monitor:  Page.frameNavigated        → /order/12345
monitor:  Page.loadEventFired
          ⇒ the click landed, the order posted, the confirmation loaded
```

### Discovering what you can subscribe to

Don't guess event names, and don't limit yourself to the ones named on this page. `help` reads the protocol **out of the running browser**, so it always describes the CDP *this* Chrome implements — including surface newer than any bundled binding. Three levels, narrowing as you go:

```bash
chrome-agent help mysite-01                          # every domain, with descriptions
chrome-agent help mysite-01 Network                  # that domain, split into Methods / Events / Types
chrome-agent help mysite-01 Network.responseReceived # one event: full parameter signature
```

The middle level prints an explicit **`Events:`** block — that is your menu of `+Event` subscriptions for the domain. The third tells you what each event will hand you, so you know what there is to react to before subscribing.

On Chrome 150 the live protocol exposes **57 domains, 668 methods, and 237 events**. An agent reaching only for `Page`, `Network`, and `Runtime` is working from a fraction of the available surface — when you need to react to something and don't know whether CDP can see it, enumerate the domain instead of assuming it can't.

### Choosing what to subscribe to

Subscribe to the events you would *act* on. Common starting points:

```bash
+Page.frameNavigated +Page.loadEventFired                                    # following along, quiet
+Page.frameNavigated +Page.loadEventFired +Runtime.exceptionThrown \
  +Network.loadingFailed                                                     # watching for trouble (good default)
+Page.frameNavigated +Page.loadEventFired +Network.responseReceived          # watching what the app calls
+Runtime.consoleAPICalled +Runtime.exceptionThrown                           # console
```

**Always include the failure events.** A happy-path-only subscription stays silent through an exception or a failed request, and silence is indistinguishable from "nothing has happened yet." Ask: *if this page threw right now, would my monitor say anything?*

### Five things that will bite you

1. **Append `2>&1`.** Only stdout becomes notifications. A wrong instance name makes `attach` write to **stderr** and exit with empty stdout — the monitor dies instantly and reports nothing, looking exactly like a quiet page.
2. **Launch the browser first.** `attach` needs a live instance; there is nothing to retry into.
3. **Don't over-subscribe.** Too many events and the monitor is stopped automatically. `Network.requestWillBeSent` is the usual culprit — a busy page emits hundreds per load. Drop it first, or filter downstream.
4. **Filtering needs unbuffered tools.** `jq` buffers by default, so events stall or vanish — use `jq --unbuffered`, `grep --line-buffered`, `awk` with `fflush()`. `head` cannot flush at all; never put it in a monitored pipeline.
5. **A single "tell me when X" is not a Monitor job.** Monitor is for *repeated* events, and `attach` never exits — so a monitor armed for one event stays armed until timeout. For a one-shot wait, use a background Bash command that exits on the condition instead.

### Don't point `ws` at CDP

Monitor can also open a WebSocket directly, and CDP *is* a WebSocket protocol — so aiming its `ws` source at `ws://127.0.0.1:<port>/devtools/page/<id>` looks like it should skip `attach` entirely.

**It doesn't work, and it fails silently.** Measured against a live instance: the watch connects — no denial, no error — and then receives **zero** events for its entire lifetime. CDP emits nothing until a client *sends* `Domain.enable`, and Monitor's WebSocket source is receive-only. A control on the same URL in the same minute: without `Page.enable`, 0 events; with it, 6. Use `attach` — it holds a bidirectional session and sends the handshake for you.

### No Monitor tool? You can still be event-driven

Monitor is a Claude Code capability. If your harness doesn't have one, you don't fall back to `sleep` — background `attach` to a file once, then block on a small waiter that returns the instant a matching event lands:

```bash
chrome-agent attach mysite-01 +Page.loadEventFired +Runtime.exceptionThrown \
  > /tmp/events.jsonl 2>&1 &                                    # once

python3 scripts/cdp-wait.py --file /tmp/events.jsonl \
  --method Page.loadEventFired --timeout 20                     # per event
```

Needs only a backgrounded shell command and a file read. You lose the ability to work *while* events arrive, but you keep the precise wake — measured at 82 ms from navigation, against ~4.9 s wasted by a conservative `sleep 5`. It also catches events that fired *before* the wait started, which a bare `tail -f` silently drops.

Full technique, pitfalls, and the reproducible proof: **[docs/event-driven-without-monitor.md](docs/event-driven-without-monitor.md)**.

## Commands and what they return

Output is JSON on stdout. A one-shot prints the CDP method's **raw result object**, pretty-printed (shapes differ by method — check, don't assume). `launch`/`status` print structured JSON when stdout isn't a TTY. Errors go to **stderr** and exit non-zero, and are self-describing (an unknown instance lists the available ones; a CDP protocol error prints `CDP error <code>: <message>`).

```bash
chrome-agent launch [--display virtual|desktop] [--keep] [--port PORT] [--headless] [--fingerprint profile.json] [--no-window-border] [--quiet-page] [--webgl software|card] [--workspace N|spare]
chrome-agent human <instance> <action> [args] [--seed N] [--record FILE] [--url SUBSTRING | --target-id ID]
chrome-agent status [<instance|glob>]
chrome-agent attach <instance|glob> [+Event ...] [--target SPEC | --target-id ID | --target-index N | --url SUBSTRING]
chrome-agent stop <instance|glob> [--target SPEC | --target-id ID | --target-index N | --url SUBSTRING]
chrome-agent stop --orphans
chrome-agent keep <instance|glob>
chrome-agent move <instance> --to desktop|virtual
chrome-agent help [<instance|glob>] [Domain | Domain.method]
chrome-agent cleanup [--unregistered]
chrome-agent status --unregistered
chrome-agent completions <zsh | instances | methods | events> [<instance>]
chrome-agent --version
chrome-agent <instance|glob> Domain.method '{"param": "value"}'
```

- `launch` → `{"name","port","pid","browser_version","display","owner"}` -- `display` is `{"kind":"virtual"|"desktop","display":":100"}` (null when headless), `owner` the agent session the browser belongs to (`{"kind","pid","session"}`), null when kept
- Bare `status` lists every registered instance with its liveness, `display` and `owner`. It only connects to read tabs from verified browsers owned by your session. Live browsers left alone show “tab details skipped” in text and `targets_skipped: true` in JSON. `status <instance>` or `status '<glob>'` connects to each selected browser and checks its tab order and page visibility.
- When status reads tabs, each target includes `id`, `full_id`, `url`, `title`, `visibility`, `index`, `window`, and `position`. If `tab_order` is true, `index` matches the number selected by `--target N` and `--target-index N` (windows and positions start at 1). Otherwise tabs are numbered by target ID. Both `id` and `full_id` work with `--target-id`. `owner` is null for kept browsers. For session-owned browsers, `owner.yours` marks your session and `owner.alive: false` marks an orphan.
- `Page.navigate` → `{"frameId","loaderId","isDownload"}`
- `Runtime.evaluate` (`returnByValue:true`) → `{"result":{"type":"string","value":"..."}}` — read **`result.value`** (the value sits under the `result` key)
- `Page.captureScreenshot` → `{"data":"<base64 png>"}` — bytes are at `data`, **not** `result.data`; decode with `… | python3 -c "import sys,json,base64; open('/tmp/s.png','wb').write(base64.b64decode(json.load(sys.stdin)['data']))"` — then view `/tmp/s.png` to actually see the render.

## Targeting tabs

```bash
chrome-agent mysite-01 --target 2 Page.navigate '{"url":"..."}'   # 1-based index
chrome-agent mysite-01 --target 956FD3C2 Runtime.evaluate '{...}' # target-id prefix
chrome-agent mysite-01 --url example.com Runtime.evaluate '{...}' # url substring
chrome-agent mysite-01 --target-index 2 Runtime.evaluate '{...}'  # index, no inference
chrome-agent mysite-01 --target-id 65602889 Runtime.evaluate '{...}' # id, no inference
```

A one-shot against multiple tabs without a specifier is an error that lists them. **Tab numbers are on-screen positions:** `--target 3` is the third tab from the left (counting on through later windows), as shown when `status <instance>` can read tab order. CDP has no tab order, so resolving a number briefly loads a helper extension (~0.1 s); ids and `--url` skip that. **A number is not a stable handle:** it shifts whenever a tab is opened, closed or dragged — including by the human sharing the browser between your `status` and your next command. Use a number for a quick look; use the `id` (or `--url`) for anything that matters, and always for closing a tab.

**Bare `--target` reads its spec by length:** a run of fewer than 8 digits is a tab index; anything else is a target-id prefix, matched case-insensitively so a lower-cased id works. So the `id` field from `status` is usable directly — including the ~1-in-43 target id whose 8-char short form is all digits (ids are uppercase hex, so `(10/16)**8` of short ids contain no letter; those used to be read as an out-of-range index and rejected, in an error that listed the very tab it could not find).

Length is the discriminator, **not** range: a mistyped `--target 5` against 3 tabs stays a plain out-of-range error rather than silently resolving to whichever tab's id happens to start with `5`. Each failure names the flag that forces the other reading.

**`--target-id`, `--target-index` and `--url` skip the inference entirely.** Use `stop --target-id` to close a tab (an id cannot point at a different tab later) -- the flag is required: `stop` takes exactly one positional argument, and a bare tab id after the instance (`stop mysite-01 65602889`) is refused with nothing stopped, never read as "stop the browser"; `--target-id` is also required for an **all-digit** id prefix shorter than 8 characters — a short prefix containing any letter (`--target 956F`) is unambiguous and needs no flag.

## Selecting instances by pattern

Anywhere an instance name is taken, a **glob** works instead — `*`, `?`, `[abc]`, matched case-sensitively against the registered names. What a multi-match means depends on the command:

```bash
chrome-agent stop 'mysite-*'              # stops EVERY match, after printing which
chrome-agent status 'mysite-*'            # lists every match
chrome-agent 'mysite-0[2]' Page.navigate '{"url":"..."}'   # one match: acts on it
chrome-agent 'mysite-*' Page.navigate '{"url":"..."}'      # several: error listing them
```

`stop` and `status` **fan out** over every match — `stop` prints `Pattern 'mysite-*' matched N instances:` and the names before it starts, so a broad pattern leaves a record of what it swept up, and exits non-zero if any stop failed. The single-browser commands (`attach`, `help`, one-shots) resolve a **one-match** pattern transparently and otherwise error with the candidate list, the same shape as the ambiguous-*tab* error. A pattern matching nothing is an error, not a silent no-op.

**Quote the pattern.** The shell expands an unquoted glob first, and zsh *aborts the command* when nothing in the working directory matches it (`zsh: no matches found: mysite-*`) — chrome-agent never runs. `chrome-agent stop mysite-*` is not the same command as `chrome-agent stop 'mysite-*'`.

Two more edges: a **literal** name is never globbed, so `stop mysite-01` cannot sweep up `mysite-02`; and a **glob is always an instance argument**, never a method name (methods aren't globbable), so a wildcard first argument is never misread as `Domain.method`. `stop --target` closes one tab, which is meaningless across several browsers — combining it with a multi-match pattern is refused rather than applied to each.

## Managing instances

```bash
chrome-agent launch                       # auto port + name (from cwd); isolated profile under /tmp/chrome-agent; from an agent: on a virtual display, owned by your session
chrome-agent launch --display desktop     # on the user's screen -- only when they need to see it (e.g. to sign in themselves)
chrome-agent launch --keep                # not tied to your session: runs until stopped
chrome-agent launch --audio speakers      # let the user hear it (silent by default); --mic real for their microphone
chrome-agent launch --headless            # no window (no border, no desktop pinning); UA says "HeadlessChrome" -- see Gotchas
chrome-agent launch --fingerprint p.json  # spoof UA/viewport/lang/TZ via launch flags (also suppresses the marker)
chrome-agent launch -- --some-chrome-flag # everything after -- passes through to Chrome
chrome-agent launch -- --proxy-server=http://HOST:PORT  # WebRTC is then kept to the proxy too: it would otherwise show pages this computer's own address
chrome-agent status                       # all instances: display, owner, and tabs from verified browsers you own
chrome-agent stop mysite-01 [--target-index 2 | --target-id 65602889 | --url foo]  # whole browser, or one tab
chrome-agent stop 'mysite-*'              # every instance matching the glob (quote it)
chrome-agent stop --orphans               # every browser whose owning agent session has exited
chrome-agent keep mysite-01               # release it from your session: it runs until stopped
chrome-agent move mysite-01 --to desktop  # onto the user's screen (and --to virtual to take it off again)
chrome-agent cleanup                      # drop dead instances + stale session dirs
chrome-agent status --unregistered        # browsers on chrome-agent profiles that the registry lost
chrome-agent cleanup --unregistered       # stop those (verified by pid, start time and profile)
```

### Where your browser goes, and how long it lives

**You get a virtual display by default — don't put a browser on the user's screen.** A browser you launch or `restore` from an agent session (Claude Code and Codex are recognized automatically) opens on a virtual X display that chrome-agent starts, shares between agent browsers, and removes when the last browser on it stops. It is a real, headed Chrome — not headless, so sites see an ordinary browser — and it never takes the user's focus. Nothing to set up: no Xvfb to start, no `DISPLAY` to set, nothing to kill afterwards. Screenshots, input and every CDP command work the same. (The same `chrome-agent launch` typed in the user's own terminal opens on their desktop, as it always has. If Xvfb is not installed, launch fails and says how to install it; don't fall back to `--display desktop` on your own.)

**`restore` follows the same rule.** A snapshot you restore comes back on the managed virtual display, whatever display it was saved on — the user's desktop or a particular Xvfb (`restore --all`, `--here` and `--as` alike; the recorded display number plays no part, and `--start-display` is not needed). A headless snapshot stays headless. Pass `--display desktop` only when the user needs to see the restored browser. (When the user runs `restore` in their own terminal, a session comes back where it was saved.)

**Put a browser on the user's screen only when they need to see it** — to sign in to a site themselves, solve a challenge, or watch something. Either launch it there, or move the running one and back again; a move keeps the name, port, tabs, logins and cookies (it is a save `--stop` + restore in one step, and needs the snapshot key in the OS keyring):

```bash
chrome-agent launch --display desktop             # a new browser on the user's screen
chrome-agent restore mysite-01 --display desktop  # a saved session, onto the user's screen
chrome-agent move mysite-01 --to desktop          # the running one onto the user's screen ...
chrome-agent move mysite-01 --to virtual          # ... and off it again when they are done
```

**On another workspace of the user's screen, out of their way:** `launch --display desktop --workspace N|spare` opens the window on workspace N (from 0), or on the highest-numbered workspace with no window on it (`spare`), without it ever appearing on the workspace they are looking at, without taking focus and without moving the pointer. Before Chrome starts, chrome-agent watches the X server for this launch's window (matched by its `--user-data-dir`) and sets the window manager's initial-workspace and "do not focus" hints on it before it is shown; other windows are left alone. The launch JSON reports `placement`: the `workspace` the window is on, `lost_race` (the window was shown before the hint was set), `flash` (it had to be moved after it was shown, so it may have appeared briefly), and `focus_unchanged` / `pointer_unchanged`. A bad number, no spare workspace, `--headless` or a virtual display is refused before anything starts. Linux/X11 only.

**Your browser belongs to your session — launched or restored.** It records your agent session as its **owner**, and is stopped automatically within seconds once that session ends — so a forgotten browser no longer runs for days. (A sub-agent inside your session shares your session's process, so its browsers last until the session ends, not until the sub-agent returns.) `status` shows each browser's owner: `(yours)` marks the ones your session launched, `kept` one with no owner (the user's own, or one deliberately kept), and `ORPHAN` one whose owner exited without it being stopped; `chrome-agent stop --orphans` stops those.

**Still stop what you launched when you are done — the session can last days.** `chrome-agent stop <instance>` (or `chrome-agent stop '<glob>'` to take a whole related set down at once), then **verify with `chrome-agent status`** that the instances you started are gone — the stop's return is not the verification; the status read is. If dead instances or stale session dirs linger, `chrome-agent cleanup`. Keep an instance alive past your session only deliberately — e.g. a login the user wants for later work, or a session the user asked you to bring back for them — with `launch --keep`, `restore --keep` or `chrome-agent keep <instance>`, and say so; never by omission. A restored browser that is stopped with your session loses only what changed since the snapshot (the snapshot itself is untouched); `save` it first if that matters and the user wants it saved. Never stop, keep or move an instance you did not launch or restore unless asked. `cleanup --unregistered` stops browsers that are not yours (every chrome-agent browser missing from the registry, whoever launched it, including a test run's that keeps its own registry file): run it only when the user asks; `status` notes when there are any.

### Sound: silent by default

**Your browser never plays on the user's speakers or listens to their microphone unless they ask.** Every browser chrome-agent launches or restores — virtual display, `--display desktop` or headless alike — is started with Chrome's own `--disable-audio-output --disable-audio-input`: Chrome uses fake audio streams and opens no device, with or without an audio server. The page's audio path still runs: media plays and fires its events, Web Audio renders, so playback tests keep working; `getUserMedia({audio: true})` finds no microphone (NotFoundError). Opt in only when the user asks:

```bash
chrome-agent launch --audio speakers     # the user hears it (their default output)
chrome-agent launch --mic real           # the page gets the user's microphone; output goes to a silent null sink (agents_null)
chrome-agent restore mysite-01 --audio speakers   # restore takes the same options; a move is silent again
```

`--audio speakers` alone keeps the microphone closed. `--mic real` alone sends the output to a null sink, `agents_null`, created as needed on PulseAudio/PipeWire; if that sink can't be had, the launch is refused with a message rather than opening the speakers (relaunch with `--audio speakers` too only if the user wants to hear it). Both together give ordinary audio. Don't route a browser's sound yourself: never `pactl move-sink-input` a Chrome stream (WirePlumber saves that as a rule for *every* Chrome on the machine, the user's own included), and don't change the default sink, source or volumes. A browser started before this was in place keeps its old routing until it is restarted.

Headed launches are marked (colored border + `🤖 <instance>` title prefix) so a human can tell an agent-driven window from their own; `--no-window-border` disables it. Closing a headed window **auto-retires** its instance from the registry in real time (a transient CDP drop does not); `status` is real-time truth (port-based liveness). On Linux/X11 a window on the user's screen is pinned to the launching terminal's desktop (needs `xdotool`).

**Saving and restoring sessions.** An instance's profile is deleted when its browser closes, and `/tmp` is usually emptied at boot. `chrome-agent save <instance>` snapshots it -- profile (logins, cookies, storage), every in-memory cookie, windows and tabs, name, port, launch flags, desktop and `attach` observers -- encrypted under a key in the OS keyring; `--stop` closes the browser cleanly first (the consistent choice before a reboot); `save --all [--stop]` does every running instance. `chrome-agent restore <name>` (or `restore --all`, or bare `restore` for everything launched from the current directory) brings it back under the **same name and port**, so commands addressed to it keep working. `restore <snapshot> --as NEW-NAME` brings one back under a new instance name instead (`save --as` only names the snapshot; the session name inside it is unchanged). `chrome-agent snapshots` lists them; `snapshots show <name>` lists the saved tabs and the attach commands to resume; `snapshots rm` deletes. **A snapshot is a bundle of the user's live credentials: save one only when asked to**, not as routine cleanup. `restore` refuses when the instance is already running, its port is taken by something else (`--any-port`), or it ran on a virtual X display (Xvfb) that is not up (`--start-display` starts it from the recorded command -- it is restored onto that display, never the user's screen; a session saved from a display chrome-agent managed just comes back on a managed one) -- all of which applies when the user restores; restored by you, a session goes on the managed virtual display and is owned by your session, as above (`--display desktop`, `--keep` to differ); a restored `attach` observer that was piped (e.g. into your Monitor) is not restarted -- re-run the printed command.

**Tab completion.** `chrome-agent completions zsh` prints a zsh completion for the subcommands, their flags, and the **live instance names** — it calls `chrome-agent completions instances` as you type, so the names offered are the ones actually registered. Install it either by sourcing (`source <(chrome-agent completions zsh)` in `.zshrc`, after `compinit`) or as a file named `_chrome-agent` in a directory that is on `$fpath` **before** `compinit` runs — a file in a directory that is not on `$fpath` is silently never read. zsh only, for now. `completions instances`, `methods` and `events` print `name:description` lines and are useful on their own as cheap machine-readable lists. Methods and events are read from the **running browser's** own `/json/protocol`, so they describe the protocol *this* Chrome implements -- including surface newer than any list bundled with chrome-agent -- and are cached on disk under the browser version, since zsh runs completion on every keystroke when autosuggestions use the completion strategy.

**Fingerprint** spoofs user agent, viewport, language, and timezone via Chrome launch flags (no JS injection). It deliberately does **not** patch `navigator.webdriver`/`window.chrome` — an empirical audit (bot.sannysoft.com / CreepJS) found those overrides make Chrome *more* detectable, not less. WebRTC can still leak the real public IP via STUN regardless. Schema + audit: see the README.

## Gotchas

- **Navigation kills context.** A pending `Runtime.evaluate` errors with "context destroyed" when the page navigates. Retry on the new page.
- **One-shot latency** ~70 ms (process startup). For tight loops or event capture, prefer `attach` / a Python driver.
- **Event isolation.** Each `attach` session sees only its own subscriptions.
- **Multiple live instances** disable name auto-selection for **bare one-shot methods** — they error, asking you to specify one. `help` is the exception: it auto-picks any live instance (the protocol schema is identical across them), so it never needs naming.
- **Launching from inside a PID-namespaced sandbox** (a container, bubblewrap, Codex's command sandbox) records the sandbox-local PID in the shared registry. Liveness copes — the identity check disowns the aliased host PID and falls back to attributing the CDP port — but the instance is only reachable from outside while the sandbox shares the host network, and it dies with the sandbox (its virtual display too; the sandbox gets one of its own). Its owner is the sandbox itself, which `status` on the host can still check. Prefer launching on the host; always pick a fresh port (never reuse another instance's — of two browsers given the same `--remote-debugging-port`, the loser falls back to `[::1]`, which chrome-agent cannot reach; `launch` now refuses a port another browser serves).
- **A site that fails headless but works headed may just be sniffing the User-Agent.** Headless Chrome puts `HeadlessChrome/` in both the `User-Agent` header and `navigator.userAgent`, and some sites return 403 on that string alone. Don't switch to headed -- take the instance's own UA, change that one word, and relaunch headless with it:
  ```bash
  UA=$(chrome-agent <instance> Browser.getVersion | sed -n '/"userAgent"/{s/.*"userAgent": "\([^"]*\)".*/\1/;s/HeadlessChrome/Chrome/;p;}')
  chrome-agent stop <instance>
  chrome-agent launch --headless -- "--user-agent=$UA"
  ```
  (With `jq`: `jq -r '.userAgent | sub("HeadlessChrome/"; "Chrome/")'`.) On Chrome 151 / Linux, for example, the UA goes from
  ```
  Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/151.0.0.0 Safari/537.36
  ```
  to
  ```
  Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36
  ```
  Your version and platform token will differ (`Macintosh; Intel Mac OS X 10_15_7`, `Windows NT 10.0; Win64; x64`), which is why the string is derived from the running browser rather than copied. Verify with `chrome-agent <instance> Runtime.evaluate '{"expression":"navigator.userAgent","returnByValue":true}'`. A `--fingerprint` profile's `userAgent` sets the UA the same way.

## Further reading

These paths are relative to the repository root. When this file is read through a symlink from another project, resolve them against the chrome-agent checkout, not against the symlink's directory.

- `README.md` — fingerprint schema, window-border internals, full feature set
- `docs/collaboration-guide.md` — multi-agent + human-agent workflows, the binding bridge
- `docs/monitor-integration.md` — Claude Code Monitor integration in depth: dual-channel architecture, usage patterns, troubleshooting
- `docs/event-driven-without-monitor.md` — event-driven observation for harnesses with no Monitor tool; `scripts/cdp-wait.py` + `scripts/cdp-wait-prove.sh`
- **Python API:** `from chrome_agent.cdp_client import CDPClient, get_ws_url` + the generated typed domain classes (`chrome_agent.domains.*`), for driving CDP in-process; `CDPClient.send(method=..., params=...)` reaches any method, bindings or not.
