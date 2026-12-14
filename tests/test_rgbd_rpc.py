"""Exercise the aligned RGB-D RPC over loopback with synthetic SDK frames."""
import unittest

import numpy as np

from camera.models import CameraError, RawFrame, Sample
from camera_client import CameraClient
from service.camera_service import CameraService
from service.camera_transport import CameraTransport


class AlignedRGBDTests(unittest.TestCase):
    def setUp(self):
        spec = {"device_sn": "TEST", "driver": "fake", "streams": ["color", "depth"]}
        service = CameraService([spec], {}, max_age_ms=2000)
        self.session = service.session("TEST")
        self.info = {"supports_frameset": True, "supports_skew_check": True, "aligned_to": "color"}
        self.session.opened(self.session.generation, self.info)
        settings = dict.fromkeys(("publisher_endpoint", "control_endpoint", "snapshot_endpoint"), "tcp://127.0.0.1:*")
        transport = CameraTransport(service, {**settings, "send_hwm": 2}, quality=95)
        transport.start()
        self.addCleanup(transport.stop)
        port = int(transport.bound_endpoints["control_endpoint"].rsplit(":", 1)[1])
        self.client = CameraClient("127.0.0.1", port)
        self.addCleanup(self.client.close)

    def deliver(self, depth_shape=(12, 16), grouped=True, depth_ms=102):
        bgr = np.full((12, 16, 3), (8, 40, 220), dtype=np.uint8)
        depth = np.full(depth_shape, 4097, dtype=np.uint16)
        self.session.deliver(self.session.generation, Sample({
            "color": RawFrame(bgr, 1, device_ms=100, clock="device"),
            "depth": RawFrame(depth, 1, depth_scale=0.5, device_ms=depth_ms, clock="device"),
        }, grouped=grouped))

    def check_error(self, code, **params):
        with self.assertRaises(CameraError) as error:
            self.client.get_rgbd_frame("TEST", **params)
        self.assertEqual(error.exception.code, code)

    def test_rgb_order_lossless_depth_and_skew(self):
        self.deliver()
        frame = self.client.get_rgbd_frame("TEST", max_skew_ms=2)
        self.assertEqual((frame.device_sn, frame.frameset_id, frame.skew_ms), ("TEST", 1, 2))
        self.assertEqual(frame.rgb.dtype, np.uint8)
        np.testing.assert_allclose(frame.rgb[5, 5], (220, 40, 8), atol=3)
        self.assertEqual(frame.depth.dtype, np.uint16)
        self.assertEqual(frame.depth.shape, frame.rgb.shape[:2])
        self.assertTrue(np.all(frame.depth == 4097))
        self.assertEqual(frame.depth_scale, 0.5)
        self.check_error("SKEW_EXCEEDED", max_skew_ms=1)
        self.check_error("CAPTURE_TIMEOUT", sample="next", timeout_ms=50)

    def test_only_complete_trusted_groups_are_eligible(self):
        self.check_error("NO_FRAME")
        self.deliver(grouped=False)
        self.check_error("NO_FRAME")
        self.session.opened(self.session.generation, {**self.info, "supports_frameset": False})
        self.check_error("SYNC_UNSUPPORTED")

    def test_alignment_is_mandatory_only_for_rgbd_operation(self):
        self.deliver()
        self.session.opened(self.session.generation, {**self.info, "aligned_to": None})
        self.check_error("ALIGNMENT_UNAVAILABLE")
        shot = self.client.capture("TEST", ("color", "depth"))
        self.assertIsNone(shot.aligned_to)
        np.testing.assert_allclose(shot.frames["color"].image[5, 5], (8, 40, 220), atol=3)

    def test_mismatched_grid_is_rejected(self):
        self.deliver(depth_shape=(6, 8))
        self.check_error("ALIGNMENT_UNAVAILABLE")

    def test_missing_device_timestamp_cannot_satisfy_skew_limit(self):
        self.deliver(depth_ms=None)
        self.assertIsNone(self.client.get_rgbd_frame("TEST").skew_ms)
        self.check_error("SYNC_UNSUPPORTED", max_skew_ms=5)


if __name__ == "__main__":
    unittest.main()
