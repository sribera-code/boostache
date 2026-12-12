"""speech.py : morceaux regroupés pour Gemini (moins de requêtes), vitesse changée
sans refaire la synthèse, choix du modèle, clé chiffrée (storage.protect)."""

from tests import _env  # noqa: F401  (données temporaires)

import unittest

import speech
import storage


class MergeChunksTest(unittest.TestCase):
    def test_first_short_then_long(self):
        chunks = speech.split_text("Une phrase assez longue pour faire un morceau à elle seule. " * 80)
        merged = speech.merge_chunks([], chunks)
        self.assertLess(len(merged), len(chunks))
        self.assertLessEqual(len(merged[0][0]), speech.GEMINI_FIRST)
        self.assertTrue(all(len(t) <= speech.GEMINI_CHUNK for t, _ in merged))
        self.assertEqual(" ".join(t for t, _ in merged).split(), " ".join(t for t, _ in chunks).split())

    def test_frozen_chunk_does_not_grow(self):
        out = [("Déjà en synthèse.", 0.0), ("Pas encore.", 0.15)]
        speech.merge_chunks(out, [("Suite.", 0.0)], frozen=2)
        self.assertEqual(out[-1], ("Suite.", 0.0))
        speech.merge_chunks(out, [("Encore.", 0.0)], frozen=2)
        self.assertEqual(out[-1], ("Suite. Encore.", 0.0))
        self.assertEqual(out[1], ("Pas encore.", 0.15))

    def test_line_breaks_kept(self):
        out = speech.merge_chunks([("Ligne un.", speech.LINE_PAUSE)], [("Ligne deux.", 0.0)])
        self.assertEqual(out, [("Ligne un.\nLigne deux.", 0.0)])


class GeminiTest(unittest.TestCase):
    def test_model_rank(self):
        names = ["gemini-2.5-pro-preview-tts", "gemini-2.5-flash-preview-tts", "gemini-2.5-flash-tts"]
        self.assertEqual(max(names, key=speech._gemini_rank), "gemini-2.5-flash-tts")

    def test_tempo_keeps_duration_ratio(self):
        rate = 24000
        pcm = bytes(rate * 2 * 2)                      # 2 s de silence
        for speed in (0.75, 1.5):
            out = speech._tempo(pcm, rate, speed)
            self.assertAlmostEqual(len(out) / 2 / rate, 2 / speed, delta=0.1)
        self.assertIs(speech._tempo(pcm, rate, 1.0), pcm)

    def test_no_key_falls_back(self):
        speech.set_gemini_key("")
        with self.assertRaises(speech.EngineUnavailable):
            speech.synth_gemini("Bonjour", "Kore", 1.0)


class ProtectTest(unittest.TestCase):
    def test_round_trip(self):
        secret = storage.protect("AIza-clé")
        self.assertNotIn("AIza", secret)
        self.assertEqual(storage.unprotect(secret), "AIza-clé")
        self.assertEqual(storage.unprotect("pas du base64 !"), "")


if __name__ == "__main__":
    unittest.main()
