"""Round trips for disk and local process handoff, without camera hardware."""
from concurrent.futures import ProcessPoolExecutor
import json
import multiprocessing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from camera_client import CaptureResult, Frame, RGBDFrame
from snapshot_store import save_snapshot, share_snapshot


class SnapshotStorageTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / "codex"
        scratch.mkdir(exist_ok=True)
        temp = TemporaryDirectory(dir=scratch)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "测试快照"
        self.rgb = np.full((2, 3, 3), (222, 33, 7), dtype=np.uint8)
        self.depth = np.array([[0, 1, 65535], [32768, 512, 12]], dtype=np.uint16)
        self.shot = RGBDFrame("TEST", 3, 12, 1.5, "sensor", self.rgb, self.depth, 0.25,
                              {"color": {"frame_id": 27}, "depth": {"frame_id": 28}})

    def test_rgbd_disk_round_trip_and_distinct_directories(self):
        path = save_snapshot(self.shot, self.root)
        self.assertNotEqual(path, save_snapshot(self.shot, self.root))
        meta = json.loads((path / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual((meta["generation"], meta["frameset_id"], meta["aligned_to"]), (3, 12, "color"))
        self.assertEqual(meta["source_frames"]["depth"]["frame_id"], 28)
        self.assertEqual(meta["depth_scale"], 0.25)
        for name, expected in (("color", self.rgb[:, :, ::-1]), ("depth", self.depth)):
            data = np.fromfile(path / meta["files"][name], dtype=np.uint8)
            decoded = cv2.imdecode(data, cv2.IMREAD_UNCHANGED)
            self.assertEqual(decoded.dtype, expected.dtype)
            np.testing.assert_array_equal(decoded, expected)

    def test_single_stream_bgr_and_depth(self):
        for name, image in (("color", self.rgb[:, :, ::-1]), ("depth", self.depth)):
            frame = Frame(image, {"depth_scale": 0.25} if name == "depth" else {})
            shot = CaptureResult("TEST", 1, "independent", None, None, None, None, {name: frame})
            path = save_snapshot(shot, self.root)
            self.assertEqual({p.name for p in path.iterdir()}, {"metadata.json", f"{name}.png"})
            decoded = cv2.imdecode(np.fromfile(path / f"{name}.png", dtype=np.uint8), cv2.IMREAD_UNCHANGED)
            np.testing.assert_array_equal(decoded, image)
            with share_snapshot(shot) as ref:
                self.assertEqual(ref.metadata["depth_scale"], frame.depth_scale)
                np.testing.assert_array_equal(ref.read()[name], image)

    def test_failed_write_leaves_no_partial_photo(self):
        with patch("snapshot_store.cv2.imencode", side_effect=[(True, self.rgb), (False, None)]):
            with self.assertRaises(OSError):
                save_snapshot(self.shot, self.root)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_named_memory_across_processes_and_cleanup(self):
        with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as consumer:
            with share_snapshot(self.shot) as ref:
                self.assertEqual(ref.metadata["color_order"], "RGB")
                self.assertEqual(ref.metadata["depth_scale"], 0.25)
                self.rgb.fill(0)
                images = consumer.submit(ref.read).result(timeout=15)
            with self.assertRaises(FileNotFoundError):
                ref.read()
        np.testing.assert_array_equal(images["color"][0, 0], [222, 33, 7])
        np.testing.assert_array_equal(images["depth"], self.depth)


if __name__ == "__main__":
    unittest.main()
