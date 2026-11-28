from __future__ import annotations


_NAMED_KEYS = {
    "mouse1": 0x01,
    "mouse2": 0x02,
    "mouse3": 0x04,
    "mouse4": 0x05,
    "mouse5": 0x06,
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "alt": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
}
_NAMED_KEYS.update({f"f{number}": 0x6F + number for number in range(1, 25)})


def parse_hotkey(value: object) -> tuple[str, int]:
    """Return a canonical key label and its Windows virtual-key code."""

    if not isinstance(value, str):
        raise ValueError("scoreboard_key must be a key name string")
    canonical = value.strip().casefold().replace("_", "").replace("-", "")
    aliases = {
        "return": "enter",
        "esc": "escape",
        "control": "ctrl",
        "lmb": "mouse1",
        "rmb": "mouse2",
        "mmb": "mouse3",
        "xbutton1": "mouse4",
        "xbutton2": "mouse5",
        "pgup": "pageup",
        "pgdn": "pagedown",
    }
    canonical = aliases.get(canonical, canonical)
    if canonical in _NAMED_KEYS:
        return canonical, _NAMED_KEYS[canonical]
    if len(canonical) == 1 and (
        "a" <= canonical <= "z" or "0" <= canonical <= "9"
    ):
        return canonical.upper(), ord(canonical.upper())
    raise ValueError(
        "unsupported scoreboard_key; use Tab, A-Z, 0-9, F1-F24, "
        "Space, Enter, Ctrl, Alt, Shift, arrows, or Mouse1-Mouse5"
    )
