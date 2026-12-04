"""screenrec.py : taille de la vidéo, image mise au format (bandes noires), son et
vidéo réunis (décalage du son retiré), fin d'un enregistrement, fichiers listés —
sans capture de l'écran ni périphérique audio."""

from tests import _env  # noqa: F401  (données temporaires)

import tempfile
import threading
import unittest
import wave
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import av
import numpy as np

import screenrec
from screenrec import fit_frame, merge, output_size, probe, thumbnail
from storage import settings

FPS = 10


def write_video(path: Path, seconds: float, size=(320, 180)):
    """MP4 fragmenté comme pendant l'enregistrement : une image grise qui s'éclaircit."""
    w, h = size
    with av.open(str(path), "w", format="mp4",
                 options={"movflags": "frag_keyframe+empty_moov+default_base_moof"}) as out:
        stream = out.add_stream("libx264", rate=FPS, options={"preset": "ultrafast"})
        stream.width, stream.height, stream.pix_fmt = w, h, "yuv420p"
        stream.codec_context.time_base = screenrec.TIME_BASE
        for i in range(int(seconds * FPS)):
            img = np.full((h, w, 4), 40 + i * 3 % 200, np.uint8)
            frame = fit_frame(av.VideoFrame.from_ndarray(img, format="bgra"), w, h)
            frame.pts, frame.time_base = int(i * 1000 / FPS), screenrec.TIME_BASE
            for p in stream.encode(frame):
                out.mux(p)
        for p in stream.encode():
            out.mux(p)


def write_wav(path: Path, seconds: float, rate=48000):
    t = np.arange(int(seconds * rate)) / rate
    tone = (np.sin(2 * np.pi * 440 * t) * 0.3 * 32767).astype("<i2")
    with wave.open(str(path), "wb") as f:
        f.setnchannels(2)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes(np.repeat(tone, 2).tobytes())


class SizeTest(unittest.TestCase):
    def test_reduced_never_enlarged_and_even(self):
        self.assertEqual(output_size(3840, 2160, 1080), (1920, 1080))
        self.assertEqual(output_size(1280, 720, 1080), (1280, 720))       # jamais agrandie
        self.assertEqual(output_size(3840, 2160, 0), (3840, 2160))         # taille réelle
        self.assertEqual(output_size(1689, 1139, 0), (1688, 1138))         # dimensions paires
        w, h = output_size(1689, 1139, 720)
        self.assertEqual((w % 2, h), (0, 720))

    def test_other_proportions_get_black_bars(self):
        # Fenêtre devenue carrée dans une vidéo 16:9 : centrée, bandes noires à gauche et à droite
        img = np.full((400, 400, 4), 255, np.uint8)
        out = fit_frame(av.VideoFrame.from_ndarray(img, format="bgra"), 320, 180)
        self.assertEqual((out.width, out.height, out.format.name), (320, 180, "yuv420p"))
        y = out.to_ndarray()[:180]                    # plan de luminance
        self.assertLess(y[90, 5], 40)                 # bord : noir
        self.assertGreater(y[90, 160], 200)           # centre : l'image
        same = fit_frame(av.VideoFrame.from_ndarray(np.zeros((180, 320, 4), np.uint8), format="bgra"), 320, 180)
        self.assertEqual((same.width, same.height), (320, 180))


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_sound_added_and_offset_removed(self):
        video, wav, out = self.dir / "v.mp4", self.dir / "a.wav", self.dir / "out.mp4"
        write_video(video, 2.0)
        write_wav(wav, 2.5)
        merge(video, wav, out, audio_offset=0.5)
        info = probe(str(out))
        self.assertTrue(info["audio"])
        self.assertEqual((info["width"], info["height"]), (320, 180))
        with av.open(str(out)) as c:
            v, a = c.streams.video[0], c.streams.audio[0]
            self.assertEqual(a.codec_context.name, "aac")
            self.assertEqual(v.frames, int(2.0 * FPS))
            audio_seconds = float(a.duration * a.time_base)
        self.assertAlmostEqual(audio_seconds, 2.0, delta=0.1)    # 0,5 s sautées au début
        self.assertIsNotNone(thumbnail(str(out)))

    def test_without_sound(self):
        video, out = self.dir / "v.mp4", self.dir / "out.mp4"
        write_video(video, 1.0)
        merge(video, None, out)
        info = probe(str(out))
        self.assertFalse(info["audio"])
        self.assertAlmostEqual(info["duration"], 1.0, delta=0.15)

    def test_unreadable_file(self):
        bad = self.dir / "bad.mp4"
        bad.write_bytes(b"pas une video")
        self.assertIsNone(probe(str(bad))["duration"])
        self.assertIsNone(thumbnail(str(bad)))


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        settings.set("video_dir", str(self.dir))
        self.events = []
        bridge = SimpleNamespace(emit=lambda name, data: self.events.append((name, data)))
        self.svc = screenrec.VideoService(bridge, is_visible=lambda: False, hwnds=lambda: [])

    def tearDown(self):
        settings.set("video_dir", "")

    def finished(self):
        for _ in range(100):
            if not self.svc._finishing:
                return
            threading.Event().wait(0.05)
        self.fail("vidéo pas finalisée")

    def test_end_of_recording_merges_and_lists(self):
        video = self.dir / "Vidéo test.mp4"
        write_video(video, 1.5)
        wav = self.dir / "son.wav"
        write_wav(wav, 1.5)
        session = SimpleNamespace(error="", frames=15, path=video, seconds=1.5, dropped=0,
                                  audio=SimpleNamespace(path=wav, stop=lambda: None, join=lambda t: None),
                                  video_start=10.0, audio_start=10.0)
        self.svc._video_ended(session)
        self.finished()
        self.assertFalse(wav.exists())                       # son temporaire retiré
        files = self.svc.files()
        self.assertEqual([f["name"] for f in files], ["Vidéo test.mp4"])
        self.assertTrue(files[0]["audio"])
        self.assertAlmostEqual(files[0]["duration"], 1.5, delta=0.15)
        self.assertIn(("toast", {"text": "Vidéo enregistrée : Vidéo test.mp4", "kind": "success"}), self.events)

    def test_empty_recording_is_removed(self):
        video = self.dir / "Vidéo vide.mp4"
        video.write_bytes(b"")
        session = SimpleNamespace(error="", frames=0, path=video, seconds=0, dropped=0, audio=None,
                                  video_start=0, audio_start=0)
        self.svc._video_ended(session)
        self.assertFalse(video.exists())

    def test_rename_and_refuse_bad_names(self):
        write_video(self.dir / "a.mp4", 0.5)
        self.assertIn("error", self.svc.rename("a.mp4", "x/y"))
        self.assertEqual(self.svc.rename("a.mp4", "Démo")["name"], "Démo.mp4")
        self.assertTrue((self.dir / "Démo.mp4").exists())
        self.assertIsNone(self.svc._file("../a.mp4"))

    def test_start_rejects_missing_window(self):
        res = self.svc.start("window", hwnd=0)
        self.assertIn("error", res)
        self.assertFalse(self.svc.recording)


if __name__ == "__main__":
    unittest.main()
