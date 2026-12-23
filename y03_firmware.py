#!/usr/bin/env python3
"""Linux Y03 v100 backup, offline verification and two-page RGB v1 update."""

import argparse
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import select
import struct
import sys
import time

from firmware.build_rgb import (
    APP_END, FLASH_SIZE, HANDLER, PAGES, PAGE_SIZE,
    RGB_SHA, STOCK_SHA, build_rgb, check_layout, save_new, sha,
)
from keyboardhid import KeyboardHID, _is_y03

HID = Path("/sys/class/hidraw")
BOOT_DESCRIPTOR = bytes.fromhex("0600ff0901a10119002aff00150026ff0075089540810019002aff009100c0")
BOOT_RULE = "71-y03-boot-temporary.rules"


def interfaces(boot, port=None):
    """Match on USB identity, interface, report descriptor and physical port."""
    for node in HID.glob("hidraw*"):
        try:
            hid = (node / "device").resolve(strict=True)
            usb = hid.parent.parent
            if port is not None and usb != port:
                continue
            if boot:
                if (hid / "report_descriptor").read_bytes() != BOOT_DESCRIPTOR:
                    continue
                expected = ("5566", "0009", "ZXW", "Boot")
            else:
                if not _is_y03(node):
                    continue
                expected = ("0816", "06a1", "SDCINNOVATION", "Y03")
            keys = ("idVendor", "idProduct", "manufacturer", "product")
            if tuple((usb / k).read_text().strip() for k in keys) == expected:
                yield usb, Path("/dev") / node.name
        except (FileNotFoundError, PermissionError):
            continue


def locate(boot, port=None):
    deadline = time.monotonic() + (10 if port else 0)
    while True:
        matches = list(interfaces(boot, port))
        if len(matches) > 1:
            raise RuntimeError("请只连接一台目标键盘")
        if matches and os.access(matches[0][1], os.R_OK | os.W_OK):
            return matches[0]
        if time.monotonic() >= deadline:
            if matches:
                raise PermissionError(f"无读写权限 {matches[0][1]}，请检查 udev 规则")
            raise RuntimeError("未找到匹配的 " + ("ZXW Boot" if boot else "Y03"))
        time.sleep(0.1)


def check_normal(node):
    with KeyboardHID(node) as keyboard:
        info = keyboard.get_config()
    print(f"{node}  Y03  PID {info.pid:04x}  firmware {info.firmware}")
    if (info.version, info.pid, info.firmware) != (1, 0x06A1, 100):
        raise ValueError("不支持此设备或版本，未进入升级模式")


def send(fd, payload):
    report = (b"\0" + payload).ljust(65, b"\0")
    if len(report) != 65 or os.write(fd, report) != 65:
        raise OSError("USB 写入不完整")


def receive(fd):
    if not select.select([fd], [], [], 2)[0]:
        raise TimeoutError("等待 USB 响应超时")
    data = os.read(fd, 64)
    if len(data) != 64:
        raise OSError("USB 设备断开或返回不完整")
    return data


def command(fd, request, expected):
    send(fd, b"\x55\xff" + request)
    reply = receive(fd)
    if not reply.startswith(b"\xaa\xff" + expected):
        raise OSError(f"未收到预期应答，响应头 {reply[:8].hex(' ')}")


def read_image(fd):
    fields = b"\x03\x04" + struct.pack(">HH", 0, FLASH_SIZE)
    command(fd, fields, fields)
    return b"".join(receive(fd) for _ in range(FLASH_SIZE // 64))


def read_twice(fd):
    image = read_image(fd)
    if read_image(fd) != image:
        raise OSError("两次读取不一致，已停止")
    print("两次读取一致，SHA-256", sha(image))
    return image


def page(image, addr):
    return image[addr:addr + PAGE_SIZE]


def plan(current, stock, rgb, restore):
    """Allow stock, v1 or the known intermediate state, preserving current settings."""
    check_layout(current)
    staged = stock[:HANDLER] + page(rgb, HANDLER) + stock[HANDLER + PAGE_SIZE:]
    if current[:APP_END] not in (stock[:APP_END], staged[:APP_END], rgb[:APP_END]):
        raise ValueError("设备程序与备份不匹配，拒绝写入")
    target = stock if restore else rgb
    order = reversed(PAGES) if restore else PAGES
    return [(addr, page(target, addr)) for addr in order if page(current, addr) != page(target, addr)]


def write_page(fd, image, addr, data):
    if addr not in PAGES or len(data) != PAGE_SIZE:
        raise ValueError("仅允许写入扩展的两个固定页")
    command(fd, b"\x02\x04" + struct.pack(">HH", addr, PAGE_SIZE), b"\x02\x01\x01")
    for start in (0, 64):
        send(fd, data[start:start + 64])
        time.sleep(0.035)
    time.sleep(0.05)
    command(fd, b"\x04\x00", b"\x04\x02" + struct.pack(">H", sum(data) & 0xffff))
    expected = image[:addr] + data + image[addr + PAGE_SIZE:]
    if read_image(fd) != expected:
        raise OSError(f"0x{addr:04X} 页更新后整片比对失败，未继续写入")
    print(f"0x{addr:04X} 校验和及整片读回通过")
    return expected


@contextmanager
def exclusive_access():
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    with (runtime / "keyboardhid-mpris-light.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("请先停止 MPRIS 灯光程序或其他固件任务") from None
        yield


def connect(already_boot):
    if already_boot:
        return locate(True)
    if list(interfaces(True)):
        raise RuntimeError("已检测到升级设备，请先核对连接状态")
    port, node = locate(False)
    check_normal(node)
    rules = (Path("/run/udev/rules.d"), Path("/etc/udev/rules.d"))
    if os.geteuid() and not any((root / BOOT_RULE).is_file() for root in rules):
        raise PermissionError(f"缺少临时规则 {BOOT_RULE}，未切换设备")
    print(f"USB {port.name} 进入升级模式，请勿拔线", flush=True)
    with node.open("r+b", buffering=0) as device:
        send(device.fileno(), b"\x55\xff\x00\x00")
    boot = locate(True, port)
    time.sleep(0.5)
    return boot


def leave_boot(fd, port):
    command(fd, b"\x05\x01\x01", b"\x05\x01\x01")
    _, normal = locate(False, port)
    check_normal(normal)
    print("已返回正常模式")


def run_device(args, stock, rgb):
    port, node = connect(args.bootloader)
    with node.open("r+b", buffering=0) as device:
        fd = device.fileno()
        command(fd, b"\x01\x00", b"\x01\x02\x00\x00")
        current = read_twice(fd)
        check_layout(current)
        # The app was running before we switched. If a local backup or a
        # compatibility check fails, leave it running unless a write has begun.
        safe_to_exit = not args.bootloader
        try:
            if args.action == "backup":
                save_new(args.output, current)
            if args.action in ("flash", "restore"):
                updates = plan(current, stock, rgb, args.action == "restore")
                for address, data in updates:
                    safe_to_exit = False
                    current = write_page(fd, current, address, data)
                if not updates:
                    print("已经是目标版本，无需更新程序页")
            digest = sha(current[:APP_END])
            if digest not in (STOCK_SHA, RGB_SHA):
                raise ValueError("程序版本未识别，请勿继续刷写")
            safe_to_exit = True
            print("程序版本", "RGB v1" if digest == RGB_SHA else "原厂 v100")
        finally:
            if safe_to_exit:
                leave_boot(fd, port)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("info", help="检查正常模式和固件版本，不切换设备")
    verify = actions.add_parser("verify", help="离线检查备份和补丁")
    backup = actions.add_parser("backup", help="备份当前设备，禁止覆盖文件")
    backup.add_argument("output", type=Path)
    flash = actions.add_parser("flash", help="安装已验证的 RGB v1 补丁")
    restore = actions.add_parser("restore", help="从原厂备份恢复两个程序页")
    leave = actions.add_parser("exit", help="检查已在升级模式的设备并退出")
    leave.set_defaults(bootloader=True)
    for sub in (verify, flash, restore):
        sub.add_argument("stock", type=Path, help="原厂读回备份")
    for sub in (verify, flash):
        sub.add_argument("patched", type=Path, help="由对应备份生成的 RGB v1 镜像")
    for sub in (backup, flash, restore):
        sub.add_argument("--bootloader", action="store_true", help="设备已在 ZXW Boot 模式")
    for sub in (backup, flash, restore, leave):
        sub.add_argument("--confirm", required=True, action="store_true", help="确认设备会重启并更新启动标记")

    args = parser.parse_args()
    try:
        if args.action == "info":
            check_normal(locate(False)[1])
            return
        stock = rgb = None
        if args.action == "backup":
            if os.path.lexists(args.output) or not os.access(args.output.parent, os.W_OK):
                parser.error("备份文件已存在或目录不可写，请指定新文件")
        if args.action in ("verify", "flash", "restore"):
            stock = args.stock.read_bytes()
            rgb = build_rgb(stock)
            if args.action != "restore" and args.patched.read_bytes() != rgb:
                parser.error("补丁与备份重新生成的结果不一致")
            print("原厂备份和 RGB v1 校验通过，补丁 SHA-256", sha(rgb))
            if args.action == "verify":
                for addr, _ in plan(stock, stock, rgb, False):
                    print(f"待更新页 0x{addr:04X}")
                return
        with exclusive_access():
            run_device(args, stock, rgb)
    except (OSError, ValueError, RuntimeError, KeyboardInterrupt) as error:
        message = f"操作中止，{error or '用户中断'}。"
        if args.action not in ("info", "verify"):
            message += "请检查 USB 状态，若停留在 Boot 请参阅 README。"
        parser.exit(1, message + "\n")


if __name__ == "__main__":
    main()
