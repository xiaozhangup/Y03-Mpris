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


@dataclass(slots=True)
class _ColorCluster:
    share: float
    r: float
    g: float
    b: float
    lab: tuple[float, float, float]
    chroma: float
    hsv: tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class Playback:
    service: str
    status: str
    art_url: str
    title: str
    artists: tuple[str, ...]


def _srgb_to_linear(channel: float) -> float:
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def _rgb_to_oklab(rgb: tuple[float, float, float]) -> tuple[float, float, float]:
    r, g, b = (_srgb_to_linear(max(0.0, min(1.0, channel / 255.0))) for channel in rgb)
    l_cone = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m_cone = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s_cone = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b
    l_ = math.cbrt(max(0.0, l_cone))
    m_ = math.cbrt(max(0.0, m_cone))
    s_ = math.cbrt(max(0.0, s_cone))
    return (
        0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
        1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
        0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_,
    )


def _cover_color_from_rgb(rgb: RGB) -> CoverColor:
    hue, saturation, value = colorsys.rgb_to_hsv(*(channel / 255.0 for channel in rgb))
    return CoverColor(
        hue=round(hue * 360) % 360,
        saturation=round(saturation * 100),
        value=round(value * 100),
        rgb=rgb,
    )


def _cover_color_from_hsv(hue: float, saturation: float, value: float) -> CoverColor:
    r, g, b = colorsys.hsv_to_rgb(hue % 1.0, max(0.0, min(1.0, saturation)), max(0.0, min(1.0, value)))
    rgb = (round(r * 255), round(g * 255), round(b * 255))
    return _cover_color_from_rgb(rgb)


def _hue_distance_deg(hue_a: float, hue_b: float) -> float:
    diff = abs((hue_a - hue_b) * 360.0) % 360.0
    return min(diff, 360.0 - diff)


def _make_cluster(share: float, r: float, g: float, b: float) -> _ColorCluster:
    lab = _rgb_to_oklab((r, g, b))
    hsv = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
    return _ColorCluster(
        share=share,
        r=r,
        g=g,
        b=b,
        lab=lab,
        chroma=math.hypot(lab[1], lab[2]),
        hsv=hsv,
    )


def _merge_clusters(samples: list[_ColorCluster], threshold: float) -> list[_ColorCluster]:
    clusters: list[_ColorCluster] = []
    for sample in sorted(samples, key=lambda item: item.share, reverse=True):
        nearest: _ColorCluster | None = None
        nearest_dist = threshold
        for cluster in clusters:
            dist = math.dist(sample.lab, cluster.lab)
            if dist < nearest_dist:
                nearest = cluster
                nearest_dist = dist
        if nearest is None:
            clusters.append(sample)
        else:
            total = nearest.share + sample.share
            r = (nearest.r * nearest.share + sample.r * sample.share) / total
            g = (nearest.g * nearest.share + sample.g * sample.share) / total
            b = (nearest.b * nearest.share + sample.b * sample.share) / total
            updated = _make_cluster(total, r, g, b)
            nearest.share = updated.share
            nearest.r = updated.r
            nearest.g = updated.g
            nearest.b = updated.b
            nearest.lab = updated.lab
            nearest.chroma = updated.chroma
            nearest.hsv = updated.hsv
    return clusters


def _derive_companion(primary: _ColorCluster, existing: list[_ColorCluster], *, chromatic: bool) -> CoverColor:
    h, s, v = primary.hsv
    if not chromatic:
        if len(existing) == 1:
            return _cover_color_from_hsv(h, min(0.12, s), min(0.95, max(0.70, v + 0.18)))
        return _cover_color_from_hsv(h, min(0.10, s * 0.7), max(0.45, min(0.85, v - 0.14)))

    if len(existing) == 1:
        # Analogous lighter companion for monochrome/single-hue covers.
        return _cover_color_from_hsv(h + 24 / 360.0, max(0.35, s * 0.85), min(0.96, max(0.75, v + 0.10)))

    second = existing[1]
    h2, s2, v2 = second.hsv
    hue_diff = _hue_distance_deg(h, h2)
    if hue_diff < 25.0:
        # Both selected colors share a hue family (e.g. crimson + soft pink);
        # add a warm/cool analogous accent rather than a jarring complement.
        return _cover_color_from_hsv(
            h - 22 / 360.0,
            max(0.45, min(0.95, (s + s2) * 0.55)),
            min(0.95, max(0.72, (v + v2) * 0.52)),
        )
    # Two distinct hues exist: place a harmonious bridge slightly offset from primary.
    delta = ((h2 - h + 0.5) % 1.0) - 0.5
    bridge_h = (h + delta * 0.5) % 1.0
    return _cover_color_from_hsv(
        bridge_h,
        max(0.40, min(0.95, (s + s2) * 0.5)),
        min(0.95, max(0.72, (v + v2) * 0.5)),
    )


def led_swatch(color: CoverColor) -> tuple[float, float, float]:
    """Map a representative cover color to a smooth, diffuser-friendly LED swatch."""
    hue = color.hue / 360.0
    saturation = color.saturation / 100.0
    if saturation < 0.10:
        return colorsys.hsv_to_rgb(hue, saturation * 0.5, 1.0)
    # Gently lift muted chromatic colors so the diffuser doesn't wash them out,
    # without turning pastels into harsh neon.
    led_saturation = min(1.0, 0.25 + 0.75 * (saturation ** 0.75))
    return colorsys.hsv_to_rgb(hue, led_saturation, 1.0)


def _led_oklab(color: CoverColor) -> tuple[float, float, float]:
    r, g, b = led_swatch(color)
    return _rgb_to_oklab((r * 255.0, g * 255.0, b * 255.0))


def cover_palette(data: bytes) -> tuple[CoverColor, ...]:
    """Extract a representative primary color and two harmonious companions from the cover."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(BytesIO(data)) as source:
            image = source.convert("RGB")
            image.thumbnail((96, 96), Image.Resampling.LANCZOS)
            quantized = image.quantize(
                colors=32,
                method=Image.Quantize.MEDIANCUT,
                dither=Image.Dither.NONE,
            )
            palette = quantized.getpalette()
            entries = quantized.getcolors()
    if not palette or not entries:
        raise ValueError("封面没有可用颜色")

    total_pixels = sum(count for count, _ in entries)
    samples: list[_ColorCluster] = []
    for count, index in entries:
        r, g, b = palette[index * 3 : index * 3 + 3]
        samples.append(_make_cluster(count / total_pixels, float(r), float(g), float(b)))

    # Filter out near-black shadows (where HSV saturation is noisy) and washed-out grays.
    chromatic_samples = [
        sample for sample in samples if sample.lab[0] >= 0.26 and sample.chroma >= 0.048
    ]
    chromatic = sum(sample.share for sample in chromatic_samples) >= 0.025

    if chromatic:
        clusters = _merge_clusters(chromatic_samples, threshold=0.11)
        primary = max(
            clusters,
            key=lambda c: (c.share ** 0.85) * (0.25 + c.chroma ** 0.75) * (0.45 + 0.55 * min(1.0, c.lab[0] / 0.55)),
        )
    else:
        usable = [sample for sample in samples if sample.lab[0] >= 0.18] or samples
        clusters = _merge_clusters(usable, threshold=0.08)
        primary = max(clusters, key=lambda c: c.share * (0.5 + 0.5 * c.lab[0]))

    selected_clusters: list[_ColorCluster] = [primary]
    selected_led_labs: list[tuple[float, float, float]] = [
        _led_oklab(_cover_color_from_rgb((round(primary.r), round(primary.g), round(primary.b))))
    ]
    min_share = max(0.02, primary.share * 0.08)

    while len(selected_clusters) < 3:
        best_cluster: _ColorCluster | None = None
        best_led_lab: tuple[float, float, float] | None = None
        best_score = 0.0
        for candidate in clusters:
            if candidate in selected_clusters or candidate.share < min_share:
                continue
            min_dist = min(math.dist(candidate.lab, chosen.lab) for chosen in selected_clusters)
            if min_dist < 0.11:
                continue
            cand_color = _cover_color_from_rgb((round(candidate.r), round(candidate.g), round(candidate.b)))
            cand_led_lab = _led_oklab(cand_color)
            if chromatic:
                min_led_dist = min(math.dist(cand_led_lab, lab) for lab in selected_led_labs)
                if min_led_dist < 0.10:
                    continue
                effective_dist = min_led_dist
            else:
                effective_dist = min_dist
            # Cap distance reward once clearly distinct so tiny clashing accents don't win.
            dist_factor = min(1.0, effective_dist / 0.20)
            hue_diff = _hue_distance_deg(candidate.hsv[0], primary.hsv[0])
            harmony = 0.45 if (chromatic and hue_diff > 135.0 and candidate.share < 0.10) else 1.0
            chroma_factor = (0.30 + candidate.chroma ** 0.7) if chromatic else (0.5 + 0.5 * candidate.lab[0])
            score = (candidate.share ** 0.8) * chroma_factor * dist_factor * harmony
            if score > best_score:
                best_score = score
                best_cluster = candidate
                best_led_lab = cand_led_lab
        if best_cluster is None or best_led_lab is None:
            break
        selected_clusters.append(best_cluster)
        selected_led_labs.append(best_led_lab)

    colors: list[CoverColor] = [
        _cover_color_from_rgb((round(c.r), round(c.g), round(c.b))) for c in selected_clusters
    ]
    while len(colors) < 3:
        companion = _derive_companion(primary, selected_clusters, chromatic=chromatic)
        colors.append(companion)
        selected_clusters.append(
            _make_cluster(0.0, float(companion.rgb[0]), float(companion.rgb[1]), float(companion.rgb[2]))
        )
        selected_led_labs.append(_led_oklab(companion))

    # Keep primary at index 0; place the closer companion at index 1 for smoother flow.
    if math.dist(selected_led_labs[0], selected_led_labs[2]) < math.dist(
        selected_led_labs[0], selected_led_labs[1]
    ):
        colors[1], colors[2] = colors[2], colors[1]

    return tuple(colors)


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
                        target = tuple(led_swatch(c) for c in new_palette)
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
