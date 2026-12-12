# SPDX-License-Identifier: MIT
"""
Unit tests for compositor.py + audio_gen_providers.py (catalog shape).

The compositor tests are fully OFFLINE: they synthesize a short SILENT test
video and two short audio tones with ffmpeg, run them through compose() /
mux_audio() / concat_videos(), then use ffprobe to PROVE the composited output
is a valid mp4 that now carries a real audio stream (and that leveling/placement
took effect). No fal / network calls are made here.

Run:
    python3 -m pytest test_audio_compositor.py -v
    # or plain:
    python3 test_audio_compositor.py
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import compositor
import audio_gen_providers as agp

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, timeout=120, text=True)


def _make_silent_video(path: Path, seconds: int = 4):
    """A test-pattern video with NO audio stream (the 'silent clip' case)."""
    _run([FFMPEG, "-y", "-f", "lavfi", "-i",
          f"testsrc=size=320x240:rate=15:duration={seconds}",
          "-pix_fmt", "yuv420p", str(path)])


def _make_tone(path: Path, freq: int, seconds: float):
    """A mono/stereo sine tone wav at a given frequency."""
    _run([FFMPEG, "-y", "-f", "lavfi", "-i",
          f"sine=frequency={freq}:duration={seconds}",
          "-ac", "2", str(path)])


def _mean_volume_db(path: Path):
    """Parse ffmpeg volumedetect mean_volume (dB). Returns float or None (silence)."""
    out = _run([FFMPEG, "-i", str(path), "-af", "volumedetect", "-f", "null", "-"])
    for line in (out.stderr or "").splitlines():
        if "mean_volume:" in line:
            try:
                return float(line.split("mean_volume:")[1].split("dB")[0].strip())
            except (ValueError, IndexError):
                return None
    return None


@unittest.skipUnless(shutil.which(FFMPEG), "ffmpeg not installed (CI runners lack it)")
class CompositorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        d = Path(cls._tmp.name)
        cls.base = d / "base_silent.mp4"
        cls.music = d / "music_tone.wav"
        cls.sfx = d / "sfx_tone.wav"
        _make_silent_video(cls.base, seconds=4)
        _make_tone(cls.music, freq=220, seconds=2.0)   # short -> must loop to cover 4s
        _make_tone(cls.sfx, freq=880, seconds=0.5)
        cls.d = d

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    # ---- fixtures sane ----
    def test_base_video_is_silent(self):
        self.assertTrue(compositor.probe_streams(self.base)["has_video"])
        self.assertFalse(compositor.has_audio_stream(self.base),
                         "test base video should start with NO audio")

    # ---- core mix: music bed (loop) + placed sfx ----
    def test_compose_mix_produces_audio_stream(self):
        out = self.d / "mixed.mp4"
        compositor.compose(
            self.base,
            [
                {"type": "music", "path": str(self.music), "start": 0.0,
                 "volume": 0.25, "loop": True},
                {"type": "sfx", "path": str(self.sfx), "start": 2.5, "volume": 0.9},
            ],
            out,
        )
        self.assertTrue(out.is_file())
        info = compositor.probe_streams(out)
        self.assertTrue(info["has_video"], "output lost its video")
        self.assertTrue(info["has_audio"], "compose() did not add an audio stream")
        # duration clamps to the 4s base (music loop is trimmed by -t)
        self.assertAlmostEqual(info["duration"], 4.0, delta=0.6)
        # audio is real, not digital silence
        mv = _mean_volume_db(out)
        self.assertIsNotNone(mv)
        self.assertGreater(mv, -90.0, "mixed audio is effectively silent")

    # ---- leveling: a louder mix should measure louder ----
    def test_leveling_volume_takes_effect(self):
        quiet = self.d / "quiet.mp4"
        loud = self.d / "loud.mp4"
        compositor.compose(self.base,
                           [{"type": "music", "path": str(self.music),
                             "volume": 0.1, "loop": True}], quiet)
        compositor.compose(self.base,
                           [{"type": "music", "path": str(self.music),
                             "volume": 1.0, "loop": True}], loud)
        q = _mean_volume_db(quiet)
        l = _mean_volume_db(loud)
        self.assertIsNotNone(q)
        self.assertIsNotNone(l)
        self.assertGreater(l, q + 5.0,
                           f"volume=1.0 ({l}dB) should be clearly louder than 0.1 ({q}dB)")

    # ---- placement: sfx delayed to the tail => tail louder than head ----
    def test_sfx_placement_offset(self):
        out = self.d / "placed.mp4"
        # loud sfx only, starting at 3s of a 4s clip; no music bed
        compositor.compose(self.base,
                           [{"type": "sfx", "path": str(self.sfx),
                             "start": 3.0, "volume": 1.0, "loop": False}],
                           out)
        self.assertTrue(compositor.has_audio_stream(out))
        # split first 1.5s vs last 1s and compare loudness
        head = self.d / "head.wav"
        tail = self.d / "tail.wav"
        _run([FFMPEG, "-y", "-i", str(out), "-ss", "0", "-t", "1.5",
              "-vn", str(head)])
        _run([FFMPEG, "-y", "-i", str(out), "-ss", "3.0", "-t", "0.8",
              "-vn", str(tail)])
        hv = _mean_volume_db(head)
        tv = _mean_volume_db(tail)
        self.assertIsNotNone(tv)
        # tail (where the tone sits) must be louder than the near-silent head
        if hv is not None:
            self.assertGreater(tv, hv + 3.0,
                               f"placed sfx: tail {tv}dB should beat head {hv}dB")

    # ---- mux_audio single-track wrapper ----
    def test_mux_audio_wrapper(self):
        out = self.d / "muxed.mp4"
        compositor.mux_audio(self.base, self.music, out, volume=0.8)
        self.assertTrue(compositor.has_audio_stream(out))

    # ---- keep_base_audio mixes rather than replaces ----
    def test_keep_base_audio(self):
        # first give the base an audio track
        scored = self.d / "scored.mp4"
        compositor.mux_audio(self.base, self.sfx, scored, volume=0.5)
        self.assertTrue(compositor.has_audio_stream(scored))
        out = self.d / "twolayer.mp4"
        compositor.compose(scored,
                           [{"type": "music", "path": str(self.music),
                             "volume": 0.3, "loop": True}],
                           out, keep_base_audio=True)
        self.assertTrue(compositor.has_audio_stream(out))

    # ---- VISUAL overlay layer: green-screen effect clip keyed + placed ----
    def test_video_overlay_chromakey(self):
        # a green-screen "effect" clip: green bg with a white box
        eff = self.d / "effect_green.mp4"
        _run([FFMPEG, "-y", "-f", "lavfi", "-i",
              "color=c=green:s=120x120:d=2:r=15", "-pix_fmt", "yuv420p", str(eff)])
        out = self.d / "vfx.mp4"
        compositor.compose(
            self.base,
            [
                {"type": "music", "path": str(self.music), "volume": 0.3, "loop": True},
                {"type": "effect", "path": str(eff), "start": 1.0, "end": 3.0,
                 "chromakey": "0x00FF00", "opacity": 0.8},
            ],
            out,
        )
        info = compositor.probe_streams(out)
        self.assertTrue(info["has_video"], "overlay composite lost video")
        self.assertTrue(info["has_audio"], "overlay composite lost audio mix")
        # output keeps the base 320x240 frame
        self.assertEqual((info["width"], info["height"]), (320, 240))

    # ---- VISUAL overlay: additive blend mode (glow/energy) ----
    def test_video_overlay_blend_screen(self):
        glow = self.d / "glow.mp4"
        _run([FFMPEG, "-y", "-f", "lavfi", "-i",
              "color=c=0x202020:s=320x240:d=2:r=15", "-pix_fmt", "yuv420p", str(glow)])
        out = self.d / "glowout.mp4"
        compositor.compose(
            self.base,
            [{"type": "effect", "path": str(glow), "start": 0.5, "end": 2.5,
              "blend_mode": "screen", "opacity": 0.9, "fit": True}],
            out,
        )
        info = compositor.probe_streams(out)
        self.assertTrue(info["has_video"])
        # visual-only composite over a SILENT base -> stays silent (no audio map)
        self.assertFalse(info["has_audio"])

    # ---- visual-only over a SCORED base preserves the base audio ----
    def test_visual_only_preserves_base_audio(self):
        scored = self.d / "scored2.mp4"
        compositor.mux_audio(self.base, self.music, scored, volume=0.6)
        self.assertTrue(compositor.has_audio_stream(scored))
        eff = self.d / "eff2.mp4"
        _run([FFMPEG, "-y", "-f", "lavfi", "-i",
              "color=c=green:s=80x80:d=2:r=15", "-pix_fmt", "yuv420p", str(eff)])
        out = self.d / "visonly.mp4"
        compositor.compose(scored,
                           [{"type": "video_overlay", "path": str(eff),
                             "chromakey": "green", "x": 10, "y": 10}],
                           out)
        self.assertTrue(compositor.has_audio_stream(out),
                        "visual-only composite must keep the base audio")

    def test_unsafe_key_color_raises(self):
        eff = self.d / "eff3.mp4"
        _run([FFMPEG, "-y", "-f", "lavfi", "-i",
              "color=c=green:s=40x40:d=1:r=10", "-pix_fmt", "yuv420p", str(eff)])
        with self.assertRaises(compositor.CompositorError):
            compositor.compose(self.base,
                              [{"type": "effect", "path": str(eff),
                                "chromakey": "green;drawtext=text=x"}],
                              self.d / "x.mp4")

    # ---- concat then score ----
    def test_concat_videos(self):
        out = self.d / "concat.mp4"
        compositor.concat_videos([self.base, self.base], out)
        info = compositor.probe_streams(out)
        self.assertTrue(info["has_video"])
        self.assertGreater(info["duration"], 7.0)  # ~2x4s

    # ---- error handling ----
    def test_missing_base_raises(self):
        with self.assertRaises(compositor.CompositorError):
            compositor.compose(self.d / "nope.mp4",
                              [{"type": "sfx", "path": str(self.sfx)}],
                              self.d / "x.mp4")

    def test_bad_layer_type_raises(self):
        with self.assertRaises(compositor.CompositorError):
            compositor.compose(self.base,
                              [{"type": "bogus", "path": str(self.sfx)}],
                              self.d / "x.mp4")

    def test_missing_layer_path_raises(self):
        with self.assertRaises(compositor.CompositorError):
            compositor.compose(self.base,
                              [{"type": "sfx", "path": str(self.d / "ghost.wav")}],
                              self.d / "x.mp4")

    def test_no_layers_no_base_audio_raises(self):
        with self.assertRaises(compositor.CompositorError):
            compositor.compose(self.base, [], self.d / "x.mp4")


class AudioCatalogTests(unittest.TestCase):
    def test_catalog_shape(self):
        rows = agp.list_models()
        self.assertTrue(rows)
        keys = {r["key"] for r in rows}
        # every verified model present
        for k in ("stable_audio", "lyria2", "ace_step", "minimax_music",
                  "sfx", "mmaudio_v2", "eleven_tts"):
            self.assertIn(k, keys, f"{k} missing from catalog")
        kinds = {r["kind"] for r in rows}
        self.assertEqual(kinds, {"music", "sfx", "v2a", "tts"})
        for r in rows:
            self.assertIn("slug", r)
            self.assertGreater(r["price_rtc"], 0)
            self.assertGreater(r["price_rtc"], 0)  # priced above zero
            self.assertTrue(r["slug"].startswith("fal-ai/"))

    def test_price_and_margin(self):
        # every model priced ABOVE cost (RTC*0.10 USD >= cost)
        for k, m in agp.AUDIO_MODELS.items():
            usd = m["price_rtc"] * agp.RTC_USD
            self.assertGreaterEqual(usd, m["cost_usd"],
                                    f"{k}: price {usd} below cost {m['cost_usd']}")

    def test_filter_by_kind(self):
        v2a = agp.list_models(kind="v2a")
        self.assertTrue(all(r["kind"] == "v2a" for r in v2a))
        self.assertTrue(any(r["needs_video"] for r in v2a))

    def test_no_fake_cassette_model(self):
        for m in agp.AUDIO_MODELS.values():
            self.assertNotIn("cassette", m["slug"].lower())

    def test_v2a_requires_video_url(self):
        # generate_audio for mmaudio with no video_url returns None (payload error)
        import pathlib
        r = agp.generate_audio("mmaudio_v2", "beeps",
                               pathlib.Path("/tmp/should_not_write"),
                               video_url=None)
        self.assertIsNone(r)


if __name__ == "__main__":
    unittest.main(verbosity=2)
