import hashlib
import json
import os
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

module = runpy.run_path(str(Path(__file__).resolve().parents[1] / "generate_short.py"))


class TemplateTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.args = SimpleNamespace(assets=self.root, manifest=self.root / "catalog")
        self.raw = b"fixture"
        self.digest = hashlib.sha256(self.raw).hexdigest()
        (self.root / "asset").write_bytes(self.raw)

    def test_scene_boundaries(self):
        screens = [{"index": n + 1, module["START"]: 4 * n, module["DURATION"]: 4,
                    "text": "test"} for n in range(4)]
        module["validate"]({"screens": screens})
        screens[-1][module["START"]] = 13
        with self.assertRaises(ValueError):
            module["validate"]({"screens": screens})

    def test_duplicate_id(self):
        self.args.manifest.write_text('{"id":"X"}\n' * 2)
        with self.assertRaises(ValueError):
            module["select"](self.args.manifest, "id", "X")

    def test_cache_integrity(self):
        with self.assertRaises(ValueError):
            module["verified"](self.root, "asset", "file.jpg", "wrong")
        with self.assertRaises(ValueError):
            module["verified"](self.root, "../asset", "file.jpg", self.digest)
        with self.assertRaises(FileNotFoundError):
            module["verified"](self.root, "absent", "file.jpg", self.digest)

    def test_cross_episode_and_projection(self):
        asset = dict(name="land", episode_ids=["A"], drive_file_id="asset",
                     sha256=self.digest, creator="Museum", license="CC0", title="Land",
                     credit="Collection", source_url="", rights_url="", asset_type="vector_basemap")
        self.args.manifest.write_text(json.dumps(asset))
        row = {"id": "B", "visual": {"mode": "basemap_plus_original",
               "asset_files": ["land"], "map": {"projection": "mercator"}}}
        with self.assertRaisesRegex(ValueError, "Unmatched"):
            module["prepare"](row, self.args)
        row["id"] = "A"
        with self.assertRaisesRegex(ValueError, "projection"):
            module["prepare"](row, self.args)

    def test_original_timeline(self):
        row = {"visual": {"kind": "timeline", "mode": "original_only", "asset_files": []}}
        self.assertIsNone(module["prepare"](row, self.args)[0])

    @unittest.skipUnless(os.getenv("SAMPLE_MP4"), "Set SAMPLE_MP4 for output verification")
    def test_encoded_sample(self):
        path = Path(os.environ["SAMPLE_MP4"])
        result = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)]))
        video, = result["streams"]
        self.assertEqual(video["codec_name"], "h264")
        self.assertEqual((video["width"], video["height"]), (1080, 1920))
        self.assertEqual((video["r_frame_rate"], video["nb_frames"]), ("30/1", "480"))
        self.assertEqual(float(video["duration"]), 16)
        self.assertEqual(video["color_space"], "bt709")
        credit = result["format"]["tags"]["comment"]
        self.assertTrue(credit.strip())
        self.assertNotIn("drive.google.com", credit)
        data = path.read_bytes()
        self.assertTrue(0 < data.index(b"moov") < data.index(b"mdat"))
