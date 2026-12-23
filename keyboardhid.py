"""SDCINNOVATION Y03 (0816:06a1) userspace HID protocol."""

from __future__ import annotations

import argparse
import json
import os
import select
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable


VID = 0x0816
PID = 0x06A1
INTERFACE = 2
REPORT_SIZE = 64
Y03_KEY_COUNT = 19
Y03_VISIBLE_KEYS = {
    0: "右侧按键（网页默认 WIN+D）",
    1: "中间按键（网页默认 Ctrl+V）",
    2: "左侧按键（网页默认 Ctrl+C）",
    3: "旋钮按下（网页默认静音）",
    4: "旋钮方向一（网页默认音量-）",
    5: "旋钮方向二（网页默认音量+）",
}
LIGHT_EFFECTS = {"off": 0, "static": 1, "breathing": 2, "spectrum": 4, "raindrop": 9}

_REPORT_DESCRIPTOR = bytes.fromhex(
    "06 00 ff 09 02 a1 01 19 00 2a ff 00 15 00 26 ff 00 "
    "75 08 95 40 81 00 19 00 2a ff 00 91 00 c0"
)
_MODIFIERS = {
    "ctrl": 0x01,
    "lctrl": 0x01,
    "shift": 0x02,
    "lshift": 0x02,
    "alt": 0x04,
    "lalt": 0x04,
    "win": 0x08,
    "meta": 0x08,
    "lwin": 0x08,
    "rctrl": 0x10,
    "rshift": 0x20,
    "ralt": 0x40,
    "rwin": 0x80,
}
_KEYS = {
    "enter": 40,
    "escape": 41,
    "esc": 41,
    "backspace": 42,
    "tab": 43,
    "space": 44,
    "minus": 45,
    "equal": 46,
    "leftbracket": 47,
    "rightbracket": 48,
    "backslash": 49,
    "semicolon": 51,
    "quote": 52,
    "grave": 53,
    "comma": 54,
    "period": 55,
    "slash": 56,
    "capslock": 57,
    "printscreen": 70,
    "scrolllock": 71,
    "pause": 72,
    "insert": 73,
    "home": 74,
    "pageup": 75,
    "delete": 76,
    "end": 77,
    "pagedown": 78,
    "right": 79,
    "left": 80,
    "down": 81,
    "up": 82,
    "numlock": 83,
    "menu": 101,
    "lctrl": 224,
    "lshift": 225,
    "lalt": 226,
    "lwin": 227,
    "rctrl": 228,
    "rshift": 229,
    "ralt": 230,
    "rwin": 231,
}
_MEDIA = {
    "volumeup": 233,
    "volup": 233,
    "volumedown": 234,
    "voldown": 234,
    "mute": 226,
    "playpause": 205,
    "stop": 183,
    "previoustrack": 182,
    "prev": 182,
    "nexttrack": 181,
    "next": 181,
}
_MACRO_FLAG = {"mouse": 3, "keyboard": 2, "wheel_vertical": 4, "wheel_horizontal": 5}
_MACRO_KIND = {value: key for key, value in _MACRO_FLAG.items()}
_MOUSE_BUTTON = {"left": 1, "right": 2, "middle": 4, "forward": 8, "back": 16}


class ProtocolError(OSError):
    """The device returned a malformed or unexpected report."""


def _name(value: str) -> str:
    return "".join(character for character in value.lower() if character.isalnum())


def _byte(value: int, label: str) -> int:
    if not isinstance(value, int) or not 0 <= value <= 0xFF:
        raise ValueError(f"{label} must be an integer from 0 to 255")
    return value


def keyboard_usage(key: str | int) -> int:
    """Convert a common key name to its USB HID Keyboard usage."""
    if isinstance(key, int):
        return _byte(key, "key")
    normalized = _name(key)
    if len(normalized) == 1 and "a" <= normalized <= "z":
        return ord(normalized) - ord("a") + 4
    if len(normalized) == 1 and normalized.isdigit():
        return 39 if normalized == "0" else 29 + int(normalized)
    if normalized.startswith("f") and normalized[1:].isdigit():
        number = int(normalized[1:])
        if 1 <= number <= 12:
            return 57 + number
        if 13 <= number <= 24:
            return 91 + number
    try:
        return _KEYS[normalized]
    except KeyError as error:
        raise ValueError(f"unknown keyboard key: {key!r}; pass a numeric HID usage instead") from error


def modifier_mask(*modifiers: str) -> int:
    mask = 0
    for modifier in modifiers:
        try:
            mask |= _MODIFIERS[_name(modifier)]
        except KeyError as error:
            raise ValueError(f"unknown modifier: {modifier!r}") from error
    return mask


def media_usage(action: str | int) -> int:
    if isinstance(action, int):
        return _byte(action, "media action")
    try:
        return _MEDIA[_name(action)]
    except KeyError as error:
        raise ValueError(f"unknown media action: {action!r}; pass a numeric HID usage instead") from error


@dataclass(frozen=True, slots=True)
class KeyBinding:
    type: int
    value1: int = 0
    value2: int = 0
    value3: int = 0

    def __post_init__(self) -> None:
        for label in ("type", "value1", "value2", "value3"):
            _byte(getattr(self, label), label)

    def __bytes__(self) -> bytes:
        return bytes((self.type, self.value1, self.value2, self.value3))

    @classmethod
    def keyboard(cls, key: str | int, *modifiers: str) -> KeyBinding:
        return cls(0x20, modifier_mask(*modifiers), keyboard_usage(key), 0)

    @classmethod
    def media(cls, action: str | int) -> KeyBinding:
        return cls(0x30, media_usage(action), 0, 0)

    @classmethod
    def disabled(cls) -> KeyBinding:
        return cls(0x13, 0, 0, 0)

    @classmethod
    def macro(cls, slot: int) -> KeyBinding:
        if not 0 <= slot < 16:
            raise ValueError("macro slot must be from 0 to 15")
        return cls(0x60, slot, 1, 0)


@dataclass(frozen=True, slots=True)
class MacroAction:
    delay_ms: int
    kind: str
    code: int
    pressed: bool

    def __post_init__(self) -> None:
        if not 0 <= self.delay_ms <= 0xFFFF:
            raise ValueError("macro delay must be from 0 to 65535 ms")
        if self.kind not in _MACRO_FLAG:
            raise ValueError(f"unknown macro action kind: {self.kind!r}")
        _byte(self.code, "macro code")
        if not isinstance(self.pressed, bool):
            raise ValueError("pressed must be a bool")

    @classmethod
    def key(cls, key: str | int, *, pressed: bool, delay_ms: int = 1) -> MacroAction:
        return cls(delay_ms, "keyboard", keyboard_usage(key), pressed)

    @classmethod
    def mouse(cls, button: str | int, *, pressed: bool, delay_ms: int = 1) -> MacroAction:
        if isinstance(button, str):
            try:
                button = _MOUSE_BUTTON[_name(button)]
            except KeyError as error:
                raise ValueError(f"unknown mouse button: {button!r}") from error
        return cls(delay_ms, "mouse", _byte(button, "mouse button"), pressed)

    @classmethod
    def wheel(cls, direction: str, *, horizontal: bool = False, delay_ms: int = 1) -> MacroAction:
        direction = _name(direction)
        codes = {"left": 0xFF, "right": 1} if horizontal else {"up": 1, "down": 0xFF}
        try:
            code = codes[direction]
        except KeyError as error:
            raise ValueError(f"invalid wheel direction: {direction!r}") from error
        return cls(delay_ms, "wheel_horizontal" if horizontal else "wheel_vertical", code, False)


@dataclass(frozen=True, slots=True)
class KeyboardConfig:
    version: int
    pid: int
    firmware: int
    work_mode: int
    link_status: int
    battery: int
    charging: int
    profile_count: int
    profile: int
    layer_count: int
    layer: int
    auto_sleep_seconds: int
    serial_number: str


@dataclass(frozen=True, slots=True)
class LightConfig:
    light_type: int
    mode: int
    brightness: int
    speed: int
    direction: int
    custom_color: bool
    single_color_index: int
    hue: int
    saturation: int
    value: int


def _is_y03(hidraw: Path) -> bool:
    try:
        properties = dict(
            line.split("=", 1)
            for line in (hidraw / "device" / "uevent").read_text().splitlines()
            if "=" in line
        )
        _, vendor, product = properties["HID_ID"].split(":")
        interface = int((hidraw / "device" / ".." / "bInterfaceNumber").read_text().strip(), 16)
        descriptor = (hidraw / "device" / "report_descriptor").read_bytes()
    except (FileNotFoundError, KeyError, PermissionError, ValueError):
        return False
    return (
        int(vendor, 16) == VID
        and int(product, 16) == PID
        and interface == INTERFACE
        and descriptor == _REPORT_DESCRIPTOR
    )


def _verify_device(path: str | os.PathLike[str]) -> str:
    supplied = os.fspath(path)
    resolved = Path(supplied).resolve()
    hidraw = Path("/sys/class/hidraw") / resolved.name
    if resolved.parent != Path("/dev") or not resolved.is_char_device() or not _is_y03(hidraw):
        raise ValueError(f"{supplied} is not the Y03 vendor HID interface")
    return supplied


def find_device() -> str:
    """Find the Y03 vendor interface, avoiding its two keyboard interfaces."""
    for hidraw in sorted(Path("/sys/class/hidraw").glob("hidraw*")):
        if _is_y03(hidraw):
            return f"/dev/{hidraw.name}"
    raise FileNotFoundError("SDCINNOVATION Y03 vendor HID interface (0816:06a1, interface 2) not found")


def _make_frame(command: int, data: Iterable[int] = ()) -> bytes:
    payload = bytes((_byte(command, "command"),)) + bytes(data)
    if len(payload) > REPORT_SIZE:
        raise ValueError("command and data exceed the 64-byte HID payload")
    return b"\0" + payload.ljust(REPORT_SIZE, b"\0")


def _parse_keyboard_config(reply: bytes) -> KeyboardConfig:
    if len(reply) != REPORT_SIZE or reply[:2] != b"\xaa\x05" or reply[2] < 14:
        raise ProtocolError(f"invalid keyboard config reply: {reply.hex(' ')}")
    length = reply[2]
    payload = reply[5:43]
    little = lambda offset: int.from_bytes(payload[offset : offset + 2], "little")
    serial = bytes(payload[16:38]).split(b"\0", 1)[0].decode("ascii", "replace") if length >= 40 else ""
    return KeyboardConfig(
        version=little(0),
        pid=little(2),
        firmware=little(4),
        work_mode=payload[6],
        link_status=payload[7],
        battery=payload[8],
        charging=payload[9],
        profile_count=payload[10],
        profile=payload[11],
        layer_count=payload[12],
        layer=payload[13],
        auto_sleep_seconds=little(14) if length >= 16 else 0,
        serial_number=serial,
    )


def _parse_light_config(reply: bytes) -> LightConfig:
    if len(reply) != REPORT_SIZE or reply[:2] != b"\xaa\x0a" or reply[2] < 11:
        raise ProtocolError(f"invalid light config reply: {reply.hex(' ')}")
    data = reply[5:16]
    return LightConfig(
        light_type=data[0],
        mode=data[2],
        brightness=data[3],
        speed=data[4],
        direction=data[5],
        custom_color=bool(data[6]),
        single_color_index=data[7],
        hue=360 * data[8] // 255,
        saturation=100 * data[9] // 255,
        value=100 * data[10] // 255,
    )


def parse_macro_data(data: bytes | bytearray) -> list[list[MacroAction]]:
    """Decode the website's 4096-byte M0..M15 macro image."""
    if len(data) != 4096:
        raise ValueError("macro data must be exactly 4096 bytes")
    macros: list[list[MacroAction]] = []
    for slot in range(16):
        pointer_bytes = data[slot * 2 : slot * 2 + 2]
        pointer = int.from_bytes(pointer_bytes, "little")
        if pointer in (0, 0xFFFF):
            macros.append([])
            continue
        if not 64 <= pointer <= 4092 or pointer % 4:
            raise ProtocolError(f"macro M{slot} has invalid pointer {pointer}")
        actions: list[MacroAction] = []
        for offset in range(pointer, 4096, 4):
            delay = int.from_bytes(data[offset : offset + 2], "little")
            flags, code = data[offset + 2 : offset + 4]
            if flags == 0:
                break
            try:
                kind = _MACRO_KIND[flags & 0x3F]
            except KeyError as error:
                raise ProtocolError(f"macro M{slot} has unknown flags 0x{flags:02x}") from error
            actions.append(MacroAction(delay, kind, code, bool(flags & 0x40)))
            if flags & 0x80:
                break
        else:
            raise ProtocolError(f"macro M{slot} has no terminating action")
        macros.append(actions)
    return macros


def build_macro_data(macros: Iterable[Iterable[MacroAction]]) -> bytes:
    """Encode up to 16 macros and clear every unused byte/pointer."""
    slots = [list(actions) for actions in macros]
    if len(slots) > 16:
        raise ValueError("at most 16 macro slots are supported")
    slots.extend([] for _ in range(16 - len(slots)))
    image = bytearray([0xFF] * 64 + [0] * 4032)
    offset = 64
    for slot, actions in enumerate(slots):
        if not actions:
            continue
        # The website treats any pointer whose low byte is 00 as empty.
        if offset & 0xFF == 0:
            offset += 4
        if offset + len(actions) * 4 > len(image):
            raise ValueError("macro actions exceed the 4096-byte macro area")
        image[slot * 2 : slot * 2 + 2] = offset.to_bytes(2, "little")
        for index, action in enumerate(actions):
            if not isinstance(action, MacroAction):
                raise TypeError("every macro entry must be a MacroAction")
            flags = _MACRO_FLAG[action.kind] | (0x40 if action.pressed else 0)
            if index == len(actions) - 1:
                flags |= 0x80
            image[offset : offset + 4] = action.delay_ms.to_bytes(2, "little") + bytes((flags, action.code))
            offset += 4
    return bytes(image)


class KeyboardHID:
    def __init__(self, path: str | os.PathLike[str] | None = None, *, timeout: float = 0.5):
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._auto_path = path is None
        self.path = _verify_device(path) if path is not None else find_device()
        self.timeout = timeout
        self._fd: int | None = None
        self._lock = threading.RLock()
        self._events: deque[bytes] = deque()

    def open(self) -> KeyboardHID:
        with self._lock:
            if self._fd is None:
                self.path = find_device() if self._auto_path else _verify_device(self.path)
                self._fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
        return self

    def close(self) -> None:
        with self._lock:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> KeyboardHID:
        return self.open()

    def __exit__(self, *_: object) -> None:
        self.close()

    def _drain(self) -> None:
        assert self._fd is not None
        while True:
            try:
                reply = self._read_report()
            except BlockingIOError:
                return
            if not reply:
                self.close()
                raise ProtocolError(f"{self.path} disconnected")
            if len(reply) != REPORT_SIZE:
                self.close()
                raise ProtocolError(f"expected 64 stale-report bytes, got {len(reply)}")
            if reply[:2] == b"\xaa\xfa":
                self._events.append(reply)

    def _read_report(self) -> bytes:
        assert self._fd is not None
        try:
            return os.read(self._fd, REPORT_SIZE)
        except BlockingIOError:
            raise
        except OSError:
            self.close()
            raise

    def _write_report(self, frame: bytes) -> int:
        assert self._fd is not None
        try:
            return os.write(self._fd, frame)
        except OSError:
            self.close()
            raise

    def _select(self, *, read: bool = False, write: bool = False, timeout: float) -> tuple[list[int], list[int]]:
        assert self._fd is not None
        try:
            readable, writable, _ = select.select([self._fd] if read else [], [self._fd] if write else [], [], timeout)
            return readable, writable
        except OSError:
            self.close()
            raise

    def pop_event(self) -> bytes | None:
        """Poll once and return the oldest AA FA notification, if any."""
        with self._lock:
            if self._fd is not None:
                self._drain()
            return self._events.popleft() if self._events else None

    def exchange(
        self,
        command: int,
        data: Iterable[int] = (),
        *,
        expect: int | Callable[[bytes], bool] | None = None,
        timeout: float | None = None,
    ) -> bytes:
        """Send one 64-byte command and wait for one matching 64-byte reply."""
        frame = _make_frame(command, data)
        if callable(expect):
            matches = expect
        elif expect is None:
            matches = lambda _reply: True
        else:
            expected = _byte(expect, "expected reply command")
            matches = lambda reply: reply[1] == expected
        wait = self.timeout if timeout is None else timeout
        if wait <= 0:
            raise ValueError("timeout must be positive")
        with self._lock:
            self.open()
            assert self._fd is not None
            self._drain()
            deadline = time.monotonic() + wait
            _, writable = self._select(write=True, timeout=wait)
            if not writable:
                self.close()
                raise TimeoutError(f"timed out writing to {self.path}")
            if self._write_report(frame) != len(frame):
                self.close()
                raise ProtocolError("hidraw accepted a partial report")
            unexpected: bytes | None = None
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    detail = f"; last reply was {unexpected.hex(' ')}" if unexpected else ""
                    self.close()
                    raise TimeoutError(
                        f"timed out waiting for {self.path}{detail}; a preceding write may still have taken effect"
                    )
                readable, _ = self._select(read=True, timeout=remaining)
                if not readable:
                    continue
                try:
                    reply = self._read_report()
                except BlockingIOError:
                    continue
                if len(reply) != REPORT_SIZE:
                    self.close()
                    raise ProtocolError(f"expected 64 reply bytes, got {len(reply)}")
                if reply[:2] == b"\xaa\xfa":
                    self._events.append(reply)
                    continue
                if reply[0] != 0xAA:
                    self.close()
                    raise ProtocolError(f"unexpected reply prefix: {reply.hex(' ')}")
                if matches(reply):
                    return reply
                unexpected = reply

    def get_config(self) -> KeyboardConfig:
        return _parse_keyboard_config(self.exchange(0x06, [0x05], expect=0x05))

    def get_keys(self, *, layer: int = 0, count: int = Y03_KEY_COUNT) -> list[KeyBinding]:
        _byte(layer, "layer")
        if not 1 <= count <= 144:
            raise ValueError("count must be from 1 to 144")
        raw = bytearray()
        for offset in range(0, count * 4, 56):
            reply = self.exchange(
                0x06,
                [0x08, 58, offset & 0xFF, offset >> 8, 0, layer],
                expect=lambda report, offset=offset: report[1:5]
                == bytes((0x07, 58, offset & 0xFF, offset >> 8))
                and report[6] == layer,
            )
            raw.extend(reply[8 : 8 + min(56, count * 4 - offset)])
        return [KeyBinding(*raw[offset : offset + 4]) for offset in range(0, count * 4, 4)]

    def set_key(self, index: int, binding: KeyBinding, *, layer: int = 0) -> None:
        if not 0 <= index < Y03_KEY_COUNT:
            raise ValueError(f"index must be from 0 to {Y03_KEY_COUNT - 1}")
        _byte(layer, "layer")
        offset = index * 4
        self.exchange(
            0x06,
            [0x10, 7, offset & 0xFF, offset >> 8, 0, layer, 0, *bytes(binding)],
        )

    def get_key_colors(self, *, count: int = Y03_KEY_COUNT) -> list[str]:
        if not 1 <= count <= 85:
            raise ValueError("count must be from 1 to 85")
        raw = bytearray()
        for offset in range(0, count * 3, 56):
            reply = self.exchange(
                0x06,
                [0x13, 58, offset & 0xFF, offset >> 8],
                expect=lambda report, offset=offset: report[1:5]
                == bytes((0x13, 58, offset & 0xFF, offset >> 8)),
            )
            raw.extend(reply[8 : 8 + min(56, count * 3 - offset)])
        return [f"#{raw[offset]:02X}{raw[offset + 1]:02X}{raw[offset + 2]:02X}" for offset in range(0, count * 3, 3)]

    def set_key_color(self, index: int, color: str) -> None:
        if not 0 <= index < Y03_KEY_COUNT:
            raise ValueError(f"index must be from 0 to {Y03_KEY_COUNT - 1}")
        try:
            rgb = bytes.fromhex(color.removeprefix("#"))
        except ValueError as error:
            raise ValueError("color must be RRGGBB or #RRGGBB") from error
        if len(rgb) != 3:
            raise ValueError("color must be RRGGBB or #RRGGBB")
        offset = index * 3
        self.exchange(0x06, [0x14, 3, offset & 0xFF, offset >> 8, 0, 0, 0, *rgb])

    def get_light(self) -> LightConfig:
        return _parse_light_config(self.exchange(0x06, [0x0A], expect=0x0A))

    def set_ram_rgb(self, *colors: tuple[int, int, int]) -> None:
        """Y03 RGB v1: one color for all keys or three RGB tuples from left to right."""
        if len(colors) == 1:
            colors *= 3
        if len(colors) != 3:
            raise ValueError("expected one RGB tuple or three from left to right")
        # The display buffer is ordered right to left, with BRG channels.
        pixels = bytes(channel for r, g, b in reversed(colors) for channel in (b, r, g))
        payload = bytes((0x20, 9, 0x59)) + pixels
        self.exchange(0x06, payload, expect=lambda reply: reply[1:13] == payload)

    def set_light(
        self,
        mode: str | int,
        *,
        brightness: int = 3,
        speed: int = 1,
        direction: int = 0,
        custom_color: bool = False,
        hue: int = 0,
        saturation: int = 100,
        value: int = 100,
    ) -> None:
        if isinstance(mode, str):
            try:
                mode = LIGHT_EFFECTS[_name(mode)]
            except KeyError as error:
                raise ValueError(f"unknown light effect: {mode!r}") from error
        _byte(mode, "mode")
        for number, label in ((brightness, "brightness"), (speed, "speed"), (direction, "direction")):
            _byte(number, label)
        if not 0 <= hue <= 360 or not 0 <= saturation <= 100 or not 0 <= value <= 100:
            raise ValueError("hue must be 0..360 and saturation/value must be 0..100")
        color = int(custom_color and mode != 0)
        hsv = (hue * 255 // 360, saturation * 255 // 100, value * 255 // 100)
        self.exchange(0x06, [0x0B, 11, 0, 0, 1, 0, mode, brightness, speed, direction, color, 0, *hsv])

    def get_macro_data(self) -> bytes:
        data = bytearray()
        for offset in range(0, 4096, 56):
            length = min(56, 4096 - offset)
            reply = self.exchange(
                0x06,
                [0x0C, length, offset & 0xFF, offset >> 8],
                expect=lambda report, offset=offset, length=length: report[1:5]
                == bytes((0x0C, length, offset & 0xFF, offset >> 8)),
            )
            data.extend(reply[8 : 8 + length])
        return bytes(data)

    def get_macros(self) -> list[list[MacroAction]]:
        return parse_macro_data(self.get_macro_data())

    def set_macro_data(self, data: bytes | bytearray) -> None:
        if len(data) != 4096:
            raise ValueError("macro data must be exactly 4096 bytes so stale records are erased")
        for offset in range(0, len(data), 59):
            chunk = data[offset : offset + 59]
            self.exchange(0x06, [0x0D, len(chunk), offset & 0xFF, offset >> 8, *chunk])

    def set_macros(self, macros: Iterable[Iterable[MacroAction]]) -> None:
        self.set_macro_data(build_macro_data(macros))

    def reset_macros(self, *, confirm: bool = False) -> None:
        if not confirm:
            raise ValueError("reset_macros(confirm=True) is required")
        self.exchange(0x06, [0x0F, 0x04])

    def factory_reset(self, *, confirm: bool = False) -> None:
        if not confirm:
            raise ValueError("factory_reset(confirm=True) is required")
        self.exchange(0x06, [0x0F, 0xFF])


def _main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", help="hidraw path; auto-detected when omitted")
    parser.add_argument("--timeout", type=float, default=0.5)
    subparsers = parser.add_subparsers(dest="action", required=True)
    subparsers.add_parser("info")
    keys = subparsers.add_parser("keys")
    keys.add_argument("--layer", type=int, default=0)
    keys.add_argument("--count", type=int, default=Y03_KEY_COUNT)
    subparsers.add_parser("light")
    subparsers.add_parser("colors")
    arguments = parser.parse_args()
    with KeyboardHID(arguments.device, timeout=arguments.timeout) as keyboard:
        if arguments.action == "info":
            result = asdict(keyboard.get_config())
        elif arguments.action == "keys":
            result = [
                {"index": index, "position": Y03_VISIBLE_KEYS.get(index, "保留槽位"), **asdict(binding)}
                for index, binding in enumerate(keyboard.get_keys(layer=arguments.layer, count=arguments.count))
            ]
        elif arguments.action == "light":
            result = asdict(keyboard.get_light())
        else:
            result = keyboard.get_key_colors()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _main()
