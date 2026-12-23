#!/usr/bin/env python3
"""Stream a left-to-right Y03 light wave using the active MPRIS cover color."""

from __future__ import annotations

import argparse
import colorsys
import fcntl
import math
import os
import sys
import time
import warnings
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen

import dbus
from PIL import Image

from keyboardhid import LIGHT_EFFECTS, KeyboardHID, LightConfig


MPRIS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_PATH = "/org/mpris/MediaPlayer2"
PLAYER_INTERFACE = "org.mpris.MediaPlayer2.Player"
PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
MAX_COVER_BYTES = 12 * 1024 * 1024
FRAME_INTERVAL = 1 / 30
COVER_FADE_SECONDS = 1.2
PLAYBACK_FADE_SECONDS = 0.8
MIN_LEVEL = 0.35
MAX_LEVEL = 0.90
RGB = tuple[int, int, int]
Palette = tuple[tuple[float, float, float], ...]
Image.MAX_IMAGE_PIXELS = 16_000_000
LightTarget = tuple[str, int, int, int, int, int]


@dataclass(frozen=True, slots=True)
class CoverColor:
    hue: int
    saturation: int
    value: int
    rgb: tuple[int, int, int]

    @property
    def hex(self) -> str:
        return "#" + "".join(f"{channel:02X}" for channel in self.rgb)


@dataclass(frozen=True, slots=True)
class Playback:
    service: str
    status: str
    art_url: str
    title: str
    artists: tuple[str, ...]


def cover_palette(data: bytes) -> tuple[CoverColor, ...]:
    """Keep a representative color and two contrasting colors from the cover."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(BytesIO(data)) as source:
            image = source.convert("RGB")
            image.thumbnail((96, 96), Image.Resampling.LANCZOS)
            quantized = image.quantize(
                colors=24,
                method=Image.Quantize.MEDIANCUT,
                dither=Image.Dither.NONE,
            )
            palette = quantized.getpalette()
            entries = quantized.getcolors()
    if not palette or not entries:
        raise ValueError("封面没有可用颜色")

    candidates = {}
    for count, index in entries:
        rgb = tuple(palette[index * 3 : index * 3 + 3])
        hue, saturation, value = colorsys.rgb_to_hsv(*(channel / 255 for channel in rgb))
        # Boost muted hues for the diffusers, but keep actual grays neutral.
        color = CoverColor(
            hue=round(hue * 360) % 360,
            saturation=0 if saturation < 0.08 else max(65, round(saturation * 100)),
            value=max(60, round(value * 100)),
            rgb=rgb,
        )
        candidates[color] = count * (0.15 + saturation) * (0.25 + value)

    selected = [max(candidates, key=candidates.get)]
    # Compare hue and saturation at equal intensity so shadows don't dominate.
    swatches = {
        c: colorsys.hsv_to_rgb(c.hue / 360, c.saturation / 100, 1.0) for c in candidates
    }
    def score(c: CoverColor) -> float:
        distance = min(math.dist(swatches[c], swatches[other]) for other in selected)
        return math.sqrt(candidates[c]) * distance * (0.5 if not c.saturation else 1.0)

    while len(selected) < 3:
        selected.append(max(candidates, key=score))
    return tuple(selected)


def dominant_cover_color(data: bytes) -> CoverColor:
    return cover_palette(data)[0]


def read_cover(url: str) -> bytes:
    parsed = urlparse(url)
    if parsed.scheme in ("http", "https"):
        request = Request(url, headers={"User-Agent": "KeyboardHID-MPRIS/1"})
        with urlopen(request, timeout=8) as response:
            data = response.read(MAX_COVER_BYTES + 1)
    elif parsed.scheme == "file":
        if parsed.netloc not in ("", "localhost"):
            raise ValueError("不支持远程 file URI")
        with Path(unquote(parsed.path)).open("rb") as cover:
            data = cover.read(MAX_COVER_BYTES + 1)
    else:
        raise ValueError(f"不支持的封面 URI：{parsed.scheme or '空'}")
    if len(data) > MAX_COVER_BYTES:
        raise ValueError("封面超过 12 MiB")
    return data


def load_cover_palette(url: str) -> tuple[CoverColor, ...]:
    return cover_palette(read_cover(url))


def active_playback(
    bus: dbus.SessionBus,
    player: str | None = None,
    preferred_service: str | None = None,
) -> Playback | None:
    snapshots: list[Playback] = []
    for service in sorted(str(name) for name in bus.list_names() if str(name).startswith(MPRIS_PREFIX)):
        short_name = service.removeprefix(MPRIS_PREFIX)
        if player and not (
            player == service or short_name == player or short_name.startswith(f"{player}.")
        ):
            continue
        try:
            obj = bus.get_object(service, MPRIS_PATH)
            properties = dbus.Interface(obj, PROPERTIES_INTERFACE).GetAll(PLAYER_INTERFACE, timeout=1.0)
        except dbus.DBusException:
            continue
        metadata = properties.get("Metadata", {})
        artists = tuple(str(artist) for artist in metadata.get("xesam:artist", ()))
        snapshots.append(
            Playback(
                service=service,
                status=str(properties.get("PlaybackStatus", "Stopped")),
                art_url=str(metadata.get("mpris:artUrl", "")),
                title=str(metadata.get("xesam:title", short_name)),
                artists=artists,
            )
        )
    if not snapshots:
        return None
    if preferred_service:
        preferred = next(
            (snapshot for snapshot in snapshots if snapshot.service == preferred_service),
            None,
        )
        if preferred:
            return preferred
    rank = {"Playing": 0, "Paused": 1, "Stopped": 2}
    return min(snapshots, key=lambda snapshot: rank.get(snapshot.status, 3))


def desired_mode(status: str) -> str:
    return "breathing" if status == "Playing" else "static"


def fade_palette(start: Palette, end: Palette, progress: float) -> Palette:
    if not start or progress >= 1:
        return end
    mix = 0.5 - 0.5 * math.cos(math.pi * progress)
    return tuple(
        tuple(x + (y - x) * mix for x, y in zip(a, b))
        for a, b in zip(start, end)
    )


@dataclass(slots=True)
class Flow:
    period: float
    phase: float = 0.0
    progress: float = 0.0

    @property
    def motion(self) -> float:
        return 0.5 - 0.5 * math.cos(math.pi * self.progress)

    def advance(self, elapsed: float, playing: bool) -> None:
        # Keep the phase and reverse the ramp in place on rapid pause/resume.
        previous = self.motion
        delta = elapsed / PLAYBACK_FADE_SECONDS
        self.progress = min(1.0, self.progress + delta) if playing else max(0.0, self.progress - delta)
        self.phase = (self.phase + elapsed * (previous + self.motion) / (2 * self.period)) % 1.0


def flow_frame(swatches: Palette, brightness: int, flow: Flow) -> tuple[RGB, ...]:
    peak = round(255 * brightness / 4)
    frame = []
    for key in range(3):
        position = key - 3 * flow.phase
        step = math.floor(position)
        index = step % 3
        mix = 0.5 - 0.5 * math.cos(math.pi * (position - step))
        a, b = swatches[index], swatches[(index + 1) % 3]
        rgb = tuple(x + (y - x) * mix for x, y in zip(a, b))
        wave = 0.5 + 0.5 * math.cos(math.tau * position / 3)
        level = MAX_LEVEL - (MAX_LEVEL - MIN_LEVEL) * (1 - wave) * flow.motion
        # Keep the peak channel above the floor even between complementary colors.
        scale = peak * level / max(rgb)
        frame.append(tuple(round(channel * scale) for channel in rgb))
    return tuple(frame)


def light_matches(config: LightConfig, target: LightTarget) -> bool:
    mode, brightness, speed, hue, saturation, value = target
    expected_hue = 360 * (hue * 255 // 360) // 255
    expected_saturation = 100 * (saturation * 255 // 100) // 255
    expected_value = 100 * (value * 255 // 100) // 255
    return (
        config.light_type == 1
        and config.mode == LIGHT_EFFECTS[mode]
        and config.brightness == brightness
        and config.speed == speed
        and config.direction == 0
        and config.custom_color
        and config.hue == expected_hue
        and config.saturation == expected_saturation
        and config.value == expected_value
    )


def acquire_lock() -> object:
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    lock = (runtime / "keyboardhid-mpris-light.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        lock.close()
        raise RuntimeError("MPRIS 灯光程序已经在运行") from error
    return lock


def run(*, player: str | None, device: str | None, interval: float, brightness: int, speed: int) -> None:
    bus = dbus.SessionBus()
    keyboard = KeyboardHID(device)
    current: Palette = ()
    fade_from: Palette = ()
    target: Palette = ()
    fade_start = 0.0
    art_url = ""
    failed_art_url = ""
    last_frame: tuple[RGB, ...] | None = None
    last_mode = None
    flow = Flow(period=(2.4, 1.8, 1.2, 0.8)[speed - 1])
    last_tick = time.monotonic()
    retry_at = 0.0
    selected_service: str | None = None
    cover_job: Future[tuple[CoverColor, ...]] | None = None
    cover_job_url = ""
    covers = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cover-color")

    try:
        while True:
            playback = active_playback(bus, player, selected_service)
            if playback:
                selected_service = playback.service
            current_art_url = playback.art_url if playback else ""
            if cover_job and cover_job.done():
                try:
                    new_palette = cover_job.result()
                except Exception as error:
                    if cover_job_url == current_art_url:
                        failed_art_url = cover_job_url
                        print(f"读取封面失败：{error}", file=sys.stderr)
                else:
                    if cover_job_url == current_art_url:
                        # On another track change, continue from the last rendered mix.
                        fade_from = current
                        target = tuple(
                            colorsys.hsv_to_rgb(c.hue / 360, c.saturation / 100, 1.0)
                            for c in new_palette
                        )
                        fade_start = time.monotonic()
                        art_url = cover_job_url
                        failed_art_url = ""
                        artists = "、".join(playback.artists)
                        track = f"{playback.title} — {artists}" if artists else playback.title
                        print(f"{track}，封面取色 {' '.join(c.hex for c in new_palette)}")
                cover_job = None

            if (
                current_art_url
                and current_art_url != art_url
                and current_art_url != failed_art_url
                and cover_job is None
            ):
                cover_job_url = current_art_url
                cover_job = covers.submit(load_cover_palette, current_art_url)

            status = playback.status if playback else "Stopped"
            mode = desired_mode(status)
            now = time.monotonic()
            next_poll = now + interval
            if mode != last_mode or last_frame is None:
                last_tick = now
            # Animate locally between MPRIS polls. Never fall back to saved lighting.
            while target and now < next_poll and now >= retry_at:
                # Blend before applying the moving wave and its brightness floor.
                progress = (now - fade_start) / COVER_FADE_SECONDS
                current = fade_palette(fade_from, target, progress)
                flow.advance(now - last_tick, playing=mode != "static")
                last_tick = now
                frame = flow_frame(current, brightness, flow)
                if frame != last_frame:
                    try:
                        keyboard.set_ram_rgb(*frame)
                    except OSError as error:
                        print(f"RAM 灯光同步失败，5 秒后重试：{error}", file=sys.stderr)
                        keyboard.close()
                        last_frame = None
                        retry_at = time.monotonic() + 5
                        break
                    last_frame = frame
                if last_mode != mode:
                    print("RAM 灯光：封面配色常亮" if mode == "static" else "RAM 灯光：封面配色从左向右流动")
                    last_mode = mode
                if mode == "static" and flow.progress == 0 and current == target:
                    keyboard.close()
                    break
                time.sleep(max(0, min(next_poll, now + FRAME_INTERVAL) - time.monotonic()))
                now = time.monotonic()
            time.sleep(max(0, next_poll - time.monotonic()))
    finally:
        keyboard.close()
        covers.shutdown(wait=True, cancel_futures=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="让 Y03 灯光跟随当前 MPRIS 封面")
    parser.add_argument("--player", help="MPRIS 播放器短名，例如 spotify；默认选正在播放的播放器")
    parser.add_argument("--device", help="hidraw 路径；默认自动识别 Y03")
    parser.add_argument("--interval", type=float, default=0.5, help="MPRIS 检查间隔，默认 0.5 秒")
    parser.add_argument("--brightness", type=int, choices=range(1, 5), default=3)
    parser.add_argument("--speed", type=int, choices=range(1, 5), default=1, help="流水速度，每轮 2.4、1.8、1.2 或 0.8 秒")
    arguments = parser.parse_args()
    if arguments.interval < 0.2:
        parser.error("--interval 不能小于 0.2 秒")

    try:
        lock = acquire_lock()
        run(
            player=arguments.player,
            device=arguments.device,
            interval=arguments.interval,
            brightness=arguments.brightness,
            speed=arguments.speed,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as error:
        parser.exit(1, f"错误：{error}\n")
    except KeyboardInterrupt:
        pass
    finally:
        if "lock" in locals():
            lock.close()


if __name__ == "__main__":
    main()
