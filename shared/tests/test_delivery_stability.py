"""Production debug scope and audio timing, no music assets or remote calls."""
import array
import math
from pathlib import Path
import shutil
import subprocess
import unittest

from shared import audio_pool


class AudioTimingTests(unittest.TestCase):
    def test_nonfinite_parameters_rejected(self):
        for field in ("duration_seconds", "fade_in_seconds", "fade_out_seconds", "volume"):
            for number in (math.nan, math.inf, -math.inf):
                with self.subTest(field=field, number=number), self.assertRaisesRegex(ValueError, "finite"):
                    audio_pool.build_audio_filter(**{field: number})

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg")
    def test_elapsed_trimmed_audio_with_nonzero_pts(self):
        # Deterministic synthesized white noise; no copyrighted or real track.
        for offset in (0, 5):
            af = f"asetpts=PTS+{offset}/TB," + audio_pool.build_audio_filter()
            result = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi",
                "-i", "anoisesrc=duration=24:color=white:amplitude=0.2:sample_rate=8000:seed=8",
                "-af", af, "-ar", "8000", "-ac", "1", "-f", "f32le", "pipe:1"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=30)
            values = array.array("f", result.stdout)
            self.assertEqual(len(values), 16*8000)
            # No artificial silent seconds introduced at the end by a source
            # container timestamp. Fade-out still permits the last sample to be zero.
            self.assertTrue(all(any(abs(x)>0.0001 for x in values[i:i+8000])
                                for i in range(0, len(values), 8000)))


class DebugArtifactTests(unittest.TestCase):
    def test_debug_after_publish_and_only_known_outputs(self):
        root = Path(__file__).resolve().parents[2] / ".github" / "workflows"
        for name in ("tech-pol-odds","anime-atlas","space-archive","world-anomalies","global-cities","daily-book","health-planet"):
            code = (root/(name+".yml")).read_text()
            block = code.split("- name: Upload failure debug artifacts", 1)[1]
            self.assertNotIn("- name:", block)
            self.assertLess(code.index("shared/history_store.py commit"), code.index("Upload failure debug artifacts"))
            self.assertIn("if: failure()", block)
            self.assertIn(f"channels/{name}/output/upload_receipt.json", block)
            self.assertNotIn(f"channels/{name}/output/**", block)
            self.assertNotIn("GITHUB_TOKEN:", block)
        ai = (root/"ai-ranking.yml").read_text()
        self.assertIn("if: github.event_name == 'push' || inputs.demo == true", ai.split("actions/upload-artifact@v4")[1])


if __name__ == "__main__":
    unittest.main()
