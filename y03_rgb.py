#!/usr/bin/env python3
"""Y03 RGB v1. Python callers can use with Y03() as pad: pad.set_rgb((255,0,0))."""
import argparse
import fcntl
import os
from pathlib import Path
import re
import select
import sys
import time


from keyboardhid import find_device


class Y03:
    """Only the extension's fixed-size RAM frame is sent for each color change."""

    def __enter__(self):
        node = Path(find_device()).resolve(strict=True)
        self.fd = os.open(node, os.O_RDWR | os.O_NONBLOCK)
        return self

    def __exit__(self, *args):
        os.close(self.fd)

    def set_rgb(self, *colors):
        """One RGB tuple for all keys or three tuples from left to right."""
        if len(colors) == 1:
            colors = colors * 3
        if len(colors) != 3:
            raise ValueError("需要一个颜色，或从左到右三个颜色")
        # The LED shift register consumes the rightmost key first, in BRG order.
        pixels = bytes(channel for r, g, b in reversed(colors) for channel in (b, r, g))
        payload = b"\x06\x20\x09\x59" + pixels
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        try:
            if os.write(self.fd, (b"\0" + payload).ljust(65, b"\0")) != 65:
                raise OSError("USB 报告未完整发出")
            deadline = time.monotonic() + 0.5
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                    raise TimeoutError("没有收到 Y03 RGB 扩展应答，请确认固件版本")
                reply = os.read(self.fd, 64)
                if not reply:
                    raise OSError("设备已断开")
                if reply.startswith(b"\xaa" + payload[1:]):
                    return
        finally:
            fcntl.flock(self.fd, fcntl.LOCK_UN)


def parse_color(value):
    if value.lower() == "off":
        return (0, 0, 0)
    if not re.fullmatch(r"#?[0-9a-fA-F]{6}", value):
        raise ValueError(f"无效的颜色 {value}，请使用 RRGGBB 或 off")
    return tuple(bytes.fromhex(value.lstrip("#")))


def main():
    parser = argparse.ArgumentParser(
        description="控制 Y03 三颗灯的临时颜色。原厂灯效请保持关闭。",
        epilog="示例  y03_rgb.py ff0000 00ff00 0000ff  或  y03_rgb.py off",
    )
    parser.add_argument("colors", metavar="RRGGBB", nargs="*", help="一个颜色或左、中、右三个颜色")
    parser.add_argument("--stream", action="store_true", help="从标准输入逐行读取颜色，每行一帧")
    opt = parser.parse_args()
    if opt.stream and opt.colors or not opt.stream and len(opt.colors) not in (1, 3):
        parser.error("请给出一个或三个颜色，或单独使用 --stream")
    try:
        with Y03() as pad:
            if opt.stream:
                for line in sys.stdin:
                    if line.strip():
                        pad.set_rgb(*map(parse_color, line.split()))
            else:
                pad.set_rgb(*map(parse_color, opt.colors))
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Y03 控制失败，{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
