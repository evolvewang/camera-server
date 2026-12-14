"""Exercise the aligned RGB-D RPC over loopback with synthetic SDK frames."""
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np
import zmq

from camera.models import CameraError, RawFrame, Sample
from camera_client import CameraClient
from service.camera_service import CameraService
from service.camera_transport import CameraTransport
from zmq_snapshot_client import SnapshotRemoteError, ZmqSnapshotClient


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
        self.transport = transport
        self.addCleanup(transport.stop)
        port = int(transport.bound_endpoints["control_endpoint"].rsplit(":", 1)[1])
        self.client = CameraClient("127.0.0.1", port)
        self.addCleanup(self.client.close)

    def deliver(self, depth_shape=(12, 16), grouped=True, depth_ms=102, sequence=1):
        bgr = np.full((12, 16, 3), (8, 40, 220), dtype=np.uint8)
        depth = np.full(depth_shape, 4097, dtype=np.uint16)
        self.session.deliver(self.session.generation, Sample({
            "color": RawFrame(bgr, sequence, device_ms=100, clock="device"),
            "depth": RawFrame(depth, sequence, depth_scale=0.5, device_ms=depth_ms, clock="device"),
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
        self.assertEqual(frame.frame_metadata["depth"]["frame_id"], 1)
        self.assertTrue(self.client.get_device_info("TEST").supports_skew_check)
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
        self.assertFalse(self.client.get_device_info("TEST").supports_skew_check)
        self.deliver(depth_ms=None)
        self.assertIsNone(self.client.get_rgbd_frame("TEST").skew_ms)
        self.assertFalse(self.client.get_device_info("TEST").supports_skew_check)
        self.check_error("SYNC_UNSUPPORTED", max_skew_ms=5)

    def test_stale_and_disconnected_frames_are_not_reused(self):
        self.deliver()
        endpoint = self.transport.bound_endpoints["snapshot_endpoint"]
        with ZmqSnapshotClient("TEST", endpoint, 1000) as legacy:
            self.assertEqual(legacy.capture()["depth"][1][0, 0], 4097)
            with patch("service.camera_session.time") as clock:
                clock.monotonic.return_value = time.monotonic() + self.session.max_age + 1
                self.check_error("FRAME_STALE")
                with self.assertRaises(SnapshotRemoteError) as caught:
                    legacy.capture()
                self.assertEqual(caught.exception.code, "NO_FRAME")
        old = self.session.begin(["color", "depth"], sample="next")
        self.session.transition("offline")
        self.check_error("DEVICE_OFFLINE")
        self.assertIsNone(self.client.get_device_info("TEST").details["aligned_to"])
        with self.assertRaises(CameraError) as caught:
            self.session.capture(old)
        self.assertEqual(caught.exception.code, "DEVICE_OFFLINE")
        self.session.opened(self.session.generation, self.info)
        self.check_error("NO_FRAME")
        self.deliver()
        self.assertNotEqual(self.client.get_rgbd_frame("TEST").generation, old.generation)

    def test_bad_image_does_not_stop_video_or_capture(self):
        bad = Sample({"color": RawFrame(np.empty((0, 0, 3), np.uint8), 1)})
        with self.client.subscribe("TEST", ("color", "depth")) as sub:
            with self.assertRaises(TimeoutError):
                sub.receive(30)
            with self.assertLogs("service.camera_transport", level="WARNING") as logs:
                self.session.deliver(self.session.generation, bad)
                deadline = time.monotonic() + 2
                while not logs.records and time.monotonic() < deadline:
                    time.sleep(0.01)
            self.assertIn("Cannot encode", logs.output[0])
            received = {}
            for seq in range(2, 32):
                self.deliver(sequence=seq)
                try:
                    frame = sub.receive(100)
                except TimeoutError:
                    continue
                received[frame.stream_type] = frame.image
                if len(received) == 2:
                    break
            self.assertEqual(received["color"].dtype, np.uint8)
            self.assertEqual(received["depth"][0, 0], 4097)
            self.assertIsNone(self.transport.error)
            self.assertEqual(self.client.get_rgbd_frame("TEST").depth_scale, 0.5)

    def test_shutdown_interrupts_pending_next_request(self):
        waiting = threading.Event()
        original = self.session.capture

        def capture(request, stopping):
            waiting.set()
            return original(request, stopping)

        with patch.object(self.session, "capture", capture), self.client.context.socket(zmq.REQ) as sock:
            sock.setsockopt(zmq.LINGER, 0)
            sock.connect(self.client.endpoint)
            sock.send_json({"rpc_version": 1, "request_id": "stop", "op": "get_rgbd_frame",
                            "params": {"device_sn": "TEST", "sample": "next", "timeout_ms": 10000}})
            self.assertTrue(waiting.wait(2))
            self.transport.stop()
            self.assertIsNone(self.transport.error)
            self.assertIsNone(self.transport.context)


if __name__ == "__main__":
    unittest.main()
