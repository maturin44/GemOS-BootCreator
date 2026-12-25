#!/usr/bin/env python3
"""
GemOS Boot Screen Creator (Visual Video/GIF/Image Editor & CLI)
===============================================================
Drop or open ANY video (.mp4, .avi, .mkv, .mov, .webm, etc.), animated GIF,
static PNG/JPG, or folder of PNG frames:
  - Visually crop & pan with a draggable, 3:2 aspect-locked crop rectangle
  - Trim on an interactive timeline (capped at 5.0 seconds max)
  - Preview EXACTLY how it will look (360x240 ARGB1555) and sound (PCM1) on
    Game Bub Rev 4 before exporting
  - Export directly to GEM OS's compressed .gbs (GBS1) format for
    /sdcard/bootscreens/

License: GNU General Public License v3.0 or later (GPL-3.0-or-later)
"""

from __future__ import annotations

import argparse
import array
import bisect
import ctypes
import io
import itertools
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

try:
    from PIL import Image, ImageEnhance
except ImportError:
    Image = None  # type: ignore
    ImageEnhance = None  # type: ignore

__version__ = "1.0.2"

# Game Bub Rev 4 / GEM OS hardware constants
SCREEN_W = 360
SCREEN_H = 240
SCREEN_ASPECT = SCREEN_W / float(SCREEN_H)  # 1.5 (3:2)
# Game Bub Rev 4 sustained zero-drop budget during boot (20 MHz QSPI overlay + SDMMC RLE16):
# 17.3ms wire + ~1.8ms SPI chunking + ~8-12ms SD read + ~1.5ms decode <= 33.3ms (30 FPS max).
MAX_HW_FPS = 30
MAX_HW_FRAMES = 1200
MAX_CLIP_SECONDS = 5.0
MIN_CLIP_SECONDS = 0.25
DEFAULT_STATIC_SECONDS = 2.4
VALID_AUDIO_RATES = (48000, 24000, 16000, 12000)
RATE_TO_CODE = {48000: 0, 24000: 1, 16000: 2, 12000: 3}
CODE_TO_RATE = {v: k for k, v in RATE_TO_CODE.items()}

VIDEO_EXTS = {
    ".mp4", ".avi", ".mkv", ".mov", ".webm", ".m4v",
    ".flv", ".wmv", ".mpg", ".mpeg", ".ts", ".ogv", ".3gp",
}
ANIM_IMAGE_EXTS = {".gif", ".webp"}
STATIC_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp"}
IMAGE_EXTS = ANIM_IMAGE_EXTS | STATIC_IMAGE_EXTS
AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac", ".opus", ".wma"}

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ============================================================================
# FFmpeg Discovery (supports bundled imageio-ffmpeg inside PyInstaller .exe!)
# ============================================================================
def find_ffmpeg() -> str | None:
    """Locate an ffmpeg executable: bundled imageio-ffmpeg first, then system PATH."""
    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe
    except Exception:
        pass

    env_ff = os.environ.get("FFMPEG_BINARY")
    if env_ff and Path(env_ff).is_file():
        return env_ff

    return shutil.which("ffmpeg")


def require_ffmpeg(reason: str = "video/audio processing") -> str:
    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError(
            f"ffmpeg is required for {reason}, but was not found.\n"
            "Install imageio-ffmpeg (`pip install imageio-ffmpeg`) or system ffmpeg:\n"
            "  Windows: winget install Gyan.FFmpeg\n"
            "  macOS:   brew install ffmpeg\n"
            "  Linux:   sudo apt install ffmpeg"
        )
    return ff


# ============================================================================
# Media Info & Export Configuration Models
# ============================================================================
@dataclass
class MediaInfo:
    path: Path
    kind: str  # "video", "gif", "image", "folder"
    width: int
    height: int
    duration_s: float
    fps: float
    frame_count: int
    has_audio: bool = False
    sar_num: int = 1
    sar_den: int = 1


@dataclass
class ExportSettings:
    start_s: float = 0.0
    end_s: float = MAX_CLIP_SECONDS
    fps: int = MAX_HW_FPS
    fit: str = "contain"  # "contain", "cover", "stretch" (applies to cropped region)
    # Normalized crop box in source image space [0..1]
    crop_x: float = 0.0
    crop_y: float = 0.0
    crop_w: float = 1.0
    crop_h: float = 1.0
    bg_hex: str = "000000"
    fade_in_s: float = 0.15
    fade_out_s: float = 0.25
    include_audio: bool = True
    audio_override: Path | None = None
    audio_rate: int = 24000
    stereo: bool = False
    audio_delay_ms: int = 0
    audio_fade_out: bool = True
    normalize_audio: bool = True
    title: str = ""
    max_clip_seconds: float = MAX_CLIP_SECONDS


@dataclass
class ExportResult:
    output_path: Path
    file_size: int
    frame_count: int
    duration_s: float
    fps: int
    audio_bytes: int
    audio_flags: int
    title: str


# ============================================================================
# Trim & Crop Geometry Helpers
# ============================================================================
def clamp_trim_window(
    start_s: float,
    end_s: float,
    total_dur_s: float,
    max_len_s: float = MAX_CLIP_SECONDS,
    min_len_s: float = MIN_CLIP_SECONDS,
    anchor: str = "start",
) -> tuple[float, float]:
    """Clamp [start_s, end_s] inside [0, total_dur_s] with duration <= max_len_s."""
    total = max(min_len_s, float(total_dur_s))
    eff_max = min(max_len_s, total)
    eff_min = min(min_len_s, total)

    if anchor == "window":
        span = max(eff_min, min(eff_max, float(end_s) - float(start_s)))
        s = max(0.0, min(float(start_s), total - span))
        e = s + span
        return round(s, 3), round(e, 3)

    s = max(0.0, min(float(start_s), total))
    e = max(0.0, min(float(end_s), total))

    if anchor == "start":
        if e - s > eff_max:
            e = min(total, s + eff_max)
        if e - s < eff_min:
            e = min(total, s + eff_min)
            if e - s < eff_min:
                s = max(0.0, e - eff_min)
    elif anchor == "end":
        if e - s > eff_max:
            s = max(0.0, e - eff_max)
        if e - s < eff_min:
            s = max(0.0, e - eff_min)
            if e - s < eff_min:
                e = min(total, s + eff_min)

    return round(s, 3), round(e, 3)


def compute_centered_3_2_crop(src_w: int, src_h: int) -> tuple[float, float, float, float]:
    """Return the largest centered 3:2 normalized crop rectangle inside (src_w, src_h)."""
    sw = max(1, int(src_w))
    sh = max(1, int(src_h))
    src_aspect = sw / float(sh)
    if src_aspect > SCREEN_ASPECT:
        # Wider than 3:2 (e.g. 16:9) -> crop left/right
        cw = (sh * SCREEN_ASPECT) / sw
        ch = 1.0
        cx = (1.0 - cw) / 2.0
        cy = 0.0
    else:
        # Taller than 3:2 (e.g. 4:3, 1:1, 9:16) -> crop top/bottom
        cw = 1.0
        ch = (sw / SCREEN_ASPECT) / sh
        cx = 0.0
        cy = (1.0 - ch) / 2.0
    return (round(cx, 5), round(cy, 5), round(cw, 5), round(ch, 5))


def clamp_crop_box(
    cx: float,
    cy: float,
    cw: float,
    ch: float,
    src_w: int,
    src_h: int,
    lock_3_2: bool = True,
    min_frac: float = 0.12,
) -> tuple[float, float, float, float]:
    """Clamp a normalized crop rectangle cleanly within [0, 1], optionally locking 3:2 aspect."""
    sw = max(1, int(src_w))
    sh = max(1, int(src_h))
    cw = max(min_frac, min(1.0, float(cw)))
    ch = max(min_frac, min(1.0, float(ch)))

    if lock_3_2:
        # Keep pixel aspect (cw * sw) / (ch * sh) == 1.5
        px_w = cw * sw
        px_h = px_w / SCREEN_ASPECT
        if px_h > sh:
            px_h = float(sh)
            px_w = px_h * SCREEN_ASPECT
        if px_w > sw:
            px_w = float(sw)
            px_h = px_w / SCREEN_ASPECT
        min_px_w = max(24.0, min_frac * min(sw, sh * SCREEN_ASPECT))
        if px_w < min_px_w:
            px_w = min_px_w
            px_h = px_w / SCREEN_ASPECT
        cw = min(1.0, px_w / sw)
        ch = min(1.0, px_h / sh)

    cx = max(0.0, min(1.0 - cw, float(cx)))
    cy = max(0.0, min(1.0 - ch, float(cy)))
    return (round(cx, 5), round(cy, 5), round(cw, 5), round(ch, 5))


def parse_bg_hex(bg_hex: str) -> tuple[int, int, int]:
    h = bg_hex.strip().lstrip("#")
    if len(h) != 6 or not all(c in "0123456789abcdefABCDEF" for c in h):
        return (0, 0, 0)
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def sanitize_title(raw: str, fallback: str = "Custom Boot") -> str:
    clean = "".join(ch for ch in raw if 32 <= ord(ch) < 127).strip()
    if not clean:
        clean = "".join(ch for ch in fallback if 32 <= ord(ch) < 127).strip() or "Custom Boot"
    return clean[:31]


def default_title_for_path(path: Path) -> str:
    stem = path.name if path.is_dir() else path.stem
    pretty = re.sub(r"[_\-]+", " ", stem).strip().title()
    return sanitize_title(pretty, "Custom Boot")


# ============================================================================
# ARGB1555 Pixel Packing & GBS1 RLE16 Codec
# ============================================================================
_R_ARGB1555_LUT = [0x8000 | ((i & 0xF8) << 7) for i in range(256)]
_G_ARGB1555_LUT = [(i & 0xF8) << 2 for i in range(256)]
_B_ARGB1555_LUT = [(i & 0xF8) >> 3 for i in range(256)]
_IS_BIG_ENDIAN = sys.byteorder == "big"


def rgb888_to_argb1555(r: int, g: int, b: int) -> int:
    return 0x8000 | ((r & 0xF8) << 7) | ((g & 0xF8) << 2) | ((b & 0xF8) >> 3)


def quantize_rgb_image_to_15bit(rgb: Image.Image) -> Image.Image:
    """Exact Game Bub Rev 4 ARGB1555 5-5-5 bit-depth preview."""
    lut = [(i & 0xF8) | ((i & 0xF8) >> 5) for i in range(256)]
    return rgb.convert("RGB").point(lut * 3)


def image_to_argb1555_pixels(rgb: Image.Image) -> list[int]:
    raw = rgb.convert("RGB").tobytes()
    rl, gl, bl = _R_ARGB1555_LUT, _G_ARGB1555_LUT, _B_ARGB1555_LUT
    return [rl[r] | gl[g] | bl[b] for r, g, b in zip(raw[0::3], raw[1::3], raw[2::3])]


def rle16_encode(pixels: list[int]) -> bytes:
    """Fast GBS1 RLE16 encoder using C-speed itertools.groupby + array('H') bulk packing."""
    out = bytearray()
    lit: list[int] = []

    def _flush_lit() -> None:
        nonlocal lit
        idx = 0
        ln = len(lit)
        while idx < ln:
            chunk = lit[idx : idx + 128]
            out.append(len(chunk) - 1)
            arr = array.array("H", chunk)
            if _IS_BIG_ENDIAN:
                arr.byteswap()
            out.extend(arr.tobytes())
            idx += 128
        lit = []

    for val, grp in itertools.groupby(pixels):
        cnt = sum(1 for _ in grp)
        if cnt >= 3:
            if lit:
                _flush_lit()
            lo = val & 0xFF
            hi = (val >> 8) & 0xFF
            while cnt > 0:
                run = 128 if cnt > 128 else cnt
                out.append(0x80 | (run - 1))
                out.append(lo)
                out.append(hi)
                cnt -= run
        else:
            if cnt == 1:
                lit.append(val)
            else:
                lit.append(val)
                lit.append(val)
            if len(lit) >= 128:
                _flush_lit()

    if lit:
        _flush_lit()
    return bytes(out)


def compute_frame_holds_ms(n_frames: int, target_ms: int) -> list[int]:
    """Distribute exact target_ms across n_frames so sum(holds) == target_ms with zero rounding drift."""
    n = max(1, int(n_frames))
    tot = max(16, int(target_ms))
    holds: list[int] = []
    prev = 0
    for i in range(1, n + 1):
        cur = int(round(i * tot / n))
        h = max(1, cur - prev)
        holds.append(h)
        prev += h
    diff = tot - prev
    if diff != 0 and holds[-1] + diff >= 1:
        holds[-1] += diff
    return holds


def choose_effective_fps(info: MediaInfo, target_fps: int) -> float:
    """Select the smoothest zero-drop extraction framerate up to min(target_fps, MAX_HW_FPS).

    For videos whose native framerate is lower than the cap (e.g. 24/25 fps under
    a 30 fps cap), match the native source rate to eliminate uneven frame judder
    and keep every single frame playing cleanly on Game Bub Rev 4 hardware.
    """
    cap = float(max(1, min(MAX_HW_FPS, int(target_fps))))
    if info.kind == "video" and 1.0 <= info.fps < cap - 0.25:
        return float(info.fps)
    return cap


def deduplicate_frames(frames: list[tuple[Image.Image, int]]) -> list[tuple[Image.Image, int]]:
    """Collapse consecutive bit-identical frames by merging their hold_ms (exact total duration preserved)."""
    if len(frames) <= 1:
        return frames
    out: list[tuple[Image.Image, int]] = []
    prev_im, prev_hold = frames[0]
    prev_bytes = prev_im.tobytes()
    for im, hold in frames[1:]:
        cur_bytes = im.tobytes()
        if cur_bytes == prev_bytes and (prev_hold + hold) <= 60000:
            prev_hold += hold
        else:
            out.append((prev_im, prev_hold))
            prev_im, prev_hold, prev_bytes = im, hold, cur_bytes
    out.append((prev_im, prev_hold))
    return out


def rle16_decode(blob: bytes, expected_pixels: int) -> list[int]:
    """Decode GBS1 RLE16 stream back to ARGB1555 pixel list (for tests & verification)."""
    out: list[int] = []
    i = 0
    n = len(blob)
    while i < n and len(out) < expected_pixels:
        ctrl = blob[i]
        i += 1
        count = (ctrl & 0x7F) + 1
        if ctrl & 0x80:
            if i + 2 > n:
                break
            (px,) = struct.unpack_from("<H", blob, i)
            i += 2
            out.extend([px] * min(count, expected_pixels - len(out)))
        else:
            take = min(count, expected_pixels - len(out))
            need = count * 2
            if i + need > n:
                break
            vals = struct.unpack_from(f"<{take}H", blob, i)
            out.extend(vals)
            i += need
    return out


# ============================================================================
# Unified Hardware-Accurate Crop & Frame Pipeline (Shared by Preview & Export!)
# ============================================================================
def crop_and_frame_image(
    im: Image.Image,
    crop_box: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0),
    fit: str = "contain",
    bg_rgb: tuple[int, int, int] = (0, 0, 0),
    fade_gain: float = 1.0,
    quantize_15bit: bool = True,
) -> Image.Image:
    """Crop source image to crop_box, fit onto 360x240 Game Bub canvas, apply fade & 15-bit quantization."""
    rgba = im.convert("RGBA")
    sw, sh = max(1, rgba.width), max(1, rgba.height)
    cx, cy, cw, ch = crop_box
    x0 = max(0, min(sw - 1, int(round(cx * sw))))
    y0 = max(0, min(sh - 1, int(round(cy * sh))))
    x1 = max(x0 + 1, min(sw, int(round((cx + cw) * sw))))
    y1 = max(y0 + 1, min(sh, int(round((cy + ch) * sh))))
    if x0 > 0 or y0 > 0 or x1 < sw or y1 < sh:
        rgba = rgba.crop((x0, y0, x1, y1))

    cw_px, ch_px = max(1, rgba.width), max(1, rgba.height)
    if fit == "stretch":
        nw, nh = SCREEN_W, SCREEN_H
    elif fit == "cover":
        scale = max(SCREEN_W / cw_px, SCREEN_H / ch_px)
        nw = max(SCREEN_W, int(round(cw_px * scale)))
        nh = max(SCREEN_H, int(round(ch_px * scale)))
    else:  # "contain"
        scale = min(SCREEN_W / cw_px, SCREEN_H / ch_px)
        nw = max(1, min(SCREEN_W, int(round(cw_px * scale))))
        nh = max(1, min(SCREEN_H, int(round(ch_px * scale))))

    resized = rgba.resize((nw, nh), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (SCREEN_W, SCREEN_H), (*bg_rgb, 255))
    ox = (SCREEN_W - nw) // 2
    oy = (SCREEN_H - nh) // 2
    canvas.alpha_composite(resized, (ox, oy))
    rgb = canvas.convert("RGB")

    if fade_gain < 0.999:
        g = max(0.0, min(1.0, float(fade_gain)))
        rgb = ImageEnhance.Brightness(rgb).enhance(g)

    if quantize_15bit:
        rgb = quantize_rgb_image_to_15bit(rgb)
    return rgb


def compute_fade_gain(t_s: float, total_s: float, fade_in_s: float, fade_out_s: float) -> float:
    gain = 1.0
    if fade_in_s > 0.005 and t_s < fade_in_s:
        gain = min(gain, max(0.0, t_s / fade_in_s))
    if fade_out_s > 0.005 and (total_s - t_s) < fade_out_s:
        gain = min(gain, max(0.0, (total_s - t_s) / fade_out_s))
    return gain


# ============================================================================
# Media Probing & Frame Extraction
# ============================================================================
_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_RE = re.compile(r"Stream\s+#\d+:\d+.*Video:.*?(\d{2,5})x(\d{2,5})")
_FPS_ONLY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*fps\b")
_TBR_ONLY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*tbr\b")
_SAR_RE = re.compile(r"\bSAR\s+(\d+):(\d+)\b")
_ROTATE_RE = re.compile(r"rotation of\s*(-?\d+(?:\.\d+)?)\s*degrees|\brotate\s*:\s*(-?\d+)", re.IGNORECASE)
_AUDIO_RE = re.compile(r"Stream\s+#\d+:\d+.*Audio:")


def probe_media(path: Path) -> MediaInfo:
    """Inspect any video, GIF, static image, or PNG folder without requiring ffprobe."""
    if not path.exists():
        raise FileNotFoundError(f"Input not found: {path}")

    if path.is_dir():
        imgs = sorted(p for p in path.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS)
        if not imgs:
            raise ValueError(f"No image frames found in folder: {path}")
        with Image.open(imgs[0]) as first:
            w, h = first.size
        dur = max(MIN_CLIP_SECONDS, len(imgs) / 24.0)
        return MediaInfo(path=path, kind="folder", width=w, height=h, duration_s=dur, fps=24.0, frame_count=len(imgs))

    ext = path.suffix.lower()
    if ext in VIDEO_EXTS:
        ff = require_ffmpeg(f"opening video '{path.name}'")
        res = subprocess.run(
            [ff, "-hide_banner", "-i", str(path)],
            capture_output=True,
            text=True,
            errors="replace",
            creationflags=_NO_WINDOW,
        )
        txt = res.stderr or ""
        dm = _DUR_RE.search(txt)
        if dm:
            dur = int(dm.group(1)) * 3600 + int(dm.group(2)) * 60 + float(dm.group(3))
        else:
            dur = MAX_CLIP_SECONDS
        vm = _VIDEO_RE.search(txt)
        if not vm:
            raise ValueError(f"No video stream detected in '{path.name}'")
        w, h = int(vm.group(1)), int(vm.group(2))
        v_line = txt[vm.start() : txt.find("\n", vm.start()) if "\n" in txt[vm.start() :] else len(txt)]
        v_block = txt[vm.start() : vm.start() + 600]
        # Prefer explicit fps over tbr so 1k tbr containers don't misreport fps
        fm = _FPS_ONLY_RE.search(v_line) or _TBR_ONLY_RE.search(v_line)
        fps = float(fm.group(1)) if fm else 30.0
        fps = max(1.0, min(120.0, fps))
        sar_n, sar_d = 1, 1
        sm = _SAR_RE.search(v_line)
        if sm:
            sn, sd = int(sm.group(1)), int(sm.group(2))
            if sn > 0 and sd > 0:
                sar_n, sar_d = sn, sd
        if sar_n != sar_d:
            w = max(1, int(round(w * sar_n / float(sar_d))))
        rm = _ROTATE_RE.search(v_block)
        if rm:
            rot_val = float(rm.group(1) or rm.group(2) or 0.0)
            if int(round(abs(rot_val))) % 180 == 90:
                w, h = h, w
        has_audio = _AUDIO_RE.search(txt) is not None
        fc = max(1, int(round(dur * fps)))
        return MediaInfo(
            path=path, kind="video", width=w, height=h,
            duration_s=max(MIN_CLIP_SECONDS, dur), fps=fps, frame_count=fc,
            has_audio=has_audio, sar_num=sar_n, sar_den=sar_d,
        )

    if ext in IMAGE_EXTS:
        with Image.open(path) as im:
            w, h = im.size
            n_frames = int(getattr(im, "n_frames", 1))
            if n_frames > 1:
                total_ms = 0
                for fi in range(n_frames):
                    im.seek(fi)
                    d = int(im.info.get("duration", 42))
                    total_ms += d if d > 0 else 42
                dur = max(MIN_CLIP_SECONDS, total_ms / 1000.0)
                fps = max(1.0, min(60.0, n_frames / dur))
                return MediaInfo(
                    path=path, kind="gif", width=w, height=h,
                    duration_s=dur, fps=fps, frame_count=n_frames, has_audio=False,
                )
            return MediaInfo(
                path=path, kind="image", width=w, height=h,
                duration_s=DEFAULT_STATIC_SECONDS, fps=24.0, frame_count=1, has_audio=False,
            )

    raise ValueError(f"Unsupported file type '{ext}'. Supported: MP4, AVI, MKV, MOV, WEBM, GIF, PNG, JPG, BMP.")


def grab_single_frame(info: MediaInfo, time_s: float) -> Image.Image:
    """Grab one PIL Image at time_s for instant editor scrubbing & cropping."""
    t = max(0.0, min(time_s, max(0.0, info.duration_s - 0.02)))
    if info.kind == "video":
        ff = require_ffmpeg("video frame preview")
        vf_parts: list[str] = []
        if info.sar_num != info.sar_den and info.sar_num > 0 and info.sar_den > 0:
            vf_parts.append("scale=round(iw*sar):ih:flags=fast_bilinear,setsar=1")
        # Cap scrubbing decode at <=960px wide so 4K/8K videos scrub instantaneously with exact aspect ratio
        vf_parts.append("scale=w='min(iw,960)':h=-2:flags=fast_bilinear")
        vf = ",".join(vf_parts)
        for cmd in (
            [
                ff, "-hide_banner", "-loglevel", "error",
                "-ss", f"{t:.3f}", "-i", str(info.path),
                "-frames:v", "1", "-vf", vf,
                "-f", "image2pipe", "-vcodec", "bmp", "-",
            ],
            [
                ff, "-hide_banner", "-loglevel", "error",
                "-i", str(info.path), "-ss", f"{t:.3f}",
                "-frames:v", "1", "-vf", vf,
                "-f", "image2pipe", "-vcodec", "bmp", "-",
            ],
        ):
            res = subprocess.run(cmd, capture_output=True, creationflags=_NO_WINDOW)
            if res.returncode == 0 and res.stdout:
                return Image.open(io.BytesIO(res.stdout)).convert("RGBA")
        raise RuntimeError(f"Could not decode preview frame at {t:.2f}s")

    if info.kind == "gif":
        with Image.open(info.path) as im:
            n_frames = int(getattr(im, "n_frames", 1))
            acc_ms = 0.0
            target_ms = t * 1000.0
            chosen = 0
            for fi in range(n_frames):
                im.seek(fi)
                d = int(im.info.get("duration", 42))
                d = d if d > 0 else 42
                if acc_ms + d >= target_ms or fi == n_frames - 1:
                    chosen = fi
                    break
                acc_ms += d
            im.seek(chosen)
            return im.convert("RGBA").copy()

    if info.kind == "folder":
        imgs = sorted(p for p in info.path.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS)
        idx = min(len(imgs) - 1, max(0, int(round(t * info.fps))))
        with Image.open(imgs[idx]) as im:
            return im.convert("RGBA").copy()

    with Image.open(info.path) as im:
        return im.convert("RGBA").copy()


# ============================================================================
# Hardware-Accurate Audio Conditioning & PCM1 Conversion
# ============================================================================
def _condition_pcm16(
    samples: list[int],
    channels: int,
    sample_rate: int,
    normalize: bool = True,
    fade_out: bool = True,
) -> list[int]:
    """Normalize peak to -1 dBFS and apply click-free 10ms fade-in + 180ms tail fade."""
    if not samples:
        return samples
    out = list(samples)

    if normalize:
        peak = max(abs(s) for s in out)
        if peak > 64:
            target_peak = 29200.0  # ~ -1.0 dBFS: loud & punchy on Game Bub speaker with zero clipping
            gain = min(8.0, target_peak / float(peak))
            if abs(gain - 1.0) > 0.03:
                out = [max(-32768, min(32767, int(round(s * gain)))) for s in out]

    total_frames = len(out) // channels
    # Crisp 10ms fade-in prevents DC pop at start of boot
    in_frames = min(total_frames // 8, int(round(sample_rate * 0.010)))
    for f in range(in_frames):
        g = f / float(max(1, in_frames))
        base = f * channels
        for c in range(channels):
            out[base + c] = int(round(out[base + c] * g))

    if fade_out:
        fade_frames = min(total_frames // 3, int(round(sample_rate * 0.18)))
        if fade_frames > 1:
            start_f = total_frames - fade_frames
            for f in range(fade_frames):
                g = 1.0 - (f / float(fade_frames))
                g *= g
                base = (start_f + f) * channels
                for c in range(channels):
                    out[base + c] = int(round(out[base + c] * g))
    return out


def load_wav_to_pcm1(
    wav_path: Path,
    target_rate: int = 24000,
    stereo: bool = False,
    fade_out: bool = True,
    normalize: bool = True,
    max_duration_s: float | None = None,
) -> tuple[bytes, int]:
    """Read an 8/16-bit PCM WAV and convert cleanly to exact GEM OS PCM1 bytes + flags."""
    if target_rate not in RATE_TO_CODE:
        target_rate = 24000

    with wave.open(str(wav_path), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if ch not in (1, 2) or sw not in (1, 2):
        raise ValueError(f"Unsupported WAV format (channels={ch}, sample_width={sw})")

    if sw == 1:
        samples = [(b - 128) << 8 for b in raw]
    else:
        samples = list(struct.unpack(f"<{len(raw) // 2}h", raw))

    if not stereo and ch == 2:
        samples = [(samples[i] + samples[i + 1]) >> 1 for i in range(0, len(samples) - 1, 2)]
        ch = 1
    elif stereo and ch == 1:
        doubled: list[int] = []
        for s in samples:
            doubled.append(s)
            doubled.append(s)
        samples = doubled
        ch = 2

    if sr != target_rate:
        src_frames = len(samples) // ch
        dst_frames = max(1, int(round(src_frames * target_rate / float(sr))))
        resampled: list[int] = []
        ratio = sr / float(target_rate)
        for i in range(dst_frames):
            pos = i * ratio
            idx = int(pos)
            frac = pos - idx
            i0 = min(idx, src_frames - 1)
            i1 = min(idx + 1, src_frames - 1)
            for c in range(ch):
                s0 = samples[i0 * ch + c]
                s1 = samples[i1 * ch + c]
                resampled.append(max(-32768, min(32767, int(round(s0 + (s1 - s0) * frac)))))
        samples = resampled

    if max_duration_s is not None and max_duration_s > 0:
        max_frames = int(round(max_duration_s * target_rate))
        if len(samples) // ch > max_frames:
            samples = samples[: max_frames * ch]

    samples = _condition_pcm16(samples, ch, target_rate, normalize=normalize, fade_out=fade_out)

    if ch == 1 and (len(samples) & 1):
        samples.append(0)

    pcm_bytes = struct.pack(f"<{len(samples)}h", *samples)
    rate_code = RATE_TO_CODE[target_rate]
    audio_flags = 1 | ((1 if ch == 2 else 0) << 1) | (rate_code << 2)
    return pcm_bytes, audio_flags


def extract_audio_to_wav(
    src_path: Path,
    out_wav: Path,
    start_s: float,
    duration_s: float,
    sample_rate: int,
    stereo: bool,
) -> bool:
    """Extract & convert audio from any video or audio file to PCM16 WAV via ffmpeg."""
    ff = require_ffmpeg(f"converting audio from '{src_path.name}'")
    cmd = [ff, "-y", "-hide_banner", "-loglevel", "error"]
    if start_s > 0.001:
        cmd += ["-ss", f"{start_s:.3f}"]
    cmd += [
        "-i", str(src_path),
        "-t", f"{duration_s:.3f}",
        "-vn",
        "-ar", str(sample_rate),
        "-ac", "2" if stereo else "1",
        "-c:a", "pcm_s16le",
        str(out_wav),
    ]
    res = subprocess.run(cmd, capture_output=True, creationflags=_NO_WINDOW)
    return res.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 44


# ============================================================================
# Core Hardware-Accurate Preview & GBS1 Export Pipeline
# ============================================================================
def _build_ffmpeg_video_vf(
    info: MediaInfo,
    eff_fps: float,
    crop_box: tuple[float, float, float, float],
    fit: str,
    bg_rgb: tuple[int, int, int],
) -> str:
    """Build an ffmpeg filtergraph matching crop_and_frame_image() at exact 360x240."""
    parts: list[str] = [
        "setpts=PTS-STARTPTS",
        f"fps={eff_fps:.4f}",
    ]
    if info.sar_num != info.sar_den and info.sar_num > 0 and info.sar_den > 0:
        parts.append("scale=round(iw*sar):ih:flags=lanczos,setsar=1")

    cx = max(0.0, min(0.999, float(crop_box[0])))
    cy = max(0.0, min(0.999, float(crop_box[1])))
    cw = max(0.001, min(1.0 - cx, float(crop_box[2])))
    ch = max(0.001, min(1.0 - cy, float(crop_box[3])))
    if cx > 0.0001 or cy > 0.0001 or cw < 0.9999 or ch < 0.9999:
        parts.append(
            f"crop=max(1\\,floor(iw*{cw:.6f})):"
            f"max(1\\,floor(ih*{ch:.6f})):"
            f"min(iw-1\\,floor(iw*{cx:.6f})):"
            f"min(ih-1\\,floor(ih*{cy:.6f}))"
        )

    bg_hex = f"{bg_rgb[0]:02x}{bg_rgb[1]:02x}{bg_rgb[2]:02x}"
    if fit == "stretch":
        parts.append(f"scale={SCREEN_W}:{SCREEN_H}:flags=lanczos")
    elif fit == "cover":
        parts.append(
            f"scale={SCREEN_W}:{SCREEN_H}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={SCREEN_W}:{SCREEN_H}:(iw-{SCREEN_W})/2:(ih-{SCREEN_H})/2"
        )
    else:  # "contain"
        parts.append(
            f"scale={SCREEN_W}:{SCREEN_H}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={SCREEN_W}:{SCREEN_H}:(ow-iw)/2:(oh-ih)/2:color=0x{bg_hex}"
        )
    return ",".join(parts)


def render_clip_exact(
    info: MediaInfo,
    cfg: ExportSettings,
    work_dir: Path,
    progress_cb: Callable[[float, str], None] | None = None,
) -> tuple[list[tuple[Image.Image, int]], bytes, int]:
    """Render the EXACT 360x240 ARGB1555 frames and EXACT PCM1 audio used by both
    Final Preview and .gbs Export — 100% WYSIWYG parity with Game Bub hardware!"""
    eff_fps = choose_effective_fps(info, cfg.fps)
    fps = max(1, min(60, int(round(eff_fps))))
    bg_rgb = parse_bg_hex(cfg.bg_hex)
    crop_box = (cfg.crop_x, cfg.crop_y, cfg.crop_w, cfg.crop_h)
    start_s, end_s = clamp_trim_window(
        cfg.start_s, cfg.end_s, info.duration_s, max_len_s=cfg.max_clip_seconds
    )
    clip_dur = max(MIN_CLIP_SECONDS, end_s - start_s)
    max_frames = min(MAX_HW_FRAMES, max(1, int(round(clip_dur * eff_fps))))

    target_ms = max(100, int(round(clip_dur * 1000.0)))
    frames: list[tuple[Image.Image, int]] = []
    if progress_cb:
        progress_cb(0.05, "Extracting video frames...")

    if info.kind == "video":
        ff = require_ffmpeg(f"converting video '{info.path.name}'")
        vf = _build_ffmpeg_video_vf(info, eff_fps, crop_box, cfg.fit, bg_rgb)
        cmd = [
            ff, "-hide_banner", "-loglevel", "error",
            "-ss", f"{start_s:.3f}",
            "-i", str(info.path),
            "-t", f"{clip_dur:.3f}",
            "-vf", vf,
            "-frames:v", str(max_frames),
            "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ]
        frame_bytes = SCREEN_W * SCREEN_H * 3
        raw_blobs: list[bytes] = []
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_NO_WINDOW,
        )
        assert proc.stdout is not None and proc.stderr is not None
        try:
            while len(raw_blobs) < max_frames:
                chunks: list[bytes] = []
                got = 0
                while got < frame_bytes:
                    part = proc.stdout.read(frame_bytes - got)
                    if not part:
                        break
                    chunks.append(part)
                    got += len(part)
                if got < frame_bytes:
                    break
                raw_blobs.append(b"".join(chunks) if len(chunks) > 1 else chunks[0])
                if progress_cb and (len(raw_blobs) % 6 == 0 or len(raw_blobs) == max_frames):
                    frac = min(1.0, len(raw_blobs) / float(max(1, max_frames)))
                    progress_cb(0.08 + 0.45 * frac, f"Decoding frame {len(raw_blobs)}/{max_frames}...")
        finally:
            proc.stdout.close()
            err_txt = proc.stderr.read().decode("utf-8", errors="replace").strip()
            proc.stderr.close()
            rc = proc.wait()

        if not raw_blobs:
            detail = f" ({err_txt})" if err_txt else f" (ffmpeg exit {rc})"
            raise RuntimeError(f"No frames were extracted from this video clip.{detail}")

        total_n = len(raw_blobs)
        holds = compute_frame_holds_ms(total_n, target_ms)
        t_acc = 0.0
        for i, blob in enumerate(raw_blobs):
            fade = compute_fade_gain(t_acc, clip_dur, cfg.fade_in_s, cfg.fade_out_s)
            rgb = Image.frombytes("RGB", (SCREEN_W, SCREEN_H), blob)
            if fade < 0.999:
                rgb = ImageEnhance.Brightness(rgb).enhance(max(0.0, min(1.0, float(fade))))
            framed = quantize_rgb_image_to_15bit(rgb)
            frames.append((framed, holds[i]))
            t_acc += holds[i] / 1000.0
            if progress_cb and (i % 10 == 0 or i == total_n - 1):
                progress_cb(0.53 + 0.14 * (i + 1) / total_n, f"Quantizing frame {i + 1}/{total_n}...")
        frames = deduplicate_frames(frames)

    elif info.kind == "gif":
        with Image.open(info.path) as im:
            n_src = int(getattr(im, "n_frames", 1))
            src_list: list[tuple[Image.Image, float, int]] = []
            acc = 0.0
            for fi in range(n_src):
                im.seek(fi)
                d = int(im.info.get("duration", 42))
                d = d if d > 0 else 42
                if acc + d / 1000.0 >= start_s and acc < end_s and len(src_list) < MAX_HW_FRAMES:
                    src_list.append((im.convert("RGBA").copy(), max(0.0, acc - start_s), d))
                acc += d / 1000.0
            if not src_list:
                im.seek(0)
                src_list.append((im.convert("RGBA").copy(), 0.0, target_ms))
        total_n = len(src_list)
        for i, (raw_im, t_rel, hold_ms) in enumerate(src_list):
            fade = compute_fade_gain(t_rel, clip_dur, cfg.fade_in_s, cfg.fade_out_s)
            framed = crop_and_frame_image(raw_im, crop_box, cfg.fit, bg_rgb, fade, quantize_15bit=True)
            frames.append((framed, max(10, hold_ms)))
            if progress_cb:
                progress_cb(0.10 + 0.55 * (i + 1) / total_n, f"Processing frame {i + 1}/{total_n}...")
        if frames and sum(h for _, h in frames) > target_ms:
            over = sum(h for _, h in frames) - target_ms
            last_im, last_h = frames[-1]
            frames[-1] = (last_im, max(16, last_h - over))
        frames = deduplicate_frames(frames)

    elif info.kind == "folder":
        imgs = sorted(p for p in info.path.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS)
        i0 = max(0, int(round(start_s * fps)))
        i1 = min(len(imgs), max(i0 + 1, int(round(end_s * fps))))
        subset = imgs[i0:i1][:MAX_HW_FRAMES]
        total_n = len(subset)
        holds = compute_frame_holds_ms(total_n, target_ms)
        t_acc = 0.0
        for i, p in enumerate(subset):
            fade = compute_fade_gain(t_acc, clip_dur, cfg.fade_in_s, cfg.fade_out_s)
            with Image.open(p) as im:
                framed = crop_and_frame_image(im, crop_box, cfg.fit, bg_rgb, fade, quantize_15bit=True)
            frames.append((framed, holds[i]))
            t_acc += holds[i] / 1000.0
            if progress_cb and (i % 6 == 0 or i == total_n - 1):
                progress_cb(0.10 + 0.55 * (i + 1) / total_n, f"Processing frame {i + 1}/{total_n}...")
        frames = deduplicate_frames(frames)

    else:  # static image
        with Image.open(info.path) as raw_im:
            base_im = raw_im.convert("RGBA").copy()
        base_rgb = crop_and_frame_image(base_im, crop_box, cfg.fit, bg_rgb, 1.0, quantize_15bit=False)
        if cfg.fade_in_s > 0.01 or cfg.fade_out_s > 0.01:
            n_f = max(2, min(MAX_HW_FRAMES, int(round(clip_dur * fps))))
            holds = compute_frame_holds_ms(n_f, target_ms)
            t_acc = 0.0
            for i in range(n_f):
                fade = compute_fade_gain(t_acc, clip_dur, cfg.fade_in_s, cfg.fade_out_s)
                rgb = ImageEnhance.Brightness(base_rgb).enhance(max(0.0, min(1.0, float(fade)))) if fade < 0.999 else base_rgb
                frames.append((quantize_rgb_image_to_15bit(rgb), holds[i]))
                t_acc += holds[i] / 1000.0
            frames = deduplicate_frames(frames)
        else:
            frames.append((quantize_rgb_image_to_15bit(base_rgb), max(300, target_ms)))

    total_s = sum(h for _, h in frames) / 1000.0
    audio_bytes = b""
    audio_flags = 0

    if cfg.include_audio:
        if progress_cb:
            progress_cb(0.68, "Conditioning hardware PCM1 audio...")
        candidate_wav = work_dir / "audio.wav"
        got_wav = False
        if cfg.audio_override is not None and cfg.audio_override.is_file():
            if cfg.audio_override.suffix.lower() == ".wav":
                shutil.copy2(cfg.audio_override, candidate_wav)
                got_wav = True
            else:
                got_wav = extract_audio_to_wav(cfg.audio_override, candidate_wav, 0.0, total_s, cfg.audio_rate, cfg.stereo)
        elif info.kind == "video" and info.has_audio:
            got_wav = extract_audio_to_wav(info.path, candidate_wav, start_s, total_s, cfg.audio_rate, cfg.stereo)
        if got_wav and candidate_wav.is_file():
            audio_bytes, audio_flags = load_wav_to_pcm1(
                candidate_wav,
                target_rate=cfg.audio_rate,
                stereo=cfg.stereo,
                fade_out=cfg.audio_fade_out,
                normalize=cfg.normalize_audio,
                max_duration_s=total_s,
            )

    return frames, audio_bytes, audio_flags


def export_gbs(
    info: MediaInfo,
    cfg: ExportSettings,
    output_path: Path,
    progress_cb: Callable[[float, str], None] | None = None,
) -> ExportResult:
    """Convert media + ExportSettings into a validated, RLE16-compressed GEM OS .gbs file."""
    fps = max(1, min(60, int(round(choose_effective_fps(info, cfg.fps)))))
    with tempfile.TemporaryDirectory(prefix="gemos_bootcreator_") as td:
        work_dir = Path(td)
        frames, audio_bytes, audio_flags = render_clip_exact(info, cfg, work_dir, progress_cb=progress_cb)
        total_s = sum(h for _, h in frames) / 1000.0

        if progress_cb:
            progress_cb(0.75, "Compressing RLE16 frames...")

        header_sz = 64
        table_off = header_sz
        table_sz = len(frames) * 12
        audio_off = (table_off + table_sz) if audio_bytes else 0
        data_cursor = table_off + table_sz + len(audio_bytes)

        encoded_frames: list[bytes] = []
        frame_entries = bytearray()
        for idx, (rgb_im, hold_ms) in enumerate(frames):
            px = image_to_argb1555_pixels(rgb_im)
            rle = rle16_encode(px)
            raw_sz = len(px) * 2
            if len(rle) < raw_sz:
                blob, enc = rle, 1
            else:
                arr = array.array("H", px)
                if _IS_BIG_ENDIAN:
                    arr.byteswap()
                blob, enc = arr.tobytes(), 0
            frame_entries.extend(struct.pack("<IIHH", data_cursor, len(blob), enc, min(65535, max(1, hold_ms))))
            encoded_frames.append(blob)
            data_cursor += len(blob)
            if progress_cb and (idx % 6 == 0 or idx == len(frames) - 1):
                progress_cb(0.75 + 0.22 * (idx + 1) / len(frames), f"Packing {idx + 1}/{len(frames)}...")

        # Intentionally leave the 32-byte GBS1 title field blank (zero-filled) so
        # exported boot screens carry no embedded name/metadata and GEM OS names
        # them cleanly from their SD card filename (without the .gbs extension).
        title_str = ""
        title_bytes = b"\x00" * 32
        hdr = struct.pack(
            "<4sHHHHHHIIII32s",
            b"GBS1",
            1,
            SCREEN_W,
            SCREEN_H,
            fps,
            len(frames),
            audio_flags,
            audio_off,
            len(audio_bytes),
            max(0, min(10000, int(cfg.audio_delay_ms))),
            table_off,
            title_bytes,
        )
        assert len(hdr) == 64

        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("wb") as f:
            f.write(hdr)
            f.write(frame_entries)
            if audio_bytes:
                f.write(audio_bytes)
            for blob in encoded_frames:
                f.write(blob)

        if progress_cb:
            progress_cb(1.0, "Export complete!")

        return ExportResult(
            output_path=output_path,
            file_size=output_path.stat().st_size,
            frame_count=len(frames),
            duration_s=total_s,
            fps=fps,
            audio_bytes=len(audio_bytes),
            audio_flags=audio_flags,
            title=title_str,
        )


def verify_gbs_file(path: Path) -> dict:
    """Validate a GBS1 file against the exact GEM OS firmware loader rules."""
    data = path.read_bytes()
    if len(data) < 64:
        raise ValueError("GBS file smaller than 64-byte header")
    magic, ver, w, h, fps, nf, aflags, aoff, abytes, adelay, toff, title_raw = struct.unpack(
        "<4sHHHHHHIIII32s", data[:64]
    )
    if magic != b"GBS1" or ver != 1:
        raise ValueError(f"Bad GBS header magic={magic!r} ver={ver}")
    if not (1 <= w <= SCREEN_W and 1 <= h <= SCREEN_H):
        raise ValueError(f"Bad dimensions {w}x{h}")
    if not (1 <= nf <= MAX_HW_FRAMES and 1 <= fps <= 60):
        raise ValueError(f"Bad frame_count={nf} or fps={fps}")
    if toff + nf * 12 > len(data):
        raise ValueError("Frame table out of bounds")
    if aflags & 1:
        if abytes == 0 or aoff + abytes > len(data):
            raise ValueError("Audio payload out of bounds")
    total_ms = 0
    for i in range(nf):
        off, sz, enc, hold = struct.unpack_from("<IIHH", data, toff + i * 12)
        if enc not in (0, 1) or off + sz > len(data):
            raise ValueError(f"Invalid frame {i}: off={off} sz={sz} enc={enc}")
        total_ms += hold if hold > 0 else max(16, 1000 // fps)
    return {
        "width": w,
        "height": h,
        "fps": fps,
        "frame_count": nf,
        "duration_s": total_ms / 1000.0,
        "has_audio": bool(aflags & 1),
        "stereo": bool(aflags & 2),
        "audio_rate": CODE_TO_RATE.get((aflags >> 2) & 3, 24000),
        "audio_bytes": abytes,
        "audio_delay_ms": adelay,
        "title": title_raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore"),
    }


def detect_default_bootscreens_dir() -> Path:
    """If launched from a Game Bub SD card root, default exports into ./bootscreens/."""
    appimage = os.environ.get("APPIMAGE")
    if appimage:
        base = Path(appimage).resolve().parent
    elif getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent
    for cand in (base / "bootscreens", Path("/sdcard/bootscreens")):
        if cand.is_dir():
            return cand
    if (base / "cores").is_dir() or (base / "roms").is_dir():
        return base / "bootscreens"
    return Path.home()


# ============================================================================
# Cross-Platform Audio Preview Helper
# ============================================================================
class _PreviewAudioPlayer:
    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None

    def play(self, wav_path: Path) -> None:
        self.stop()
        if sys.platform == "win32":
            try:
                import winsound  # type: ignore

                winsound.PlaySound(str(wav_path), winsound.SND_FILENAME | winsound.SND_ASYNC)
                return
            except Exception:
                return
        for cmd in (
            (["afplay", str(wav_path)] if sys.platform == "darwin" else None),
            (["pw-play", str(wav_path)] if shutil.which("pw-play") else None),
            (["paplay", str(wav_path)] if shutil.which("paplay") else None),
            (["aplay", "-q", str(wav_path)] if shutil.which("aplay") else None),
            (["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(wav_path)] if shutil.which("ffplay") else None),
        ):
            if cmd:
                try:
                    self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return
                except Exception:
                    pass

    def stop(self) -> None:
        if sys.platform == "win32":
            try:
                import winsound  # type: ignore

                winsound.PlaySound(None, winsound.SND_PURGE)
            except Exception:
                pass
        if self._proc is not None:
            try:
                self._proc.terminate()
            except Exception:
                pass
            self._proc = None


# ============================================================================
# Visual Editor GUI (Interactive Crop + Exact Game Bub Preview)
# ============================================================================
def run_gui(initial_file: Path | None = None, smoke_test: bool = False) -> int:
    try:
        import tkinter as tk
        from tkinter import colorchooser, filedialog, messagebox, ttk
    except ImportError as exc:
        print(
            "Error: Tkinter is required for the visual editor.\n"
            "  Ubuntu/Debian: sudo apt install python3-tk\n"
            "  Fedora:        sudo dnf install python3-tkinter\n"
            "  Arch:          sudo pacman -S tk\n"
            f"({exc})",
            file=sys.stderr,
        )
        return 1

    if Image is None:
        if smoke_test:
            print("GUI smoke test FAILED: Pillow (PIL.Image) could not be imported.", file=sys.stderr, flush=True)
            return 1
        err_root = tk.Tk()
        err_root.withdraw()
        messagebox.showerror(
            "Missing Dependency: Pillow",
            "Pillow is required to run GEM OS Boot Screen Creator.\n\n"
            "Install it with:\n"
            "  pip install pillow imageio-ffmpeg\n"
            "(or download the standalone AppImage / .exe from GitHub Releases)",
        )
        err_root.destroy()
        return 1

    try:
        from PIL import ImageTk as _ImageTk  # type: ignore
    except ImportError:
        _ImageTk = None

    def make_photo(im: Image.Image) -> Any:
        if _ImageTk is not None:
            return _ImageTk.PhotoImage(im)
        # Pure-Tk binary PPM fallback so Linux distros without python3-pil.imagetk still work!
        rgb = im if im.mode == "RGB" else im.convert("RGB")
        header = f"P6 {rgb.width} {rgb.height} 255\n".encode("ascii")
        return tk.PhotoImage(data=header + rgb.tobytes())

    UI_FONT = "Segoe UI" if sys.platform == "win32" else ("Helvetica" if sys.platform == "darwin" else "DejaVu Sans")

    BG = "#0f111a"
    PANEL = "#171a26"
    CARD = "#1e2233"
    BORDER = "#2d334d"
    FG = "#e8ecf8"
    MUTED = "#8d96b3"
    ACCENT = "#22d3ee"
    GOOD = "#34d399"
    WARN = "#fbbf24"
    BTN_BG = "#252b42"
    BTN_HOV = "#313957"

    has_dnd = False
    try:
        from tkinterdnd2 import DND_FILES, TkinterDnD  # type: ignore

        root = TkinterDnD.Tk()
        has_dnd = True
    except Exception:
        # Clean up any half-initialized Tk root left behind if tkdnd failed to load
        try:
            leaked = getattr(tk, "_default_root", None)
            if leaked is not None:
                leaked.destroy()
        except Exception:
            pass
        DND_FILES = None
        root = tk.Tk()

    root.title(f"GEM OS Boot Screen Creator v{__version__}")
    root.configure(bg=BG)
    root.withdraw()  # Measure true widget sizes before placing window cleanly on screen

    scr_w = max(800, root.winfo_screenwidth())
    scr_h = max(600, root.winfo_screenheight())
    if scr_w >= 1360 and scr_h >= 820:
        init_pw, init_ph = 540, 360
    elif scr_w >= 1120 and scr_h >= 700:
        init_pw, init_ph = 450, 300
    else:
        init_pw, init_ph = 360, 240

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure("TFrame", background=BG)
    style.configure("TLabel", background=BG, foreground=FG, font=(UI_FONT, 9))
    style.configure("Title.TLabel", background=BG, foreground=ACCENT, font=(UI_FONT, 13, "bold"))
    style.configure("Sub.TLabel", background=BG, foreground=MUTED, font=(UI_FONT, 9))
    style.configure("TCheckbutton", background=PANEL, foreground=FG, font=(UI_FONT, 9))
    style.map("TCheckbutton", background=[("active", PANEL)])
    style.configure("TCombobox", fieldbackground=CARD, background=BTN_BG, foreground=FG, arrowcolor=FG)
    style.configure("Horizontal.TScale", background=PANEL, troughcolor=CARD)
    style.configure("Horizontal.TProgressbar", troughcolor=CARD, background=ACCENT, bordercolor=BORDER)
    style.configure("Dark.Vertical.TScrollbar", background=BTN_BG, troughcolor=PANEL, bordercolor=BORDER, arrowcolor=FG)

    # ---- Editor State ----
    state = {
        "info": None,               # MediaInfo | None
        "raw_frame": None,          # PIL RGBA source frame at current playhead
        "preview_tk": None,         # PhotoImage ref
        "view_mode": "crop",        # "crop" (interactive visual crop box) | "final" (exact 360x240 Game Bub view)
        "prev_w": init_pw,
        "prev_h": init_ph,
        "resize_job": None,
        "crop_x": 0.0,
        "crop_y": 0.0,
        "crop_w": 1.0,
        "crop_h": 1.0,
        "src_rect": (0, 0, init_pw, init_ph),  # (ox, oy, rw, rh) of source image on canvas in "crop" mode
        "start_s": 0.0,
        "end_s": MAX_CLIP_SECONDS,
        "playhead_s": 0.0,
        "audio_override": None,
        "bg_hex": "000000",
        "playing": False,
        "play_after_id": None,
        "play_tmpdir": None,
        "win_timer_hi": False,
        "exporting": False,
        "scrub_job": None,
    }
    audio_player = _PreviewAudioPlayer()

    # ---- Tk Vars ----
    var_fit = tk.StringVar(value="contain")
    var_lock_32 = tk.BooleanVar(value=True)
    var_fps = tk.IntVar(value=MAX_HW_FPS)
    var_fade_in = tk.DoubleVar(value=0.15)
    var_fade_out = tk.DoubleVar(value=0.25)
    var_inc_audio = tk.BooleanVar(value=True)
    var_audio_rate = tk.StringVar(value="24 kHz (Recommended)")
    var_stereo = tk.BooleanVar(value=False)
    var_audio_delay = tk.IntVar(value=0)
    var_audio_fade = tk.BooleanVar(value=True)
    var_norm_audio = tk.BooleanVar(value=True)
    var_start = tk.StringVar(value="0.00")
    var_len = tk.StringVar(value="5.00")
    var_status = tk.StringVar(value="Open or drop any MP4, AVI, MKV, MOV, WEBM, GIF, or PNG to start editing.")
    var_audio_lbl = tk.StringVar(value="Source: Video audio")
    var_meta = tk.StringVar(value="No media loaded")
    var_crop_info = tk.StringVar(value="Crop: Full frame")
    var_est = tk.StringVar(value="360×240 ARGB1555 • Max 5.0s • GBS1")

    RATE_CHOICES = {
        "24 kHz (Recommended)": 24000,
        "16 kHz (Compact)": 16000,
        "48 kHz (Hi-Fi)": 48000,
        "12 kHz (Smallest)": 12000,
    }

    def mk_btn(parent, text, cmd, primary=False, active=False, padx=10, pady=5):
        if primary:
            bg, fg, abg = ACCENT, "#091018", "#67e8f9"
        elif active:
            bg, fg, abg = "#164e63", "#ecfeff", "#0e7490"
        else:
            bg, fg, abg = BTN_BG, FG, BTN_HOV
        return tk.Button(
            parent, text=text, command=cmd, bg=bg, fg=fg,
            activebackground=abg, activeforeground=fg,
            relief="flat", bd=0, padx=padx, pady=pady, cursor="hand2",
            font=(UI_FONT, 9, "bold" if (primary or active) else "normal"),
        )

    # ---- Top Header Bar ----
    hdr = ttk.Frame(root, padding=(14, 10, 14, 6))
    hdr.pack(fill="x")
    left_hdr = ttk.Frame(hdr)
    left_hdr.pack(side="left", fill="x", expand=True)
    ttk.Label(left_hdr, text=f"GEM OS Boot Screen Creator  v{__version__}", style="Title.TLabel").pack(anchor="w")
    ff_found = find_ffmpeg()
    ff_note = "FFmpeg ready (MP4/AVI/MKV/MOV/WEBM + Audio)" if ff_found else "FFmpeg not found (PNG/GIF only — install ffmpeg for video)"
    ttk.Label(left_hdr, text=ff_note, style="Sub.TLabel").pack(anchor="w")

    btn_hdr = ttk.Frame(hdr)
    btn_hdr.pack(side="right")
    mk_btn(btn_hdr, "Open Video / Image...", lambda: browse_input_file()).pack(side="left", padx=(0, 6))
    mk_btn(btn_hdr, "Open PNG Folder...", lambda: browse_input_folder()).pack(side="left")

    # ---- Main Two-Column Body ----
    body = ttk.Frame(root, padding=(14, 4, 14, 6))
    body.pack(fill="both", expand=True)
    body.columnconfigure(0, weight=1)
    body.columnconfigure(1, weight=0)
    body.rowconfigure(0, weight=1)

    # ==== LEFT COLUMN: Interactive Crop / Game Bub Preview + Timeline ====
    left_col = tk.Frame(body, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
    left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 10))

    # Mode Switcher Bar (Crop Editor vs Exact Game Bub Final Preview)
    mode_bar = tk.Frame(left_col, bg=PANEL)
    mode_bar.pack(fill="x", padx=12, pady=(10, 4))
    btn_tab_crop = mk_btn(mode_bar, "Crop & Frame", lambda: set_view_mode("crop"), active=True, padx=9, pady=4)
    btn_tab_crop.pack(side="left", padx=(0, 6))
    btn_tab_final = mk_btn(mode_bar, "Game Bub Preview (360×240)", lambda: set_view_mode("final"), padx=9, pady=4)
    btn_tab_final.pack(side="left")
    tk.Label(mode_bar, textvariable=var_meta, bg=PANEL, fg=MUTED, font=(UI_FONT, 8)).pack(side="right", padx=(6, 0))

    # Responsive 3:2 Canvas Holder (auto-scales smoothly on window resize!)
    prev_holder = tk.Frame(left_col, bg=PANEL, width=init_pw + 18, height=init_ph + 18)
    prev_holder.pack(fill="both", expand=True, padx=12, pady=4)
    prev_holder.pack_propagate(False)
    bezel = tk.Frame(prev_holder, bg="#07090f", padx=8, pady=8, highlightbackground=BORDER, highlightthickness=1)
    bezel.place(relx=0.5, rely=0.5, anchor="center")
    prev_canvas = tk.Canvas(bezel, width=init_pw, height=init_ph, bg="#05060a", highlightthickness=0, cursor="hand2")
    prev_canvas.pack()

    # Quick Crop Action Row right under canvas
    crop_bar = tk.Frame(left_col, bg=PANEL)
    crop_bar.pack(fill="x", padx=12, pady=(4, 2))
    mk_btn(crop_bar, "Fill 3:2 Crop", lambda: apply_preset_3_2_crop(), padx=8, pady=3).pack(side="left", padx=(0, 5))
    mk_btn(crop_bar, "Full Frame", lambda: apply_preset_full_frame(), padx=8, pady=3).pack(side="left", padx=(0, 8))
    ttk.Checkbutton(crop_bar, text="Lock 3:2", variable=var_lock_32, command=lambda: on_lock_toggle()).pack(side="left")
    tk.Label(crop_bar, textvariable=var_crop_info, bg=PANEL, fg=MUTED, font=(UI_FONT, 8)).pack(side="right", padx=(6, 0))

    # Playback + Exact Trim Inputs Row
    play_row = tk.Frame(left_col, bg=PANEL)
    play_row.pack(fill="x", padx=12, pady=(6, 2))
    btn_play = mk_btn(play_row, "▶  Play Game Bub Preview", lambda: toggle_preview_playback(), primary=True)
    btn_play.pack(side="left")
    tk.Label(play_row, text="Start (s):", bg=PANEL, fg=MUTED, font=(UI_FONT, 8)).pack(side="left", padx=(10, 3))
    ent_start = tk.Entry(play_row, textvariable=var_start, width=6, bg=CARD, fg=FG, insertbackground=FG, relief="flat", justify="center")
    ent_start.pack(side="left")
    tk.Label(play_row, text="Len (≤5s):", bg=PANEL, fg=MUTED, font=(UI_FONT, 8)).pack(side="left", padx=(8, 3))
    ent_len = tk.Entry(play_row, textvariable=var_len, width=6, bg=CARD, fg=FG, insertbackground=FG, relief="flat", justify="center")
    ent_len.pack(side="left")

    # Interactive Trim Timeline Canvas
    TL_H = 68
    tl_wrap = tk.Frame(left_col, bg=PANEL)
    tl_wrap.pack(fill="x", padx=12, pady=(6, 10))
    tl_canvas = tk.Canvas(tl_wrap, height=TL_H, bg=CARD, highlightbackground=BORDER, highlightthickness=1, cursor="sb_h_double_arrow")
    tl_canvas.pack(fill="x")

    # ==== RIGHT COLUMN: Settings & Export (auto-scrolls only if window is shrunk very small) ====
    right_outer = tk.Frame(body, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
    right_outer.grid(row=0, column=1, sticky="nsew")
    right_canvas = tk.Canvas(right_outer, bg=PANEL, highlightthickness=0, bd=0)
    right_sb = ttk.Scrollbar(right_outer, orient="vertical", command=right_canvas.yview, style="Dark.Vertical.TScrollbar")
    right_canvas.configure(yscrollcommand=right_sb.set)
    right_canvas.pack(side="left", fill="both", expand=True)
    right_col = tk.Frame(right_canvas, bg=PANEL)
    right_win_id = right_canvas.create_window((0, 0), window=right_col, anchor="nw")

    def _sync_right_scroll(_event=None) -> None:
        right_canvas.configure(scrollregion=right_canvas.bbox("all"))
        req_h = right_col.winfo_reqheight()
        vis_h = right_canvas.winfo_height()
        if vis_h > 10 and req_h > vis_h + 2:
            if not right_sb.winfo_ismapped():
                right_sb.pack(side="right", fill="y")
        else:
            if right_sb.winfo_ismapped():
                right_sb.pack_forget()
            right_canvas.yview_moveto(0.0)

    def _on_right_canvas_cfg(event) -> None:
        right_canvas.itemconfigure(right_win_id, width=event.width)
        _sync_right_scroll()

    right_col.bind("<Configure>", _sync_right_scroll)
    right_canvas.bind("<Configure>", _on_right_canvas_cfg)

    def _on_right_wheel(event) -> None:
        if not right_sb.winfo_ismapped():
            return
        if getattr(event, "num", None) == 4:
            right_canvas.yview_scroll(-2, "units")
        elif getattr(event, "num", None) == 5:
            right_canvas.yview_scroll(2, "units")
        elif getattr(event, "delta", 0):
            step = -1 if event.delta > 0 else 1
            right_canvas.yview_scroll(step * 2, "units")

    for w_bind in (right_canvas, right_col):
        w_bind.bind("<MouseWheel>", _on_right_wheel)
        w_bind.bind("<Button-4>", _on_right_wheel)
        w_bind.bind("<Button-5>", _on_right_wheel)

    def section_hdr(parent, title_txt: str):
        f = tk.Frame(parent, bg=PANEL)
        f.pack(fill="x", padx=12, pady=(10, 4))
        tk.Label(f, text=title_txt, bg=PANEL, fg=ACCENT, font=(UI_FONT, 9, "bold")).pack(side="left")
        tk.Frame(f, bg=BORDER, height=1).pack(side="left", fill="x", expand=True, padx=(8, 0), pady=6)

    section_hdr(right_col, "BOOT SCREEN & VIDEO")

    r2 = tk.Frame(right_col, bg=PANEL)
    r2.pack(fill="x", padx=12, pady=3)
    tk.Label(r2, text="Screen Fit:", bg=PANEL, fg=FG, font=(UI_FONT, 8), width=14, anchor="w").pack(side="left")
    for val, lbl in (("contain", "Letterbox"), ("cover", "Fill Crop"), ("stretch", "Stretch")):
        tk.Radiobutton(
            r2, text=lbl, value=val, variable=var_fit, command=lambda: refresh_canvas(),
            bg=PANEL, fg=FG, selectcolor=CARD, activebackground=PANEL, activeforeground=ACCENT, font=(UI_FONT, 8),
        ).pack(side="left", padx=(0, 6))

    r3 = tk.Frame(right_col, bg=PANEL)
    r3.pack(fill="x", padx=12, pady=2)
    tk.Label(r3, text="Max FPS:", bg=PANEL, fg=FG, font=(UI_FONT, 8), width=14, anchor="w").pack(side="left")
    for fps_opt, fps_lbl in ((15, "15"), (24, "24"), (30, "30 (Max)")):
        tk.Radiobutton(
            r3, text=fps_lbl, value=fps_opt, variable=var_fps, command=lambda: update_estimate(),
            bg=PANEL, fg=FG, selectcolor=CARD, activebackground=PANEL, activeforeground=ACCENT, font=(UI_FONT, 8),
        ).pack(side="left", padx=(0, 8))

    r_bg = tk.Frame(right_col, bg=PANEL)
    r_bg.pack(fill="x", padx=12, pady=2)
    tk.Label(r_bg, text="Letterbox BG:", bg=PANEL, fg=FG, font=(UI_FONT, 8), width=14, anchor="w").pack(side="left")
    bg_swatch = tk.Label(r_bg, text="   ", bg="#000000", highlightbackground=BORDER, highlightthickness=1)
    bg_swatch.pack(side="left", padx=(0, 6))

    def set_bg_hex(hx: str):
        state["bg_hex"] = hx.lstrip("#")
        bg_swatch.configure(bg="#" + state["bg_hex"])
        refresh_canvas()

    def pick_bg_color():
        chosen = colorchooser.askcolor(color="#" + state["bg_hex"], title="Letterbox Background Color")
        if chosen and chosen[1]:
            set_bg_hex(chosen[1])

    mk_btn(r_bg, "Black", lambda: set_bg_hex("000000"), padx=7, pady=3).pack(side="left", padx=2)
    mk_btn(r_bg, "White", lambda: set_bg_hex("FFFFFF"), padx=7, pady=3).pack(side="left", padx=2)
    mk_btn(r_bg, "Color...", pick_bg_color, padx=7, pady=3).pack(side="left", padx=2)

    def add_slider(parent, label: str, var: tk.DoubleVar, lo: float, hi: float, fmt: str = "{:.2f}s"):
        row = tk.Frame(parent, bg=PANEL)
        row.pack(fill="x", padx=12, pady=2)
        tk.Label(row, text=label, bg=PANEL, fg=FG, font=(UI_FONT, 8), width=14, anchor="w").pack(side="left")
        val_lbl = tk.Label(row, text=fmt.format(var.get()), bg=PANEL, fg=MUTED, font=(UI_FONT, 8), width=6, anchor="e")
        val_lbl.pack(side="right")

        def _chg(_v):
            val_lbl.configure(text=fmt.format(var.get()))
            refresh_canvas()

        ttk.Scale(row, from_=lo, to=hi, variable=var, orient="horizontal", command=_chg).pack(side="left", fill="x", expand=True)

    add_slider(right_col, "Fade In:", var_fade_in, 0.0, 0.6, "{:.2f}s")
    add_slider(right_col, "Fade Out:", var_fade_out, 0.0, 0.8, "{:.2f}s")

    section_hdr(right_col, "HARDWARE BOOT AUDIO (PCM1)")
    ra1 = tk.Frame(right_col, bg=PANEL)
    ra1.pack(fill="x", padx=12, pady=2)
    ttk.Checkbutton(ra1, text="Include Audio", variable=var_inc_audio, command=lambda: update_estimate()).pack(side="left")
    ttk.Checkbutton(ra1, text="Auto Volume", variable=var_norm_audio).pack(side="left", padx=(10, 0))
    ttk.Checkbutton(ra1, text="Tail Fade", variable=var_audio_fade).pack(side="left", padx=(10, 0))

    ra2 = tk.Frame(right_col, bg=PANEL)
    ra2.pack(fill="x", padx=12, pady=2)
    tk.Label(ra2, textvariable=var_audio_lbl, bg=PANEL, fg=MUTED, font=(UI_FONT, 8)).pack(side="left", fill="x", expand=True)
    mk_btn(ra2, "Audio File...", lambda: browse_audio_file(), padx=8, pady=3).pack(side="right", padx=(4, 0))
    mk_btn(ra2, "Reset", lambda: clear_audio_override(), padx=7, pady=3).pack(side="right")

    ra3 = tk.Frame(right_col, bg=PANEL)
    ra3.pack(fill="x", padx=12, pady=2)
    tk.Label(ra3, text="Sample Rate:", bg=PANEL, fg=FG, font=(UI_FONT, 8), width=14, anchor="w").pack(side="left")
    cb_rate = ttk.Combobox(ra3, textvariable=var_audio_rate, values=list(RATE_CHOICES.keys()), state="readonly", width=21)
    cb_rate.pack(side="left", fill="x", expand=True)
    cb_rate.bind("<<ComboboxSelected>>", lambda _e: update_estimate())

    ra4 = tk.Frame(right_col, bg=PANEL)
    ra4.pack(fill="x", padx=12, pady=2)
    ttk.Checkbutton(ra4, text="Stereo (2× size)", variable=var_stereo, command=lambda: update_estimate()).pack(side="left")
    tk.Label(ra4, text="Delay (ms):", bg=PANEL, fg=MUTED, font=(UI_FONT, 8)).pack(side="left", padx=(14, 4))
    tk.Entry(ra4, textvariable=var_audio_delay, width=6, bg=CARD, fg=FG, insertbackground=FG, relief="flat", justify="center").pack(side="left")

    section_hdr(right_col, "EXPORT FOR GAME BUB")
    tk.Label(right_col, textvariable=var_est, bg=PANEL, fg=GOOD, font=(UI_FONT, 8, "bold")).pack(anchor="w", padx=12, pady=(0, 6))
    exp_row = tk.Frame(right_col, bg=PANEL)
    exp_row.pack(fill="x", padx=12, pady=(0, 10))
    btn_export = mk_btn(exp_row, "Export .gbs Boot Screen...", lambda: start_export_gbs(), primary=True)
    btn_export.pack(fill="x", expand=True)

    # ---- Bottom Progress & Status ----
    bot = ttk.Frame(root, padding=(16, 4, 16, 12))
    bot.pack(fill="x")
    prog = ttk.Progressbar(bot, mode="determinate", maximum=100)
    prog.pack(fill="x", pady=(0, 4))
    tk.Label(bot, textvariable=var_status, bg=BG, fg=MUTED, font=(UI_FONT, 8), anchor="w").pack(fill="x")

    # ========================================================================
    # Interactive Visual Crop + Final Preview Rendering
    # ========================================================================
    def current_settings() -> ExportSettings:
        try:
            delay_ms = max(0, min(10000, int(var_audio_delay.get())))
        except Exception:
            delay_ms = 0
        return ExportSettings(
            start_s=state["start_s"],
            end_s=state["end_s"],
            fps=max(1, min(MAX_HW_FPS, int(var_fps.get()))),
            fit=var_fit.get(),
            crop_x=state["crop_x"],
            crop_y=state["crop_y"],
            crop_w=state["crop_w"],
            crop_h=state["crop_h"],
            bg_hex=state["bg_hex"],
            fade_in_s=float(var_fade_in.get()),
            fade_out_s=float(var_fade_out.get()),
            include_audio=bool(var_inc_audio.get()),
            audio_override=state["audio_override"],
            audio_rate=RATE_CHOICES.get(var_audio_rate.get(), 24000),
            stereo=bool(var_stereo.get()),
            audio_delay_ms=delay_ms,
            audio_fade_out=bool(var_audio_fade.get()),
            normalize_audio=bool(var_norm_audio.get()),
            title="",
            max_clip_seconds=MAX_CLIP_SECONDS,
        )

    def update_crop_readout() -> None:
        info = state["info"]
        if not info:
            var_crop_info.set("Crop: Full frame")
            return
        pw = int(round(state["crop_w"] * info.width))
        ph = int(round(state["crop_h"] * info.height))
        var_crop_info.set(f"Crop: {pw}×{ph} → 360×240")

    def set_view_mode(mode: str) -> None:
        stop_preview_playback()
        state["view_mode"] = mode
        if mode == "crop":
            btn_tab_crop.configure(bg="#164e63", fg="#ecfeff", font=(UI_FONT, 9, "bold"))
            btn_tab_final.configure(bg=BTN_BG, fg=FG, font=(UI_FONT, 9, "normal"))
        else:
            btn_tab_crop.configure(bg=BTN_BG, fg=FG, font=(UI_FONT, 9, "normal"))
            btn_tab_final.configure(bg="#164e63", fg="#ecfeff", font=(UI_FONT, 9, "bold"))
        refresh_canvas()

    def draw_empty_canvas() -> None:
        pw, ph = state["prev_w"], state["prev_h"]
        prev_canvas.delete("all")
        prev_canvas.create_rectangle(14, 14, pw - 14, ph - 14, outline=BORDER, dash=(6, 4), width=2)
        title_sz = 13 if pw >= 480 else (11 if pw >= 390 else 10)
        sub_sz = 9 if pw >= 440 else 8
        prev_canvas.create_text(
            pw // 2, ph // 2 - 24,
            text="Drop ANY Video, GIF, or PNG Here" if has_dnd else "Click Here to Open a Video, GIF, or PNG",
            fill=FG, font=(UI_FONT, title_sz, "bold"),
        )
        prev_canvas.create_text(
            pw // 2, ph // 2 + 4,
            text="MP4 • AVI • MKV • MOV • WEBM • GIF • PNG • JPG",
            fill=ACCENT, font=(UI_FONT, sub_sz),
        )
        prev_canvas.create_text(
            pw // 2, ph // 2 + 28,
            text=f"Crop visually to 3:2  •  Trim up to {MAX_CLIP_SECONDS:.0f}s  •  Exact Game Bub Preview",
            fill=MUTED, font=(UI_FONT, 8),
        )

    def render_final_rgb_to_canvas(rgb_360x240: Image.Image) -> None:
        pw, ph = state["prev_w"], state["prev_h"]
        scaled = rgb_360x240.resize((pw, ph), Image.Resampling.NEAREST)
        tk_img = make_photo(scaled)
        state["preview_tk"] = tk_img
        prev_canvas.delete("all")
        prev_canvas.create_image(0, 0, anchor="nw", image=tk_img)

    def refresh_canvas() -> None:
        raw = state["raw_frame"]
        info = state["info"]
        if raw is None or info is None:
            draw_empty_canvas()
            return
        update_crop_readout()
        cfg = current_settings()
        pw, ph = state["prev_w"], state["prev_h"]

        if state["view_mode"] == "final":
            dur = max(MIN_CLIP_SECONDS, cfg.end_s - cfg.start_s)
            t_rel = max(0.0, min(dur, state["playhead_s"] - cfg.start_s))
            fade = compute_fade_gain(t_rel, dur, cfg.fade_in_s, cfg.fade_out_s)
            exact = crop_and_frame_image(
                raw, (cfg.crop_x, cfg.crop_y, cfg.crop_w, cfg.crop_h),
                cfg.fit, parse_bg_hex(cfg.bg_hex), fade, quantize_15bit=True,
            )
            render_final_rgb_to_canvas(exact)
            prev_canvas.create_rectangle(6, 6, 178, 24, fill="#091018", outline=ACCENT)
            prev_canvas.create_text(92, 15, text="EXACT 360×240 ARGB1555", fill=ACCENT, font=(UI_FONT, 7, "bold"))
            return

        # "crop" mode: show full source frame fitted inside pw x ph with draggable 3:2 crop overlay!
        sw, sh = max(1, raw.width), max(1, raw.height)
        sc = min(pw / sw, ph / sh)
        rw = max(1, int(round(sw * sc)))
        rh = max(1, int(round(sh * sc)))
        ox = (pw - rw) // 2
        oy = (ph - rh) // 2
        state["src_rect"] = (ox, oy, rw, rh)

        disp_src = raw.convert("RGB").resize((rw, rh), Image.Resampling.LANCZOS)
        # Dim region outside the crop box right on the PIL image for crisp visual contrast!
        dimmed = ImageEnhance.Brightness(disp_src).enhance(0.38)
        bx0 = int(round(state["crop_x"] * rw))
        by0 = int(round(state["crop_y"] * rh))
        bx1 = max(bx0 + 1, min(rw, int(round((state["crop_x"] + state["crop_w"]) * rw))))
        by1 = max(by0 + 1, min(rh, int(round((state["crop_y"] + state["crop_h"]) * rh))))
        dimmed.paste(disp_src.crop((bx0, by0, bx1, by1)), (bx0, by0))

        full_bg = Image.new("RGB", (pw, ph), (8, 10, 16))
        full_bg.paste(dimmed, (ox, oy))
        tk_img = make_photo(full_bg)
        state["preview_tk"] = tk_img

        prev_canvas.delete("all")
        prev_canvas.create_image(0, 0, anchor="nw", image=tk_img)

        cx0, cy0, cx1, cy1 = ox + bx0, oy + by0, ox + bx1, oy + by1
        # Rule-of-thirds guides inside crop box
        for f in (1 / 3, 2 / 3):
            gx = cx0 + (cx1 - cx0) * f
            gy = cy0 + (cy1 - cy0) * f
            prev_canvas.create_line(gx, cy0, gx, cy1, fill="#22d3ee", dash=(2, 4), width=1)
            prev_canvas.create_line(cx0, gy, cx1, gy, fill="#22d3ee", dash=(2, 4), width=1)
        # Crop border + 4 corner drag handles
        prev_canvas.create_rectangle(cx0, cy0, cx1, cy1, outline=ACCENT, width=2)
        hs = 6
        for hx, hy in ((cx0, cy0), (cx1, cy0), (cx0, cy1), (cx1, cy1)):
            prev_canvas.create_rectangle(hx - hs, hy - hs, hx + hs, hy + hs, fill=ACCENT, outline="#082f49", width=1)

        prev_canvas.create_rectangle(6, 6, 218, 24, fill="#091018", outline=BORDER)
        prev_canvas.create_text(112, 15, text="Drag box to pan • Drag corners to crop", fill=FG, font=(UI_FONT, 7))

    def _apply_preview_resize(hw: int, hh: int) -> None:
        state["resize_job"] = None
        aw = max(240, hw - 18)
        ah = max(160, hh - 18)
        ph = min(ah, int(aw * 2 // 3))
        pw = min(aw, int(round(ph * 1.5)))
        pw = max(240, min(900, pw))
        ph = max(160, min(600, int(round(pw * 2 / 3))))
        if pw == state["prev_w"] and ph == state["prev_h"]:
            return
        state["prev_w"] = pw
        state["prev_h"] = ph
        prev_canvas.configure(width=pw, height=ph)
        refresh_canvas()

    def _on_prev_holder_configure(event) -> None:
        if state["resize_job"] is not None:
            try:
                root.after_cancel(state["resize_job"])
            except Exception:
                pass
        w, h = event.width, event.height
        state["resize_job"] = root.after(25, lambda: _apply_preview_resize(w, h))

    prev_holder.bind("<Configure>", _on_prev_holder_configure)

    # ---- Interactive Crop Box Mouse Handling ----
    crop_drag = {"mode": None, "x0": 0, "y0": 0, "init": (0.0, 0.0, 1.0, 1.0)}

    def on_prev_press(ev) -> None:
        if state["info"] is None:
            browse_input_file()
            return
        if state["view_mode"] != "crop" or state["playing"]:
            return
        ox, oy, rw, rh = state["src_rect"]
        cx0 = ox + state["crop_x"] * rw
        cy0 = oy + state["crop_y"] * rh
        cx1 = ox + (state["crop_x"] + state["crop_w"]) * rw
        cy1 = oy + (state["crop_y"] + state["crop_h"]) * rh
        hit = 14
        mode = None
        if abs(ev.x - cx0) <= hit and abs(ev.y - cy0) <= hit:
            mode = "nw"
        elif abs(ev.x - cx1) <= hit and abs(ev.y - cy0) <= hit:
            mode = "ne"
        elif abs(ev.x - cx0) <= hit and abs(ev.y - cy1) <= hit:
            mode = "sw"
        elif abs(ev.x - cx1) <= hit and abs(ev.y - cy1) <= hit:
            mode = "se"
        elif cx0 <= ev.x <= cx1 and cy0 <= ev.y <= cy1:
            mode = "move"
        crop_drag["mode"] = mode
        crop_drag["x0"] = ev.x
        crop_drag["y0"] = ev.y
        crop_drag["init"] = (state["crop_x"], state["crop_y"], state["crop_w"], state["crop_h"])

    def on_prev_drag(ev) -> None:
        info = state["info"]
        mode = crop_drag["mode"]
        if not info or not mode or state["view_mode"] != "crop":
            return
        ox, oy, rw, rh = state["src_rect"]
        dx = (ev.x - crop_drag["x0"]) / max(1.0, float(rw))
        dy = (ev.y - crop_drag["y0"]) / max(1.0, float(rh))
        ix, iy, iw, ih = crop_drag["init"]
        lock = bool(var_lock_32.get())

        if mode == "move":
            nx = max(0.0, min(1.0 - iw, ix + dx))
            ny = max(0.0, min(1.0 - ih, iy + dy))
            state["crop_x"], state["crop_y"] = round(nx, 5), round(ny, 5)
        else:
            # Corner resize anchored to opposite corner
            if mode == "se":
                nw, nh = iw + dx, ih + dy
                cx, cy, cw, ch = clamp_crop_box(ix, iy, nw, nh, info.width, info.height, lock_3_2=lock)
                if cx + cw > 1.0:
                    cw = 1.0 - cx
                cx, cy, cw, ch = clamp_crop_box(ix, iy, cw, ch, info.width, info.height, lock_3_2=lock)
            elif mode == "nw":
                ax, ay = ix + iw, iy + ih
                nw, nh = iw - dx, ih - dy
                _, _, cw, ch = clamp_crop_box(0.0, 0.0, nw, nh, info.width, info.height, lock_3_2=lock)
                cw = min(cw, ax)
                ch = min(ch, ay)
                _, _, cw, ch = clamp_crop_box(0.0, 0.0, cw, ch, info.width, info.height, lock_3_2=lock)
                cx, cy = max(0.0, ax - cw), max(0.0, ay - ch)
            elif mode == "ne":
                ay = iy + ih
                nw, nh = iw + dx, ih - dy
                _, _, cw, ch = clamp_crop_box(ix, 0.0, nw, nh, info.width, info.height, lock_3_2=lock)
                cw = min(cw, 1.0 - ix)
                ch = min(ch, ay)
                _, _, cw, ch = clamp_crop_box(ix, 0.0, cw, ch, info.width, info.height, lock_3_2=lock)
                cx, cy = ix, max(0.0, ay - ch)
            else:  # "sw"
                ax = ix + iw
                nw, nh = iw - dx, ih + dy
                _, _, cw, ch = clamp_crop_box(0.0, iy, nw, nh, info.width, info.height, lock_3_2=lock)
                cw = min(cw, ax)
                ch = min(ch, 1.0 - iy)
                _, _, cw, ch = clamp_crop_box(0.0, iy, cw, ch, info.width, info.height, lock_3_2=lock)
                cx, cy = max(0.0, ax - cw), iy
            state["crop_x"], state["crop_y"], state["crop_w"], state["crop_h"] = cx, cy, cw, ch

        refresh_canvas()

    def on_prev_release(_ev) -> None:
        crop_drag["mode"] = None

    prev_canvas.bind("<ButtonPress-1>", on_prev_press)
    prev_canvas.bind("<B1-Motion>", on_prev_drag)
    prev_canvas.bind("<ButtonRelease-1>", on_prev_release)

    def apply_preset_3_2_crop() -> None:
        info = state["info"]
        if not info:
            return
        var_lock_32.set(True)
        var_fit.set("contain")
        state["crop_x"], state["crop_y"], state["crop_w"], state["crop_h"] = compute_centered_3_2_crop(info.width, info.height)
        refresh_canvas()

    def apply_preset_full_frame() -> None:
        info = state["info"]
        if not info:
            return
        var_lock_32.set(False)
        var_fit.set("contain")
        state["crop_x"], state["crop_y"], state["crop_w"], state["crop_h"] = (0.0, 0.0, 1.0, 1.0)
        refresh_canvas()

    def on_lock_toggle() -> None:
        info = state["info"]
        if not info or not var_lock_32.get():
            return
        cx, cy, cw, ch = clamp_crop_box(
            state["crop_x"], state["crop_y"], state["crop_w"], state["crop_h"],
            info.width, info.height, lock_3_2=True,
        )
        state["crop_x"], state["crop_y"], state["crop_w"], state["crop_h"] = cx, cy, cw, ch
        refresh_canvas()

    # ---- Timeline Handling ----
    drag_mode = {"kind": None, "grab_off": 0.0}

    def tl_metrics() -> tuple[float, float, float]:
        w = max(120, tl_canvas.winfo_width())
        pad = 14.0
        span = max(10.0, w - 2.0 * pad)
        info = state["info"]
        dur = info.duration_s if info else MAX_CLIP_SECONDS
        return pad, span, max(MIN_CLIP_SECONDS, dur)

    def t_to_x(t: float) -> float:
        pad, span, dur = tl_metrics()
        return pad + (max(0.0, min(dur, t)) / dur) * span

    def x_to_t(x: float) -> float:
        pad, span, dur = tl_metrics()
        return max(0.0, min(dur, ((x - pad) / span) * dur))

    def draw_timeline() -> None:
        tl_canvas.delete("all")
        w = max(120, tl_canvas.winfo_width())
        pad, span, dur = tl_metrics()
        y0, y1 = 18, TL_H - 18
        tl_canvas.create_rectangle(pad, y0, pad + span, y1, fill="#121521", outline=BORDER)

        step = 1.0 if dur <= 12 else (5.0 if dur <= 60 else (15.0 if dur <= 180 else 60.0))
        t_tick = 0.0
        while t_tick <= dur + 0.001:
            tx = t_to_x(t_tick)
            tl_canvas.create_line(tx, y1, tx, y1 + 4, fill=MUTED)
            tl_canvas.create_text(tx, TL_H - 7, text=f"{t_tick:.0f}s", fill=MUTED, font=(UI_FONT, 7))
            t_tick += step

        xs = t_to_x(state["start_s"])
        xe = t_to_x(state["end_s"])
        tl_canvas.create_rectangle(xs, y0, xe, y1, fill="#134e5e", outline=ACCENT, width=2)
        tl_canvas.create_rectangle(xs - 5, y0 - 2, xs + 5, y1 + 2, fill=ACCENT, outline="#082f49")
        tl_canvas.create_rectangle(xe - 5, y0 - 2, xe + 5, y1 + 2, fill=ACCENT, outline="#082f49")

        xp = t_to_x(state["playhead_s"])
        tl_canvas.create_line(xp, y0 - 6, xp, y1 + 4, fill=WARN, width=2, tags="playhead_line")
        tl_canvas.create_polygon(xp - 5, y0 - 8, xp + 5, y0 - 8, xp, y0 - 2, fill=WARN, tags="playhead_tri")

        clip_len = max(0.0, state["end_s"] - state["start_s"])
        tl_canvas.create_text(pad, 9, anchor="w", text=f"In: {state['start_s']:.2f}s   Out: {state['end_s']:.2f}s", fill=FG, font=(UI_FONT, 8))
        tl_canvas.create_text(w - pad, 9, anchor="e", text=f"Clip: {clip_len:.2f}s / {MAX_CLIP_SECONDS:.1f}s max", fill=GOOD, font=(UI_FONT, 8, "bold"))

    def move_timeline_playhead(time_s: float) -> None:
        """Move only the playhead indicator during preview playback (<0.05ms vs full canvas rebuild)."""
        state["playhead_s"] = time_s
        y0, y1 = 18, TL_H - 18
        xp = t_to_x(time_s)
        if tl_canvas.find_withtag("playhead_line"):
            tl_canvas.coords("playhead_line", xp, y0 - 6, xp, y1 + 4)
            tl_canvas.coords("playhead_tri", xp - 5, y0 - 8, xp + 5, y0 - 8, xp, y0 - 2)
        else:
            draw_timeline()

    def update_estimate() -> None:
        info = state["info"]
        if not info:
            var_est.set("360×240 ARGB1555 • Max 5.0s • 30 fps max")
            return
        cfg = current_settings()
        dur = max(MIN_CLIP_SECONDS, cfg.end_s - cfg.start_s)
        eff_fps = choose_effective_fps(info, cfg.fps)
        fps_disp = int(round(eff_fps))
        nf = 1 if (info.kind == "image" and cfg.fade_in_s <= 0.01 and cfg.fade_out_s <= 0.01) else min(MAX_HW_FRAMES, max(1, int(round(dur * eff_fps))))
        has_a = cfg.include_audio and (cfg.audio_override is not None or info.has_audio)
        ch = 2 if cfg.stereo else 1
        a_kb = (dur * cfg.audio_rate * 2 * ch) / 1024.0 if has_a else 0.0
        est_mb = (nf * 85.0 + a_kb) / 1024.0
        a_txt = f"PCM1 ~{a_kb:.0f} KB" if has_a else "Silent"
        native_tag = " native" if (info.kind == "video" and eff_fps < cfg.fps - 0.25) else ""
        var_est.set(f"{nf} frames ({dur:.2f}s @ {fps_disp} fps{native_tag}) • {a_txt} • ~{est_mb:.1f} MB .gbs")

    def sync_trim_vars() -> None:
        var_start.set(f"{state['start_s']:.2f}")
        var_len.set(f"{max(0.0, state['end_s'] - state['start_s']):.2f}")
        draw_timeline()
        update_estimate()

    def schedule_scrub_grab(time_s: float) -> None:
        if state["scrub_job"] is not None:
            root.after_cancel(state["scrub_job"])

        def _do():
            state["scrub_job"] = None
            info = state["info"]
            if not info:
                return
            try:
                state["raw_frame"] = grab_single_frame(info, time_s)
                refresh_canvas()
            except Exception as exc:
                var_status.set(f"Preview frame warning: {exc}")

        state["scrub_job"] = root.after(45, _do)

    def on_tl_press(ev) -> None:
        if not state["info"]:
            return
        stop_preview_playback()
        xs = t_to_x(state["start_s"])
        xe = t_to_x(state["end_s"])
        if abs(ev.x - xs) <= 10:
            drag_mode["kind"] = "start"
        elif abs(ev.x - xe) <= 10:
            drag_mode["kind"] = "end"
        elif xs < ev.x < xe:
            drag_mode["kind"] = "window"
            drag_mode["grab_off"] = x_to_t(ev.x) - state["start_s"]
        else:
            t = x_to_t(ev.x)
            span = max(MIN_CLIP_SECONDS, state["end_s"] - state["start_s"])
            s, e = clamp_trim_window(t - span / 2.0, t + span / 2.0, state["info"].duration_s, anchor="window")
            state["start_s"], state["end_s"], state["playhead_s"] = s, e, s
            drag_mode["kind"] = "window"
            drag_mode["grab_off"] = x_to_t(ev.x) - s
            sync_trim_vars()
            schedule_scrub_grab(s)

    def on_tl_drag(ev) -> None:
        info = state["info"]
        if not info or not drag_mode["kind"]:
            return
        t = x_to_t(ev.x)
        if drag_mode["kind"] == "start":
            s, e = clamp_trim_window(t, state["end_s"], info.duration_s, anchor="start")
            state["start_s"], state["end_s"], state["playhead_s"] = s, e, s
            sync_trim_vars()
            schedule_scrub_grab(s)
        elif drag_mode["kind"] == "end":
            s, e = clamp_trim_window(state["start_s"], t, info.duration_s, anchor="end")
            state["start_s"], state["end_s"], state["playhead_s"] = s, e, max(s, e - 0.02)
            sync_trim_vars()
            schedule_scrub_grab(state["playhead_s"])
        elif drag_mode["kind"] == "window":
            span = max(MIN_CLIP_SECONDS, state["end_s"] - state["start_s"])
            new_s = t - drag_mode["grab_off"]
            s, e = clamp_trim_window(new_s, new_s + span, info.duration_s, anchor="window")
            state["start_s"], state["end_s"], state["playhead_s"] = s, e, s
            sync_trim_vars()
            schedule_scrub_grab(s)

    tl_canvas.bind("<ButtonPress-1>", on_tl_press)
    tl_canvas.bind("<B1-Motion>", on_tl_drag)
    tl_canvas.bind("<ButtonRelease-1>", lambda _e: drag_mode.update(kind=None))
    tl_canvas.bind("<Configure>", lambda _e: draw_timeline())

    def apply_numeric_trim(_ev=None) -> None:
        info = state["info"]
        if not info:
            return
        try:
            s_in = float(var_start.get())
            l_in = float(var_len.get())
        except ValueError:
            sync_trim_vars()
            return
        l_in = max(MIN_CLIP_SECONDS, min(MAX_CLIP_SECONDS, l_in))
        s, e = clamp_trim_window(s_in, s_in + l_in, info.duration_s, anchor="start")
        state["start_s"], state["end_s"], state["playhead_s"] = s, e, s
        sync_trim_vars()
        schedule_scrub_grab(s)

    ent_start.bind("<Return>", apply_numeric_trim)
    ent_start.bind("<FocusOut>", apply_numeric_trim)
    ent_len.bind("<Return>", apply_numeric_trim)
    ent_len.bind("<FocusOut>", apply_numeric_trim)

    # ---- Exact Hardware Preview Playback ----
    def _set_win_timer_hi(enable: bool) -> None:
        if sys.platform != "win32":
            return
        try:
            if enable and not state["win_timer_hi"]:
                ctypes.windll.winmm.timeBeginPeriod(1)
                state["win_timer_hi"] = True
            elif not enable and state["win_timer_hi"]:
                ctypes.windll.winmm.timeEndPeriod(1)
                state["win_timer_hi"] = False
        except Exception:
            pass

    def stop_preview_playback() -> None:
        state["playing"] = False
        _set_win_timer_hi(False)
        audio_player.stop()
        if state["play_after_id"] is not None:
            try:
                root.after_cancel(state["play_after_id"])
            except Exception:
                pass
            state["play_after_id"] = None
        if state["play_tmpdir"] is not None:
            try:
                state["play_tmpdir"].cleanup()
            except Exception:
                pass
            state["play_tmpdir"] = None
        btn_play.configure(text="▶  Play Game Bub Preview")

    def toggle_preview_playback() -> None:
        if state["playing"]:
            stop_preview_playback()
            refresh_canvas()
            return
        info = state["info"]
        if not info or state["exporting"]:
            return
        apply_numeric_trim()
        cfg = current_settings()
        eff_fps = choose_effective_fps(info, cfg.fps)
        fps_disp = int(round(eff_fps))
        # Switch visually to Final Preview so user sees the exact 360x240 Game Bub output!
        set_view_mode("final")
        btn_play.configure(text="Rendering preview...")
        prog["value"] = 0
        var_status.set("Rendering exact 360×240 ARGB1555 + PCM1 preview...")
        root.update_idletasks()
        target_pw, target_ph = state["prev_w"], state["prev_h"]

        def on_prev_prog(frac: float, msg: str) -> None:
            root.after(0, lambda: (prog.configure(value=int(frac * 100)), var_status.set(msg)))

        def worker():
            td = tempfile.TemporaryDirectory(prefix="gemos_prev_")
            try:
                frames, pcm_b, aflags = render_clip_exact(info, cfg, Path(td.name), progress_cb=on_prev_prog)
                # Pre-scale frames on background thread so Tk playback has minimal main-thread latency
                scaled_frames = [
                    (rgb_im.resize((target_pw, target_ph), Image.Resampling.NEAREST), hold_ms)
                    for (rgb_im, hold_ms) in frames
                ]
                play_wav: Path | None = None
                if pcm_b and (aflags & 1):
                    play_wav = Path(td.name) / "preview_pcm1.wav"
                    with wave.open(str(play_wav), "wb") as wf:
                        wf.setnchannels(2 if (aflags & 2) else 1)
                        wf.setsampwidth(2)
                        wf.setframerate(CODE_TO_RATE.get((aflags >> 2) & 3, 24000))
                        wf.writeframes(pcm_b)

                def start_ui():
                    if not scaled_frames:
                        td.cleanup()
                        stop_preview_playback()
                        return
                    prog["value"] = 100
                    state["play_tmpdir"] = td
                    state["playing"] = True
                    _set_win_timer_hi(True)
                    btn_play.configure(text="■  Stop Preview")
                    cum_ms = []
                    acc = 0
                    for _, h in scaled_frames:
                        acc += h
                        cum_ms.append(acc)
                    total_ms = cum_ms[-1] if cum_ms else 0
                    var_status.set(
                        f"Playing exact Game Bub output ({len(scaled_frames)}f @ {fps_disp}fps, {total_ms / 1000.0:.2f}s exact)..."
                    )

                    # Reuse ONE canvas image item + in-place PhotoImage.paste() (10x faster, zero flicker!)
                    first_im = scaled_frames[0][0]
                    if first_im.size != (state["prev_w"], state["prev_h"]):
                        first_im = first_im.resize((state["prev_w"], state["prev_h"]), Image.Resampling.NEAREST)
                    live_photo = [make_photo(first_im)]
                    live_size = [first_im.size]
                    state["preview_tk"] = live_photo[0]
                    prev_canvas.delete("all")
                    img_item = prev_canvas.create_image(0, 0, anchor="nw", image=live_photo[0])
                    fallback_photos = None if _ImageTk is not None else [make_photo(im) for im, _ in scaled_frames]

                    if play_wav:
                        if cfg.audio_delay_ms > 0:
                            root.after(cfg.audio_delay_ms, lambda: audio_player.play(play_wav) if state["playing"] else None)
                        else:
                            audio_player.play(play_wav)

                    t0 = time.monotonic()
                    last_drawn = [0]
                    last_tl_ms = [-100.0]

                    def tick():
                        if not state["playing"]:
                            return
                        elapsed_ms = (time.monotonic() - t0) * 1000.0
                        if elapsed_ms >= total_ms:
                            stop_preview_playback()
                            state["playhead_s"] = state["start_s"]
                            draw_timeline()
                            refresh_canvas()
                            var_status.set(f"Preview finished ({total_ms / 1000.0:.2f}s exact) — export when ready!")
                            return

                        idx = bisect.bisect_right(cum_ms, elapsed_ms)
                        if idx >= len(scaled_frames):
                            idx = len(scaled_frames) - 1
                        if idx != last_drawn[0]:
                            cur_sz = (state["prev_w"], state["prev_h"])
                            scaled_im, _ = scaled_frames[idx]
                            if _ImageTk is not None:
                                if scaled_im.size != cur_sz:
                                    scaled_im = scaled_im.resize(cur_sz, Image.Resampling.NEAREST)
                                if live_size[0] != cur_sz:
                                    live_photo[0] = make_photo(scaled_im)
                                    live_size[0] = cur_sz
                                    state["preview_tk"] = live_photo[0]
                                    prev_canvas.itemconfigure(img_item, image=live_photo[0])
                                else:
                                    live_photo[0].paste(scaled_im)
                            else:
                                ph = fallback_photos[idx] if (fallback_photos and scaled_im.size == cur_sz) else make_photo(
                                    scaled_im.resize(cur_sz, Image.Resampling.NEAREST)
                                )
                                state["preview_tk"] = ph
                                prev_canvas.itemconfigure(img_item, image=ph)
                            last_drawn[0] = idx

                        if elapsed_ms - last_tl_ms[0] >= 33.0:
                            move_timeline_playhead(min(state["end_s"], state["start_s"] + elapsed_ms / 1000.0))
                            last_tl_ms[0] = elapsed_ms

                        now_ms = (time.monotonic() - t0) * 1000.0
                        next_ms = cum_ms[idx] if idx < len(cum_ms) else total_ms
                        wait_ms = max(1, min(25, int(math.floor(next_ms - now_ms))))
                        state["play_after_id"] = root.after(wait_ms, tick)

                    tick()

                root.after(0, start_ui)
            except Exception as exc:
                td.cleanup()
                root.after(0, lambda: (stop_preview_playback(), prog.configure(value=0), var_status.set(f"Preview error: {exc}")))

        threading.Thread(target=worker, daemon=True).start()

    # ---- Media Loading & File Dialogs ----
    def load_media(path: Path) -> None:
        stop_preview_playback()
        try:
            info = probe_media(path)
        except Exception as exc:
            messagebox.showerror("Cannot Open Media", str(exc))
            return

        state["info"] = info
        s, e = clamp_trim_window(0.0, min(info.duration_s, MAX_CLIP_SECONDS), info.duration_s, anchor="start")
        state["start_s"], state["end_s"], state["playhead_s"] = s, e, s
        # Auto-initialize crop box to centered 3:2 crop so 16:9/4:3 videos fill Game Bub's 360x240 screen cleanly!
        var_lock_32.set(True)
        var_fit.set("contain")
        state["crop_x"], state["crop_y"], state["crop_w"], state["crop_h"] = compute_centered_3_2_crop(info.width, info.height)

        if info.kind == "video":
            var_inc_audio.set(info.has_audio or state["audio_override"] is not None)
            if state["audio_override"] is None:
                var_audio_lbl.set("Source: Video audio" if info.has_audio else "Source: Video has no audio")
        elif state["audio_override"] is None:
            var_audio_lbl.set("Source: None (optional .wav/.mp3)")
            var_inc_audio.set(False)

        fps_meta = f" • {info.fps:.0f}fps" if info.kind in ("video", "gif") else ""
        var_meta.set(f"{path.name} • {info.width}×{info.height}{fps_meta} • {info.duration_s:.2f}s")
        sync_trim_vars()
        set_view_mode("crop")

        if info.duration_s > MAX_CLIP_SECONDS:
            var_status.set(f"Loaded {path.name} ({info.duration_s:.1f}s) — drag crop box & trim window (max {MAX_CLIP_SECONDS:.0f}s).")
        else:
            var_status.set(f"Loaded {path.name} — adjust crop or click Play Exact Game Bub Preview!")

        try:
            state["raw_frame"] = grab_single_frame(info, s)
            refresh_canvas()
        except Exception as exc:
            var_status.set(f"Loaded media, preview warning: {exc}")

    def browse_input_file() -> None:
        p = filedialog.askopenfilename(
            title="Open Video, GIF, or Image",
            filetypes=[
                ("Videos & Images", "*.mp4 *.avi *.mkv *.mov *.webm *.m4v *.flv *.wmv *.mpg *.mpeg *.gif *.png *.jpg *.jpeg *.bmp *.webp"),
                ("Videos", "*.mp4 *.avi *.mkv *.mov *.webm *.m4v *.flv *.wmv *.mpg *.mpeg"),
                ("Images & GIFs", "*.gif *.png *.jpg *.jpeg *.bmp *.webp"),
                ("All Files", "*.*"),
            ],
        )
        if p:
            load_media(Path(p))

    def browse_input_folder() -> None:
        p = filedialog.askdirectory(title="Select Folder of PNG Frames")
        if p:
            load_media(Path(p))

    def browse_audio_file() -> None:
        p = filedialog.askopenfilename(
            title="Choose Replacement Audio Track",
            filetypes=[
                ("Audio Files", "*.wav *.mp3 *.m4a *.ogg *.flac *.aac *.opus"),
                ("WAV Files", "*.wav"),
                ("All Files", "*.*"),
            ],
        )
        if p:
            ap = Path(p)
            state["audio_override"] = ap
            var_inc_audio.set(True)
            var_audio_lbl.set(f"Custom: {ap.name[:24]}")
            update_estimate()

    def clear_audio_override() -> None:
        state["audio_override"] = None
        info = state["info"]
        if info and info.kind == "video":
            var_audio_lbl.set("Source: Video audio" if info.has_audio else "Source: Video has no audio")
            var_inc_audio.set(info.has_audio)
        else:
            var_audio_lbl.set("Source: None (optional .wav/.mp3)")
            var_inc_audio.set(False)
        update_estimate()

    def start_export_gbs() -> None:
        info = state["info"]
        if not info:
            messagebox.showinfo("No Media", "Open a video, GIF, or image first.")
            return
        if state["exporting"]:
            return
        stop_preview_playback()
        apply_numeric_trim()
        cfg = current_settings()

        init_dir = detect_default_bootscreens_dir()
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", info.path.stem).strip("_").lower() or "my_boot"
        out = filedialog.asksaveasfilename(
            title="Export GEM OS Boot Screen (.gbs)",
            initialdir=str(init_dir),
            initialfile=f"{stem}.gbs",
            defaultextension=".gbs",
            filetypes=[("GEM OS Boot Screen (*.gbs)", "*.gbs")],
        )
        if not out:
            return
        out_path = Path(out)
        state["exporting"] = True
        btn_export.configure(state="disabled", text="Exporting...")
        prog["value"] = 0

        def on_prog(frac: float, msg: str):
            root.after(0, lambda: (prog.configure(value=int(frac * 100)), var_status.set(msg)))

        def worker():
            try:
                res = export_gbs(info, cfg, out_path, progress_cb=on_prog)
                verify_gbs_file(res.output_path)

                def done_ok():
                    state["exporting"] = False
                    btn_export.configure(state="normal", text="Export .gbs Boot Screen...")
                    prog["value"] = 100
                    size_mb = res.file_size / (1024.0 * 1024.0)
                    a_txt = f"{res.audio_bytes / 1024.0:.1f} KB PCM1" if res.audio_bytes else "Silent"
                    var_status.set(f"Exported {res.output_path.name} ({size_mb:.2f} MB, {res.frame_count} frames, {a_txt})")
                    messagebox.showinfo(
                        "Boot Screen Ready!",
                        f"Saved: {res.output_path}\n\n"
                        f"Frames: {res.frame_count} ({res.duration_s:.2f}s @ {res.fps} fps)\n"
                        f"Audio: {a_txt}\n"
                        f"Size: {size_mb:.2f} MB (RLE16 compressed, no metadata)\n\n"
                        "Copy this .gbs file into /bootscreens/ at the root of your Game Bub SD card.\n"
                        "GEM OS names it from your filename (without .gbs) under\n"
                        "Settings › Display & Audio › Boot Screen...",
                    )

                root.after(0, done_ok)
            except Exception as exc:
                def done_err():
                    state["exporting"] = False
                    btn_export.configure(state="normal", text="Export .gbs Boot Screen...")
                    prog["value"] = 0
                    var_status.set(f"Export failed: {exc}")
                    messagebox.showerror("Export Failed", str(exc))

                root.after(0, done_err)

        threading.Thread(target=worker, daemon=True).start()

    if has_dnd and DND_FILES is not None:
        def on_drop(event):
            raw = event.data.strip()
            p_str = raw[1 : raw.index("}")] if (raw.startswith("{") and "}" in raw) else raw.split()[0]
            p = Path(p_str)
            if p.exists():
                if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
                    state["audio_override"] = p
                    var_inc_audio.set(True)
                    var_audio_lbl.set(f"Custom: {p.name[:24]}")
                    update_estimate()
                    var_status.set(f"Attached custom audio: {p.name}")
                else:
                    load_media(p)

        for target in (root, prev_canvas):
            try:
                target.drop_target_register(DND_FILES)
                target.dnd_bind("<<Drop>>", on_drop)
            except Exception:
                pass

    draw_empty_canvas()

    # Measure true natural widget sizes under the OS's real fonts & DPI, then fit & center cleanly!
    root.update_idletasks()
    right_req_w = max(340, right_col.winfo_reqwidth() + 4)
    right_req_h = right_col.winfo_reqheight()
    right_canvas.configure(width=right_req_w, height=min(right_req_h, int(scr_h * 0.72)))
    root.update_idletasks()

    max_w = max(820, int(scr_w * 0.94))
    max_h = max(560, int(scr_h * 0.90))
    req_w = root.winfo_reqwidth()
    req_h = root.winfo_reqheight()

    # If the natural layout exceeds a smaller/scaled display, scale down the initial preview holder first
    if req_w > max_w or req_h > max_h:
        over_w = max(0, req_w - max_w)
        over_h = max(0, req_h - max_h)
        target_pw = max(300, state["prev_w"] - over_w - 16)
        target_ph = max(200, state["prev_h"] - over_h - 16)
        fit_ph = min(target_ph, int(target_pw * 2 // 3))
        fit_pw = min(target_pw, int(round(fit_ph * 1.5)))
        state["prev_w"], state["prev_h"] = max(240, fit_pw), max(160, fit_ph)
        prev_holder.configure(width=state["prev_w"] + 18, height=state["prev_h"] + 18)
        prev_canvas.configure(width=state["prev_w"], height=state["prev_h"])
        draw_empty_canvas()
        root.update_idletasks()
        req_w = root.winfo_reqwidth()
        req_h = root.winfo_reqheight()

    win_w = min(max_w, req_w + 18)
    win_h = min(max_h, req_h + 14)
    pos_x = max(0, (scr_w - win_w) // 2)
    pos_y = max(0, (scr_h - win_h) // 2)
    root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
    root.minsize(min(win_w, 820), min(win_h, 520))
    root.deiconify()
    root.lift()

    def _on_close() -> None:
        stop_preview_playback()
        try:
            root.quit()
        finally:
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", _on_close)
    if initial_file is not None and initial_file.exists():
        root.after(120, lambda: load_media(initial_file))

    def _disclaimer_marker_path() -> Path:
        if sys.platform == "win32":
            base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
            return base / "GemOS-BootCreator" / "disclaimer_v1_seen"
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / "GemOS-BootCreator" / "disclaimer_v1_seen"
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg) if xdg else (Path.home() / ".config")
        return base / "gemos-bootcreator" / "disclaimer_v1_seen"

    def _show_first_run_disclaimer() -> None:
        marker = _disclaimer_marker_path()
        try:
            if marker.exists():
                return
        except Exception:
            pass
        messagebox.showinfo(
            "GEM OS Boot Screen Creator — Notice",
            "Welcome to GEM OS Boot Screen Creator!\n\n"
            "This tool is still being actively tested. Please use\n"
            "'Play Game Bub Preview' to verify your crop, trim, and\n"
            "audio before exporting, and report any issues on GitHub.\n\n"
            "Drop exported .gbs files into /bootscreens/ at the root\n"
            "of your Game Bub SD card (GEM OS names them from the\n"
            "filename automatically).\n\n"
            "(This notice will only be shown once.)",
            parent=root,
        )
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(f"seen={__version__}\n", encoding="utf-8")
        except Exception:
            pass

    if not smoke_test:
        root.after(220, _show_first_run_disclaimer)

    smoke_rc = [0]
    if smoke_test:
        def _finish_smoke() -> None:
            try:
                test_im = Image.new("RGB", (SCREEN_W, SCREEN_H), (34, 211, 238))
                render_final_rgb_to_canvas(test_im)
                root.update_idletasks()
                root.update()
                aw, ah = root.winfo_width(), root.winfo_height()
                rw, rh = root.winfo_reqwidth(), root.winfo_reqheight()
                print(
                    f"GUI smoke test OK: version={__version__}, win={aw}x{ah}, req={rw}x{rh}, "
                    f"prev={state['prev_w']}x{state['prev_h']}, "
                    f"imagetk={_ImageTk is not None}, dnd={has_dnd}, ffmpeg={find_ffmpeg() is not None}",
                    flush=True,
                )
                if aw < rw - 4 or ah < rh - 4:
                    raise RuntimeError(f"Window {aw}x{ah} smaller than required {rw}x{rh}")
            except Exception as exc:
                smoke_rc[0] = 1
                print(f"GUI smoke test FAILED: {exc}", file=sys.stderr, flush=True)
            finally:
                try:
                    root.quit()
                finally:
                    root.destroy()

        root.after(180, _finish_smoke)

    root.mainloop()
    return smoke_rc[0]


# ============================================================================
# CLI Entry Point
# ============================================================================
def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=f"GEM OS Boot Screen Creator v{__version__} — Visual Crop/Trim Editor & Video-to-GBS Converter"
    )
    ap.add_argument("file", nargs="?", type=Path, default=None, help="Optional media file to open directly in the visual editor")
    ap.add_argument("--version", action="version", version=f"GemOS-BootCreator {__version__}")
    ap.add_argument("--smoke-test-gui", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--cli", action="store_true", help="Run headless CLI conversion instead of launching the GUI")
    ap.add_argument("--input", "-i", type=Path, default=None, help="Input video/GIF/PNG/folder (CLI mode)")
    ap.add_argument("--output", "-o", type=Path, default=None, help="Output .gbs file path (CLI mode)")
    ap.add_argument("--audio", "-a", type=Path, default=None, help="Optional audio override (.wav/.mp3/.m4a/.ogg)")
    ap.add_argument("--no-audio", action="store_true", help="Export silent .gbs (drop audio track)")
    ap.add_argument("--start", type=float, default=0.0, help="Trim start time in seconds (default: 0.0)")
    ap.add_argument("--duration", type=float, default=MAX_CLIP_SECONDS, help=f"Clip length in seconds (capped at {MAX_CLIP_SECONDS:.1f}s)")
    ap.add_argument("--fps", type=int, default=MAX_HW_FPS, help=f"Max output FPS (1..{MAX_HW_FPS}, default: {MAX_HW_FPS})")
    ap.add_argument("--fit", choices=["contain", "cover", "stretch"], default="contain", help="Screen fit mode")
    ap.add_argument("--crop", type=str, default=None, help="Optional normalized crop box x,y,w,h (e.g. 0.125,0,0.75,1)")
    ap.add_argument("--bg", type=str, default="000000", help="Letterbox background RRGGBB hex")
    ap.add_argument("--fade-in", type=float, default=0.15, help="Fade-in seconds (default: 0.15)")
    ap.add_argument("--fade-out", type=float, default=0.25, help="Fade-out seconds (default: 0.25)")
    ap.add_argument("--audio-rate", type=int, choices=list(VALID_AUDIO_RATES), default=24000, help="Audio PCM rate Hz")
    ap.add_argument("--stereo", action="store_true", help="Export stereo audio (default: mono)")
    ap.add_argument("--audio-delay-ms", type=int, default=0, help="Audio start delay in milliseconds")
    ap.add_argument("--no-normalize", action="store_true", help="Disable automatic audio volume normalization")
    ap.add_argument("--title", type=str, default="", help="Display name in GemOS picker (<=31 ASCII chars)")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)

    if args.cli or (args.input is not None and args.output is not None):
        inp = args.input or args.file
        if inp is None or args.output is None:
            ap.error("--cli requires --input (-i) and --output (-o)")
        if Image is None:
            raise SystemExit("Pillow is required: pip install pillow")
        info = probe_media(inp)
        dur = max(MIN_CLIP_SECONDS, min(MAX_CLIP_SECONDS, float(args.duration)))
        s, e = clamp_trim_window(args.start, args.start + dur, info.duration_s, max_len_s=MAX_CLIP_SECONDS)
        cx, cy, cw, ch = (0.0, 0.0, 1.0, 1.0)
        if args.crop:
            parts = [float(p.strip()) for p in args.crop.split(",")]
            if len(parts) != 4:
                ap.error("--crop must be x,y,w,h (4 floats in 0..1)")
            cx, cy, cw, ch = clamp_crop_box(parts[0], parts[1], parts[2], parts[3], info.width, info.height, lock_3_2=False)
        elif args.fit == "cover":
            cx, cy, cw, ch = compute_centered_3_2_crop(info.width, info.height)

        cfg = ExportSettings(
            start_s=s,
            end_s=e,
            fps=args.fps,
            fit=args.fit,
            crop_x=cx,
            crop_y=cy,
            crop_w=cw,
            crop_h=ch,
            bg_hex=args.bg,
            fade_in_s=args.fade_in,
            fade_out_s=args.fade_out,
            include_audio=not args.no_audio,
            audio_override=args.audio,
            audio_rate=args.audio_rate,
            stereo=args.stereo,
            audio_delay_ms=args.audio_delay_ms,
            normalize_audio=not args.no_normalize,
            title=args.title,
        )
        res = export_gbs(info, cfg, args.output)
        verify_gbs_file(res.output_path)
        print(
            f"Exported {res.output_path} ({res.file_size:,} B): "
            f"{res.frame_count} frames ({res.duration_s:.2f}s @ {res.fps} fps), "
            f"audio={res.audio_bytes:,} B, title='{res.title}'"
        )
        return 0

    return run_gui(initial_file=args.file or args.input, smoke_test=args.smoke_test_gui)


if __name__ == "__main__":
    raise SystemExit(main())
