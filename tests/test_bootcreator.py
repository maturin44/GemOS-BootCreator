#!/usr/bin/env python3
"""Unit and end-to-end conversion tests for GemOS-BootCreator."""

from __future__ import annotations

import importlib.util
import math
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

from PIL import Image, ImageDraw

_SCRIPT = Path(__file__).resolve().parent.parent / "gemos-bootcreator.py"
_SPEC = importlib.util.spec_from_file_location("gemos_bootcreator", _SCRIPT)
assert _SPEC and _SPEC.loader
bc = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = bc
_SPEC.loader.exec_module(bc)


def _make_test_wav(path: Path, sr: int = 44100, channels: int = 2, dur_s: float = 1.0, freq: float = 440.0) -> None:
    n_frames = int(sr * dur_s)
    samples = []
    for i in range(n_frames):
        s = int(round(16000 * math.sin(2.0 * math.pi * freq * i / sr)))
        for _ in range(channels):
            samples.append(s)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))


class TestBootCreatorCore(unittest.TestCase):
    def test_clamp_trim_window_enforces_5s_cap(self):
        # 120-second video: dragging end to 80s caps start to 75s (5.0s max)
        s, e = bc.clamp_trim_window(0.0, 80.0, 120.0, anchor="end")
        self.assertAlmostEqual(e - s, 5.0, places=3)
        self.assertAlmostEqual(s, 75.0, places=3)
        self.assertAlmostEqual(e, 80.0, places=3)

        # Dragging start to 10s with end at 40s clamps end to 15s
        s, e = bc.clamp_trim_window(10.0, 40.0, 120.0, anchor="start")
        self.assertAlmostEqual(s, 10.0, places=3)
        self.assertAlmostEqual(e, 15.0, places=3)

        # Dragging window near end of video preserves span without exceeding total
        s, e = bc.clamp_trim_window(118.0, 122.0, 120.0, anchor="window")
        self.assertAlmostEqual(s, 116.0, places=3)
        self.assertAlmostEqual(e, 120.0, places=3)

        # Short 1.8s clip caps to 1.8s
        s, e = bc.clamp_trim_window(0.0, 5.0, 1.8, anchor="start")
        self.assertAlmostEqual(s, 0.0, places=3)
        self.assertAlmostEqual(e, 1.8, places=3)

    def test_rle16_round_trip(self):
        # Solid run + literal alternating pixels + mixed pattern
        solid = [bc.rgb888_to_argb1555(16, 128, 240)] * 500
        checker = [bc.rgb888_to_argb1555((i * 37) & 255, (i * 73) & 255, (i * 19) & 255) for i in range(300)]
        mixed = solid[:40] + checker[:55] + [0x8000] * 130 + checker[:17] + [0xFFFF] * 260
        for label, px in (("solid", solid), ("checker", checker), ("mixed", mixed)):
            enc = bc.rle16_encode(px)
            dec = bc.rle16_decode(enc, len(px))
            self.assertEqual(dec, px, f"RLE16 mismatch on {label}")

    def test_crop_box_3_2_aspect_and_framing(self):
        # 16:9 (1920x1080) centered 3:2 crop should be 1620x1080 (cx=0.07812, cw=0.84375)
        cx, cy, cw, ch = bc.compute_centered_3_2_crop(1920, 1080)
        self.assertAlmostEqual((cw * 1920) / (ch * 1080), 1.5, places=3)
        self.assertAlmostEqual(cy, 0.0, places=3)
        self.assertAlmostEqual(ch, 1.0, places=3)

        # 4:3 (640x480) centered 3:2 crop should crop top/bottom cleanly
        cx4, cy4, cw4, ch4 = bc.compute_centered_3_2_crop(640, 480)
        self.assertAlmostEqual((cw4 * 640) / (ch4 * 480), 1.5, places=3)
        self.assertAlmostEqual(cw4, 1.0, places=3)

        # Locking 3:2 on arbitrary drag keeps exact 1.5 pixel ratio and stays in bounds
        lx, ly, lw, lh = bc.clamp_crop_box(0.5, 0.5, 0.7, 0.2, 1280, 720, lock_3_2=True)
        self.assertAlmostEqual((lw * 1280) / (lh * 720), 1.5, places=2)
        self.assertLessEqual(lx + lw, 1.0001)
        self.assertLessEqual(ly + lh, 1.0001)

        # Custom crop extracts exact quadrant color
        src = Image.new("RGB", (640, 360), (16, 16, 16))
        ImageDraw.Draw(src).rectangle((320, 0, 640, 360), fill=(248, 32, 48))
        out = bc.crop_and_frame_image(src, crop_box=(0.5, 0.0, 0.5, 1.0), fit="cover", quantize_15bit=True)
        self.assertEqual(out.size, (bc.SCREEN_W, bc.SCREEN_H))
        r, g, b = out.getpixel((180, 120))
        self.assertGreater(r, 220)
        self.assertLess(g, 60)

        black = bc.crop_and_frame_image(src, fade_gain=0.0)
        self.assertEqual(black.getpixel((180, 120)), (0, 0, 0))

    def test_wav_conversion_resampling_normalize_and_mono(self):
        with tempfile.TemporaryDirectory() as td:
            wav_p = Path(td) / "quiet_stereo44.wav"
            _make_test_wav(wav_p, sr=44100, channels=2, dur_s=1.5)
            pcm, flags = bc.load_wav_to_pcm1(
                wav_p, target_rate=24000, stereo=False, fade_out=True, normalize=True, max_duration_s=1.0
            )
            self.assertEqual(flags & 1, 1)  # has_audio
            self.assertEqual(flags & 2, 0)  # mono
            self.assertEqual((flags >> 2) & 3, bc.RATE_TO_CODE[24000])
            self.assertEqual(len(pcm) % 4, 0)  # even number of mono 16-bit samples
            self.assertAlmostEqual(len(pcm) / (24000 * 2), 1.0, places=2)
            # Peak should be normalized cleanly near ~29,200 (-1 dBFS)
            samples = struct.unpack(f"<{len(pcm)//2}h", pcm)
            self.assertGreater(max(abs(s) for s in samples), 25000)

    def test_static_png_and_gif_export(self):
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            # 1. Static PNG + WAV
            png = tdir / "logo.png"
            im = Image.new("RGB", (720, 480), (15, 25, 60))
            ImageDraw.Draw(im).rectangle((100, 100, 620, 380), fill=(34, 211, 238))
            im.save(png)
            wav = tdir / "chime.wav"
            _make_test_wav(wav, sr=24000, channels=1, dur_s=1.2)

            info = bc.probe_media(png)
            self.assertEqual(info.kind, "image")
            out_gbs = tdir / "logo.gbs"
            res = bc.export_gbs(
                info,
                bc.ExportSettings(start_s=0.0, end_s=1.5, fps=20, audio_override=wav),
                out_gbs,
            )
            meta = bc.verify_gbs_file(res.output_path)
            self.assertEqual(meta["title"], "")
            self.assertTrue(meta["has_audio"])
            self.assertEqual(meta["audio_rate"], 24000)

            # 2. Animated GIF
            gif = tdir / "anim.gif"
            frames = [Image.new("RGB", (360, 240), (i * 25 % 255, 80, 160)) for i in range(10)]
            frames[0].save(gif, save_all=True, append_images=frames[1:], duration=60, loop=0)
            ginfo = bc.probe_media(gif)
            self.assertEqual(ginfo.kind, "gif")
            self.assertEqual(ginfo.frame_count, 10)
            gout = tdir / "anim.gbs"
            bc.export_gbs(ginfo, bc.ExportSettings(start_s=0.0, end_s=ginfo.duration_s, include_audio=False), gout)
            gmeta = bc.verify_gbs_file(gout)
            self.assertEqual(gmeta["frame_count"], 10)
            self.assertEqual(gmeta["title"], "")
            self.assertFalse(gmeta["has_audio"])

    def test_video_mp4_mkv_avi_end_to_end_and_5s_cap(self):
        ff = bc.find_ffmpeg()
        if not ff:
            self.skipTest("ffmpeg not installed in test environment")

        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            # Generate a 7-second MP4 with audio (to verify 5.0s cap!)
            mp4 = tdir / "long_clip.mp4"
            subprocess.run(
                [
                    ff, "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=7:size=640x360:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=523.25:duration=7:sample_rate=44100",
                    "-c:v", "mpeg4", "-q:v", "5", "-c:a", "pcm_s16le",
                    str(mp4),
                ],
                check=True,
            )
            info = bc.probe_media(mp4)
            self.assertEqual(info.kind, "video")
            self.assertEqual((info.width, info.height), (640, 360))
            self.assertGreater(info.duration_s, 6.5)
            self.assertTrue(info.has_audio)

            # Single-frame scrub grab
            thumb = bc.grab_single_frame(info, 2.5)
            self.assertEqual(thumb.size, (640, 360))

            # Export via CLI requesting 10s -> must be capped to <= 5.0s!
            out_gbs = tdir / "capped.gbs"
            rc = bc.main([
                "--cli", "-i", str(mp4), "-o", str(out_gbs),
                "--start", "1.0", "--duration", "10.0",
                "--fps", "20", "--fit", "cover",
            ])
            self.assertEqual(rc, 0)
            meta = bc.verify_gbs_file(out_gbs)
            self.assertLessEqual(meta["duration_s"], bc.MAX_CLIP_SECONDS + 0.15)
            self.assertTrue(meta["has_audio"])
            self.assertEqual(meta["title"], "")

            # Also verify MKV and AVI containers work seamlessly
            for ext in (".mkv", ".avi"):
                alt = tdir / f"sample{ext}"
                subprocess.run(
                    [
                        ff, "-y", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc=duration=1.2:size=320x240:rate=20",
                        "-c:v", "mpeg4", str(alt),
                    ],
                    check=True,
                )
                ainfo = bc.probe_media(alt)
                self.assertEqual(ainfo.kind, "video")
                aout = tdir / f"out_{ext[1:]}.gbs"
                bc.export_gbs(ainfo, bc.ExportSettings(start_s=0.0, end_s=1.2, fps=20, include_audio=False), aout)
                ameta = bc.verify_gbs_file(aout)
                self.assertGreaterEqual(ameta["frame_count"], 18)

    def test_exact_frame_holds_and_runtime_parity(self):
        for fps, dur_ms in ((30, 5000), (30, 3333), (24, 4125), (15, 2500)):
            n_frames = int(round((dur_ms / 1000.0) * fps))
            holds = bc.compute_frame_holds_ms(n_frames, dur_ms)
            self.assertEqual(len(holds), n_frames)
            self.assertEqual(sum(holds), dur_ms)
            self.assertTrue(all(h >= 1 for h in holds))

    def test_hardware_fps_cap_native_matching_and_dedup(self):
        # 60fps source caps cleanly to MAX_HW_FPS (30)
        info60 = bc.MediaInfo(Path("v.mp4"), "video", 1920, 1080, 10.0, 60.0, 600)
        self.assertAlmostEqual(bc.choose_effective_fps(info60, 60), 30.0, places=2)
        self.assertAlmostEqual(bc.choose_effective_fps(info60, 30), 30.0, places=2)
        self.assertAlmostEqual(bc.choose_effective_fps(info60, 24), 24.0, places=2)

        # 24fps source under 30fps cap keeps native 24fps (zero 24->30 judder)
        info24 = bc.MediaInfo(Path("film.mp4"), "video", 1920, 1080, 10.0, 23.976, 240)
        self.assertAlmostEqual(bc.choose_effective_fps(info24, 30), 23.976, places=3)

        # 30fps source under 30fps cap keeps exact 30fps
        info30 = bc.MediaInfo(Path("moon.webm"), "video", 3840, 2160, 120.0, 30.0, 3600)
        self.assertAlmostEqual(bc.choose_effective_fps(info30, 30), 30.0, places=2)

        # Consecutive identical frames collapse while preserving exact total duration
        im_a = Image.new("RGB", (16, 16), (10, 20, 30))
        im_b = Image.new("RGB", (16, 16), (200, 100, 50))
        dedup = bc.deduplicate_frames([(im_a, 33), (im_a, 33), (im_b, 34), (im_a, 33)])
        self.assertEqual(len(dedup), 3)
        self.assertEqual([h for _, h in dedup], [66, 34, 33])
        self.assertEqual(sum(h for _, h in dedup), 133)


if __name__ == "__main__":
    unittest.main()
