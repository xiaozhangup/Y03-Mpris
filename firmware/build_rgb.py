"""Build the RGB v1 extension offline for the supported Y03 v100 layout.

Both 32 KiB images include device-specific settings and the active boot marker.
Only pages 0x0C80 and 0x3200 differ. Do not flash an entire readback image.
Wire payload: 06 20 09 59 + three BRG triplets (right, center, left) + padding.
The ID-zero hidraw prefix is separate. Firmware replies AA 20 09 59 + payload.
"""
import argparse
import hashlib
from pathlib import Path
import struct

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('stock', type=Path, help='Private, unmodified 32 KiB Y03 readback')
parser.add_argument('output', type=Path, help='New file for the patched readback')
args = parser.parse_args()
raw = args.stock.read_bytes()
if len(raw) != 32768 or raw[0x77ff] != 1:
    parser.error('Expected a 32 KiB boot-mode readback')
# Bind the patch to the exact code and USB descriptors, excluding user settings.
if hashlib.sha256(raw[:0x6200]).hexdigest() != '163f1162d70f003b334b3428b52a9a5b95966455648755e4ace64ac0538ba0dd':
    parser.error('Unsupported Y03 application image')
rom = bytearray(raw)

def words(address, values):
    struct.pack_into('<' + 'H' * len(values), rom, 2 * address, *values)

# Address units in the CPU dispatch table are 16-bit words.
assert struct.unpack_from('<6H', raw, 2*0x650) == (0x0136, 0x74d8, 0x0022, 0x01da, 0xd0a1, 0x0101)
assert raw[0x3200:0x3280] == bytes([255])*128
words(0x651, [0xdf00, 0xf019])  # tail jump after XOR against command 0x20
handler = [
    0xd002, 0xdf53, 0xf006,          # original dispatch resumes at 0653 if different
    0x0d09, 0x2968, 0xd001, 0x0022, # nine color bytes
    0x0d59, 0x2969, 0xd001, 0x0022, # Y03 extension tag
]
# Fixed source and destination in RAM. No caller-specified addresses.
for offset in range(9):
    handler += [0x386a+offset, 0xf1bf+offset]
handler += [0xdfcb, 0xf018]          # existing endpoint reply routine
assert len(handler) <= 64
words(0x1900, handler)
if {i // 128 * 128 for i, (a, b) in enumerate(zip(rom, raw)) if a != b} != {0xc80, 0x3200}:
    raise RuntimeError('Unexpected changed pages')
with args.output.open('xb') as output:
    output.write(rom)
print('Image with boot marker', hashlib.sha256(rom).hexdigest())
