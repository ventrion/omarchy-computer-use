"""Keymap tables built from libxkbcommon, in a helper process.

Run as ``python3 -m omarchy_computer_use.xkb`` and it prints one JSON document:

* ``keymap`` — the xkb keymap text to hand to the compositor (the default evdev US layout)
* ``keys``   — keysym number -> [keycode, level, [modifier keys that select that level]]
* ``names``  — keysym name -> keysym number (``"Return"``, ``"a"``, ``"F5"``, …)
* ``mods``   — modifier (shift, ctrl, alt, logo, altgr, capslock) -> keycode of its key
* ``mod_masks`` — the same modifiers -> the xkb modifier mask they set (shift 1, ctrl 4, logo 64, …)

Keycodes here are Linux evdev codes, the numbers a compositor expects on the
wire: zwp_virtual_keyboard_v1.key carries them, and the compositor adds 8 to
get the xkb keycode (libxkbcommon numbers the evdev layout from 9, evdev from 1).

The compositor compiles the uploaded keymap and decodes the keycodes that are
sent against it, so with this real layout injected keys look exactly like the
ones the physical keyboard produces — which is what makes Hyprland keybinds fire.
Hyprland does not update a virtual keyboard's modifier state from its key events
though, so modifiers have to be reported with the protocol's modifiers request,
which is what the masks are for.

The native calls live in this short-lived process rather than in the MCP server
on purpose: a wrong FFI signature can only ever crash this helper.
"""

from __future__ import annotations

import ctypes
import json
import sys

# Modifier keys this package can press, as xkb keysym numbers (X11 keysym values).
SHIFT_L, CAPS_LOCK, CONTROL_L, ALT_L, SUPER_L = 0xFFE1, 0xFFE5, 0xFFE3, 0xFFE9, 0xFFEB
ISO_LEVEL3_SHIFT = 0xFE03

# xkb keycodes of the evdev layout are the Linux evdev codes plus this offset.
XKB_KEYCODE_OFFSET = 8

# The modifiers this package can report, and the keysym of the key that sets each.
MODIFIER_KEYS = (
    ("shift", SHIFT_L),
    ("capslock", CAPS_LOCK),
    ("ctrl", CONTROL_L),
    ("alt", ALT_L),
    ("logo", SUPER_L),
    ("altgr", ISO_LEVEL3_SHIFT),
)

# libxkbcommon constants: xkb_state_update_key and xkb_state_serialize_mods.
XKB_KEY_UP, XKB_KEY_DOWN = 0, 1
XKB_STATE_MODS_DEPRESSED, XKB_STATE_MODS_LATCHED, XKB_STATE_MODS_LOCKED = 1, 2, 4

# xkb modifier index names as libxkbcommon knows them, and the modifier key that sets each.
_MOD_KEYS = {"Shift": "shift", "Control": "ctrl", "Mod1": "alt", "Mod4": "logo", "Mod5": "altgr"}
# Fallback when the library cannot say which modifiers select a level (pre-1.0).
_LEVEL_MODS = {0: [], 1: ["shift"], 2: ["altgr"], 3: ["shift", "altgr"]}


class RuleNames(ctypes.Structure):
    _fields_ = [
        ("rules", ctypes.c_char_p),
        ("model", ctypes.c_char_p),
        ("layout", ctypes.c_char_p),
        ("variant", ctypes.c_char_p),
        ("options", ctypes.c_char_p),
    ]


def _load():
    """The xkbcommon functions this module uses, each with its signature fixed once.

    The function objects are kept in a namespace and only called through it: ctypes
    does not cache the object behind `lib.name`, so a signature set on one lookup
    would not apply to the next one — and an untyped pointer comes back truncated.
    """

    class Functions:
        pass

    xkb = ctypes.CDLL("libxkbcommon.so.0")
    void_p, u32, i32 = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int32
    signatures = {
        "xkb_context_new": ([ctypes.c_int], void_p),
        "xkb_keymap_new_from_names": ([void_p, ctypes.POINTER(RuleNames), ctypes.c_int], void_p),
        "xkb_keymap_get_as_string": ([void_p, ctypes.c_int], ctypes.c_char_p),
        "xkb_keymap_min_keycode": ([void_p], u32),
        "xkb_keymap_max_keycode": ([void_p], u32),
        "xkb_keymap_num_levels_for_key": ([void_p, u32, u32], u32),
        "xkb_keymap_key_get_syms_by_level": ([void_p, u32, u32, u32, ctypes.POINTER(ctypes.POINTER(i32))], ctypes.c_int),
        "xkb_keysym_get_name": ([i32, ctypes.c_char_p, ctypes.c_size_t], ctypes.c_int),
        "xkb_keymap_mod_get_index": ([void_p, ctypes.c_char_p], u32),
        # the modifier mask a key sets is whatever an xkb state says after pressing it
        "xkb_state_new": ([void_p], void_p),
        "xkb_state_unref": ([void_p], None),
        "xkb_state_update_key": ([void_p, u32, i32], i32),
        "xkb_state_serialize_mods": ([void_p, i32], u32),
        # optional: without it levels fall back to the standard shift / altgr pattern
        "xkb_keymap_key_get_mods_for_level": ([void_p, u32, u32, u32, ctypes.POINTER(u32), ctypes.c_size_t], ctypes.c_size_t),
    }
    functions = Functions()
    for name, (argtypes, restype) in signatures.items():
        try:
            function = getattr(xkb, name)
        except AttributeError:  # xkb_keymap_key_get_mods_for_level needs libxkbcommon 1.0
            function = None
        if function is not None:
            function.argtypes = argtypes
            function.restype = restype
        setattr(functions, name, function)
    return functions


def build() -> dict:
    xkb = _load()
    i32 = ctypes.c_int32
    context = xkb.xkb_context_new(0)
    if not context:
        raise RuntimeError("xkb_context_new failed")
    rules = RuleNames(b"evdev", b"", b"us", b"", b"")
    keymap = xkb.xkb_keymap_new_from_names(context, ctypes.byref(rules), 0)
    if not keymap:
        raise RuntimeError("could not compile the default US keymap")
    raw = xkb.xkb_keymap_get_as_string(keymap, 1)  # XKB_KEYMAP_FORMAT_TEXT_V1
    if not raw:
        raise RuntimeError("xkb_keymap_get_as_string failed")

    mod_bits = {}
    for index_name, key in _MOD_KEYS.items():
        index = xkb.xkb_keymap_mod_get_index(keymap, index_name.encode())
        if index != 0xFFFFFFFF:
            mod_bits[1 << index] = key
    known_mask = sum(mod_bits)

    keys: dict[str, list] = {}
    names: dict[str, int] = {}
    buffer = ctypes.create_string_buffer(64)
    syms = ctypes.POINTER(i32)()
    for keycode in range(xkb.xkb_keymap_min_keycode(keymap), xkb.xkb_keymap_max_keycode(keymap) + 1):
        for level in range(xkb.xkb_keymap_num_levels_for_key(keymap, keycode, 0)):
            count = xkb.xkb_keymap_key_get_syms_by_level(keymap, keycode, 0, level, ctypes.byref(syms))
            for index in range(max(0, count)):
                keysym = syms[index]
                xkb.xkb_keysym_get_name(keysym, buffer, 64)
                names[buffer.value.decode()] = keysym
                if str(keysym) in keys:
                    continue  # keep the first (lowest keycode, lowest level) way to type a symbol
                keys[str(keysym)] = [keycode - XKB_KEYCODE_OFFSET, level, _level_modifiers(xkb.xkb_keymap_key_get_mods_for_level, keymap, keycode, level, mod_bits, known_mask)]

    modifier_codes, modifier_masks = {}, {}
    for modifier, keysym in MODIFIER_KEYS:
        entry = keys.get(str(keysym))
        if not entry:
            continue
        modifier_codes[modifier] = entry[0]
        # a fresh state per key: Caps Lock stays locked after its key is released
        state = xkb.xkb_state_new(keymap)
        if not state:
            raise RuntimeError("xkb_state_new failed")
        xkb.xkb_state_update_key(state, entry[0] + XKB_KEYCODE_OFFSET, XKB_KEY_DOWN)
        modifier_masks[modifier] = xkb.xkb_state_serialize_mods(state, XKB_STATE_MODS_DEPRESSED | XKB_STATE_MODS_LATCHED | XKB_STATE_MODS_LOCKED)
        xkb.xkb_state_unref(state)
    missing = {"shift", "ctrl", "alt", "logo"} - set(modifier_codes)
    if missing:
        raise RuntimeError(f"the keymap has no key for {sorted(missing)}")

    return {"keymap": raw.decode("ascii"), "keys": keys, "names": names, "mods": modifier_codes, "mod_masks": modifier_masks}


def _level_modifiers(mods_for_level, keymap, keycode: int, level: int, mod_bits: dict[int, str], known_mask: int) -> list[str]:
    """The modifier keys to hold so `keycode` produces its symbol at `level`."""
    if mods_for_level is None:
        return _LEVEL_MODS.get(level, [])
    masks = (ctypes.c_uint32 * 8)()
    available = mods_for_level(keymap, keycode, 0, level, masks, 8)
    candidates = [masks[i] for i in range(min(available, 8)) if masks[i] & ~known_mask == 0]
    if not candidates:
        return _LEVEL_MODS.get(level, [])
    best = min(candidates, key=lambda m: bin(m).count("1"))
    return [mod_bits[bit] for bit in sorted(mod_bits, reverse=True) if best & bit]


def main() -> int:
    try:
        document = build()
    except (OSError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    json.dump(document, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
