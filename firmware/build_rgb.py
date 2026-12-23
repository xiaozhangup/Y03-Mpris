"""Build the Y03 RGB v1 patch offline. Never send a whole readback to the device."""
import argparse
import hashlib
import os
from pathlib import Path
import struct

FLASH_SIZE = 0x8000
BOOT_START = 0x7800
APP_END = 0x6200
PAGE_SIZE = 128
HANDLER = 0x3200
DISPATCH = 0x0C80
PAGES = (HANDLER, DISPATCH)
STOCK_SHA = "163f1162d70f003b334b3428b52a9a5b95966455648755e4ace64ac0538ba0dd"
RGB_SHA = "d0538dc38b6355b207c2b6bc88eb488d57df6a551e9f151cd82cf7cdf9a382f9"
BOOT_SHA = "cb16d1045cf6d438f22dd9dcf90c12a7ab68a2f24bc45f97e1cd8fa08acb3aa3"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_layout(raw: bytes) -> None:
    if len(raw) != FLASH_SIZE or raw[BOOT_START - 1] != 1:
        raise ValueError("需要在升级模式下读取的完整 32 KiB 备份")
    if sha(raw[BOOT_START:]) != BOOT_SHA:
        raise ValueError("Bootloader 与已验证的 Y03 不匹配")


def build_rgb(raw: bytes) -> bytes:
    check_layout(raw)
    if sha(raw[:APP_END]) != STOCK_SHA:
        raise ValueError("仅支持已验证的 Y03 v100 原厂程序，请勿使用其他版本或已打补丁的备份")
    rom = bytearray(raw)
    # CPU code addresses are words. Resume the original dispatch for other commands.
    struct.pack_into("<HH", rom, 2 * 0x651, 0xDF00, 0xF019)
    handler = [
        0xD002, 0xDF53, 0xF006,          # jump back to 0x0653 for other commands
        0x0D09, 0x2968, 0xD001, 0x0022,  # require nine color bytes
        0x0D59, 0x2969, 0xD001, 0x0022,  # require the extension tag
    ]
    # Copy the three BRG triplets into the display buffer in RAM, then acknowledge.
    for offset in range(9):
        handler += [0x386A + offset, 0xF1BF + offset]
    handler += [0xDFCB, 0xF018]
    struct.pack_into(f"<{len(handler)}H", rom, HANDLER, *handler)
    if sha(rom[:APP_END]) != RGB_SHA or rom[APP_END:] != raw[APP_END:]:
        raise RuntimeError("补丁生成结果与验证过的版本不一致")
    return bytes(rom)


def save_new(path: Path, data: bytes) -> None:
    # Readbacks can contain personal key assignments and macro data.
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    if path.read_bytes() != data:
        raise OSError(f"文件回读失败 {path}")
    print(f"{path}  SHA-256 {sha(data)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stock", type=Path, help="原厂完整备份")
    parser.add_argument("output", type=Path, help="生成的 RGB v1 镜像，必须是新文件")
    args = parser.parse_args()
    try:
        save_new(args.output, build_rgb(args.stock.read_bytes()))
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
