"""A US QWERTY keyboard, as CDP's Input.dispatchKeyEvent needs it described.

Pure data and lookups, no I/O. ``key_for_char`` says which physical key (and
whether Shift) types a character; characters a US keyboard cannot type
(emoji, CJK, accented letters) return None and are committed as text instead
(Input.insertText), the way an emoji picker or IME commits them.
"""

from typing import NamedTuple


class KeyInfo(NamedTuple):
    key: str        # KeyboardEvent.key, e.g. "a", "A", "!", "Enter"
    code: str       # KeyboardEvent.code, e.g. "KeyA", "Digit1", "Enter"
    vk: int         # windowsVirtualKeyCode
    shift: bool     # whether Shift must be held
    text: str       # the text the key inserts ("" for none; "\r" for Enter)


# Unshifted / shifted symbol on each non-letter, non-digit printable key.
_SYMBOL_KEYS = {
    "Backquote": ("`", "~", 192),
    "Minus": ("-", "_", 189),
    "Equal": ("=", "+", 187),
    "BracketLeft": ("[", "{", 219),
    "BracketRight": ("]", "}", 221),
    "Backslash": ("\\", "|", 220),
    "Semicolon": (";", ":", 186),
    "Quote": ("'", '"', 222),
    "Comma": (",", "<", 188),
    "Period": (".", ">", 190),
    "Slash": ("/", "?", 191),
}
_DIGIT_SHIFTED = ")!@#$%^&*("  # Shift+0 .. Shift+9

_CHAR_MAP: dict[str, KeyInfo] = {}
for _c in "abcdefghijklmnopqrstuvwxyz":
    _code = f"Key{_c.upper()}"
    _CHAR_MAP[_c] = KeyInfo(_c, _code, ord(_c.upper()), False, _c)
    _CHAR_MAP[_c.upper()] = KeyInfo(_c.upper(), _code, ord(_c.upper()), True, _c.upper())
for _d in range(10):
    _code = f"Digit{_d}"
    _CHAR_MAP[str(_d)] = KeyInfo(str(_d), _code, 48 + _d, False, str(_d))
    _s = _DIGIT_SHIFTED[_d]
    _CHAR_MAP[_s] = KeyInfo(_s, _code, 48 + _d, True, _s)
for _code, (_plain, _shifted, _vk) in _SYMBOL_KEYS.items():
    _CHAR_MAP[_plain] = KeyInfo(_plain, _code, _vk, False, _plain)
    _CHAR_MAP[_shifted] = KeyInfo(_shifted, _code, _vk, True, _shifted)
_CHAR_MAP[" "] = KeyInfo(" ", "Space", 32, False, " ")

# Keys with no character of their own (text "" except Enter, whose "\r" is
# what makes Chrome insert a line break).
NAMED_KEYS: dict[str, KeyInfo] = {
    "Enter": KeyInfo("Enter", "Enter", 13, False, "\r"),
    "Tab": KeyInfo("Tab", "Tab", 9, False, ""),
    "Backspace": KeyInfo("Backspace", "Backspace", 8, False, ""),
    "Delete": KeyInfo("Delete", "Delete", 46, False, ""),
    "Escape": KeyInfo("Escape", "Escape", 27, False, ""),
    "ArrowUp": KeyInfo("ArrowUp", "ArrowUp", 38, False, ""),
    "ArrowDown": KeyInfo("ArrowDown", "ArrowDown", 40, False, ""),
    "ArrowLeft": KeyInfo("ArrowLeft", "ArrowLeft", 37, False, ""),
    "ArrowRight": KeyInfo("ArrowRight", "ArrowRight", 39, False, ""),
    "Home": KeyInfo("Home", "Home", 36, False, ""),
    "End": KeyInfo("End", "End", 35, False, ""),
    "PageUp": KeyInfo("PageUp", "PageUp", 33, False, ""),
    "PageDown": KeyInfo("PageDown", "PageDown", 34, False, ""),
    "Space": KeyInfo(" ", "Space", 32, False, " "),
    "Shift": KeyInfo("Shift", "ShiftLeft", 16, False, ""),
    "Control": KeyInfo("Control", "ControlLeft", 17, False, ""),
    "Alt": KeyInfo("Alt", "AltLeft", 18, False, ""),
    "Meta": KeyInfo("Meta", "MetaLeft", 91, False, ""),
}
_NAME_ALIASES = {
    "return": "Enter", "esc": "Escape", "ctrl": "Control", "control": "Control",
    "cmd": "Meta", "meta": "Meta", "super": "Meta", "alt": "Alt", "option": "Alt",
    "shift": "Shift", "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft",
    "right": "ArrowRight", "del": "Delete", "bs": "Backspace", "space": "Space",
    "pgup": "PageUp", "pgdn": "PageDown",
}

# CDP's modifiers bit field.
MODIFIER_BITS = {"Alt": 1, "Control": 2, "Meta": 4, "Shift": 8}

_CODE_TO_VK = {info.code: info.vk for info in list(_CHAR_MAP.values()) + list(NAMED_KEYS.values())}


def key_for_char(char: str) -> KeyInfo | None:
    """The key that types ``char`` on a US keyboard, or None if none does."""
    if char == "\n":
        return NAMED_KEYS["Enter"]
    return _CHAR_MAP.get(char)


def named_key(name: str) -> KeyInfo:
    """A key by name ("Enter", "esc", "ArrowDown", "a", ...). Raises KeyError."""
    if name in NAMED_KEYS:
        return NAMED_KEYS[name]
    alias = _NAME_ALIASES.get(name.lower())
    if alias:
        return NAMED_KEYS[alias]
    for known in NAMED_KEYS:
        if known.lower() == name.lower():
            return NAMED_KEYS[known]
    if len(name) == 1 and name in _CHAR_MAP:
        return _CHAR_MAP[name]
    raise KeyError(f"unknown key name: {name!r}")


def vk_for_code(code: str) -> int:
    return _CODE_TO_VK.get(code, 0)


# QWERTY rows with each row's horizontal offset in key widths, for typos.
_ROWS = [("1234567890", 0.0), ("qwertyuiop", 0.5), ("asdfghjkl", 0.75), ("zxcvbnm", 1.25)]
_POS = {c: (x + off, y) for y, (row, off) in enumerate(_ROWS) for x, c in enumerate(row)}


def neighbours(char: str) -> list[str]:
    """Keys physically next to ``char`` (same case), for a plausible typo."""
    lower = char.lower()
    if lower not in _POS:
        return []
    x, y = _POS[lower]
    found = [c for c, (cx, cy) in _POS.items()
             if c != lower and abs(cy - y) <= 1 and abs(cx - x) <= 1.0 and c.isalpha() == lower.isalpha()]
    return [c.upper() for c in found] if char.isupper() else found
