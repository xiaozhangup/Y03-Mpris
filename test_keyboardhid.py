import queue
import socket
import threading
import unittest
from collections import deque
from io import BytesIO

from PIL import Image

from keyboardhid import (
    KeyBinding,
    KeyboardHID,
    LightConfig,
    MacroAction,
    build_macro_data,
    _make_frame,
    _parse_keyboard_config,
    keyboard_usage,
    modifier_mask,
    parse_macro_data,
)
from mpris_cover_light import cover_palette, desired_mode, dominant_cover_color, led_swatch, light_matches


class ProtocolTest(unittest.TestCase):
    def test_hidraw_frame(self):
        frame = _make_frame(0x06, [0x05])
        self.assertEqual(len(frame), 65)
        self.assertEqual(frame[:4], b"\x00\x06\x05\x00")

    def test_live_config_reply_parser(self):
        reply = bytes.fromhex(
            "aa 05 0e 00 00 01 00 a1 06 64 00 00 01 32 00 00 00 02 00"
        ).ljust(64, b"\0")
        config = _parse_keyboard_config(reply)
        self.assertEqual((config.version, config.pid, config.firmware), (1, 0x06A1, 100))
        self.assertEqual((config.link_status, config.battery, config.layer_count), (1, 50, 2))

    def test_binding_helpers(self):
        self.assertEqual(keyboard_usage("A"), 4)
        self.assertEqual(keyboard_usage("F24"), 115)
        self.assertEqual(modifier_mask("ctrl", "shift"), 3)
        self.assertEqual(bytes(KeyBinding.keyboard("c", "ctrl")), b"\x20\x01\x06\x00")
        self.assertEqual(bytes(KeyBinding.media("volume_up")), b"\x30\xe9\x00\x00")

    def test_macro_round_trip(self):
        macros = [[
            MacroAction.key("lctrl", pressed=True),
            MacroAction.key("c", pressed=True, delay_ms=12),
            MacroAction.key("c", pressed=False),
            MacroAction.key("lctrl", pressed=False),
        ]]
        image = build_macro_data(macros)
        self.assertEqual(len(image), 4096)
        self.assertEqual(parse_macro_data(image)[0], macros[0])
        self.assertEqual(bytes(KeyBinding.macro(0)), b"\x60\x00\x01\x00")

    def test_transport_queues_light_event(self):
        client, device = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        client.setblocking(False)
        received = queue.Queue()
        reply = bytes.fromhex(
            "aa 05 0e 00 00 01 00 a1 06 64 00 00 01 32 00 00 00 02 00"
        ).ljust(64, b"\0")
        event = b"\xaa\xfa".ljust(64, b"\0")

        def emulate():
            received.put(device.recv(65))
            device.send(event)
            device.send(reply)

        worker = threading.Thread(target=emulate)
        keyboard = object.__new__(KeyboardHID)
        keyboard.path = "test-socket"
        keyboard._auto_path = False
        keyboard.timeout = 0.5
        keyboard._fd = client.detach()
        keyboard._lock = threading.RLock()
        keyboard._events = deque()
        worker.start()
        try:
            config = keyboard.get_config()
            self.assertEqual((config.pid, config.firmware, config.battery), (0x06A1, 100, 50))
            self.assertEqual(received.get(timeout=1), _make_frame(0x06, [0x05]))
            self.assertEqual(keyboard.pop_event(), event)
            device.send(event)
            self.assertEqual(keyboard.pop_event(), event)
        finally:
            keyboard.close()
            device.close()
            worker.join(timeout=1)

    def test_timeout_closes_desynchronized_transport(self):
        client, device = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        client.setblocking(False)
        keyboard = object.__new__(KeyboardHID)
        keyboard.path = "test-socket"
        keyboard._auto_path = False
        keyboard.timeout = 0.01
        keyboard._fd = client.detach()
        keyboard._lock = threading.RLock()
        keyboard._events = deque()
        try:
            with self.assertRaises(TimeoutError):
                keyboard.exchange(0x06, [0x05])
            self.assertIsNone(keyboard._fd)
        finally:
            keyboard.close()
            device.close()

    def test_mpris_cover_color_and_pause_mode(self):
        image = Image.new("RGB", (32, 32), "#1464DC")
        encoded = BytesIO()
        image.save(encoded, "PNG")
        color = dominant_cover_color(encoded.getvalue())
        self.assertEqual(color.rgb, (20, 100, 220))
        self.assertEqual((color.hue, color.saturation, color.value), (216, 91, 86))
        self.assertEqual(desired_mode("Playing"), "breathing")
        self.assertEqual(desired_mode("Paused"), "static")
        config = LightConfig(1, 2, 3, 1, 0, True, 255, 216, 90, 85)
        self.assertTrue(light_matches(config, ("breathing", 3, 1, 216, 91, 86)))

    def test_cover_palette_filters_dark_shadow_noise(self):
        image = Image.new("RGB", (100, 100), (220, 15, 50))
        for y in range(55, 95):
            for x in range(100):
                image.putpixel((x, y), (0, 23, 15))
        for y in range(95, 100):
            for x in range(100):
                image.putpixel((x, y), (230, 140, 155))
        encoded = BytesIO()
        image.save(encoded, "PNG")
        palette = cover_palette(encoded.getvalue())
        self.assertEqual(len(palette), 3)
        # Near-black tinted green shadows (#00170F) must not become a bright green LED swatch.
        for color in palette:
            self.assertFalse(90 <= color.hue <= 210, f"unexpected green/cyan tint: {color}")

    def test_cover_palette_keeps_grayscale_neutral(self):
        image = Image.new("RGB", (60, 60), (128, 128, 128))
        for y in range(20):
            for x in range(60):
                image.putpixel((x, y), (20, 20, 20))
        for y in range(40, 60):
            for x in range(60):
                image.putpixel((x, y), (235, 235, 235))
        encoded = BytesIO()
        image.save(encoded, "PNG")
        palette = cover_palette(encoded.getvalue())
        for color in palette:
            self.assertLessEqual(color.saturation, 12)
            r, g, b = led_swatch(color)
            self.assertAlmostEqual(r, g, places=2)
            self.assertAlmostEqual(g, b, places=2)


if __name__ == "__main__":
    unittest.main()
