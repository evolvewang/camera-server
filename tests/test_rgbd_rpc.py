"""Exercise the aligned RGB-D RPC over loopback with synthetic SDK frames."""
from concurrent.futures import ProcessPoolExecutor
import multiprocessing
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


def read_child(port: int) -> tuple:
    with CameraClient("TEST", port) as client:
        with client.acquire() as shot:
            return (shot.color[0, 0].tolist(), int(shot.depth[0, 0]),
                    shot.depth_scale, shot.frames["depth"].metadata["shm"])


class AlignedRGBDTests(unittest.TestCase):
    def setUp(self):
        spec = {"device_sn": "TEST", "driver": "fake", "streams": ["color", "depth"]}
        service = CameraService([spec], {}, max_age_ms=10000, slots=3, lease_timeout_ms=5000)
        self.addCleanup(service.stop)
        self.session = service.session("TEST")
        self.info = {"supports_frameset": True, "supports_skew_check": True, "aligned_to": "color"}
        self.session.opened(self.session.generation, self.info)
        settings = dict.fromkeys(("publisher_endpoint", "control_endpoint"), "tcp://127.0.0.1:*")
        transport = CameraTransport(service, {**settings, "send_hwm": 2})
        transport.start()
        self.transport = transport
        self.addCleanup(transport.stop)
        port = int(transport.bound_endpoints["control_endpoint"].rsplit(":", 1)[1])
        self.port = port
        self.client = CameraClient("TEST", port)
        self.addCleanup(self.client.close)

    def deliver(self, depth_shape=(12, 16), grouped=True, depth_ms=102, sequence=1):
        bgr = np.full((12, 16, 3), (7 + sequence, 40, 220), dtype=np.uint8)
        depth = np.full(depth_shape, 4096 + sequence, dtype=np.uint16)
        self.session.deliver(self.session.generation, Sample({
            "color": RawFrame(bgr, sequence, device_ms=100, clock="device"),
            "depth": RawFrame(depth, sequence, depth_scale=0.5, device_ms=depth_ms, clock="device"),
        }, grouped=grouped))

    def check_error(self, code, **params):
        with self.assertRaises(CameraError) as error:
            self.client.capture("TEST", **params)
        self.assertEqual(error.exception.code, code)

    def test_bgr_order_lossless_depth_and_skew(self):
        self.deliver()
        frame = self.client.capture("TEST", max_skew_ms=2)
        self.assertEqual((frame.device_sn, frame.frameset_id, frame.skew_ms), ("TEST", 1, 2))
        self.assertEqual(frame.color.dtype, np.uint8)
        np.testing.assert_array_equal(frame.color[5, 5], (8, 40, 220))
        self.assertEqual(frame.depth.dtype, np.uint16)
        self.assertEqual(frame.depth.shape, frame.color.shape[:2])
        self.assertTrue(np.all(frame.depth == 4097))
        self.assertEqual(frame.depth_scale, 0.5)
        self.assertEqual(frame.frames["depth"].metadata["frame_id"], 1)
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
        self.assertIsNone(self.client.capture("TEST").skew_ms)
        self.assertFalse(self.client.get_device_info("TEST").supports_skew_check)
        self.check_error("SYNC_UNSUPPORTED", max_skew_ms=5)

    def test_stale_and_disconnected_frames_are_not_reused(self):
        self.deliver()
        with patch("service.camera_session.time") as clock:
            clock.perf_counter.return_value = time.perf_counter() + self.session.max_age + 1
            self.check_error("FRAME_STALE")
        old = self.session.begin(["color", "depth"], sample="next")
        with self.client.acquire() as held:
            self.session.transition("offline")
            self.check_error("DEVICE_OFFLINE")
            self.assertIsNone(self.client.get_device_info().details["aligned_to"])
            with self.assertRaises(CameraError) as caught:
                self.session.try_capture(old)
            self.assertEqual(caught.exception.code, "DEVICE_OFFLINE")
            self.session.opened(self.session.generation, self.info)
            self.check_error("NO_FRAME")
            self.deliver(sequence=2)
            self.assertNotEqual(self.client.capture().generation, old.generation)
            self.assertTrue(np.all(held.depth == 4097))

    def test_independent_copies_and_readonly_views(self):
        self.deliver()
        bgr, depth = self.client.capture()
        bgr.fill(0)
        depth.fill(0)
        self.assertEqual(self.client.capture_color()[0, 0].tolist(), [8, 40, 220])
        self.assertEqual(self.client.capture_depth()[0, 0], 4097)
        with self.assertRaisesRegex(RuntimeError, "caller"):
            with self.client.acquire() as shot:
                self.assertFalse(shot.color.flags.writeable)
                self.assertFalse(shot.depth.flags.owndata)
                with self.assertRaises(ValueError):
                    shot.depth[0, 0] = 3
                for i in range(2, 10):
                    self.deliver(sequence=i)
                self.assertTrue(np.all(shot.depth == 4097))
                self.assertEqual(self.client.capture_depth()[0, 0], 4105)
                raise RuntimeError("caller failed")
        self.assertEqual(self.client.get_status()["active_leases"], 0)

    def test_other_process_opens_same_pixels(self):
        self.deliver()
        with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
            result = pool.submit(read_child, self.port).result(timeout=15)
        self.assertEqual(result, ([8, 40, 220], 4097, 0.5, self.session.latest["depth"].slot.memory.name))
        self.assertEqual(self.client.get_status()["active_leases"], 0)

    def test_backpressure_and_abandoned_lease_retire_old_mappings(self):
        self.deliver()
        with self.client.acquire() as first:
            self.deliver(sequence=2)
            with self.client.acquire() as second:
                self.deliver(sequence=3)
                self.deliver(sequence=4)
                self.assertEqual(self.client.get_status()["dropped_samples"], 1)
                self.assertEqual(self.client.capture().frameset_id, 3)
                with patch("service.shared_frames.time") as clock:
                    clock.perf_counter.return_value = time.perf_counter() + 20
                    self.deliver(sequence=5)
                for i in range(6, 12):
                    self.deliver(sequence=i)
                self.assertEqual(self.client.get_status()["active_leases"], 0)
                self.assertEqual(self.client.capture_depth()[0, 0], 4107)
                self.assertTrue(np.all(first.depth == 4097))
                self.assertTrue(np.all(second.depth == 4098))

    def test_reused_members_are_not_new_samples(self):
        self.deliver()
        request = self.session.begin(["color", "depth"], sample="next")
        self.session.deliver(0, Sample({
            "color": RawFrame(np.ones((12, 16, 3), np.uint8), 2),
            "depth": RawFrame(np.ones((12, 16), np.uint16), 1, 0.5),
        }, grouped=True))
        self.assertIsNone(self.session.try_capture(request))
        self.assertEqual(self.client.capture().depth[0, 0], 4097)
        self.deliver(sequence=3)
        result = self.session.try_capture(request)
        self.session.release(result["lease_id"])
        self.assertEqual(result["frameset_id"], 3)

    def test_subscription_and_next_wait_for_new_pixels(self):
        with self.client.subscribe() as stream:
            with self.assertRaises(TimeoutError):
                stream.receive(40)
            self.deliver()
            stop = threading.Event()

            def producer():
                for i in range(2, 100):
                    if stop.wait(0.015):
                        return
                    self.deliver(sequence=i)

            thread = threading.Thread(target=producer)
            thread.start()
            try:
                self.assertGreater(self.client.capture(sample="next").frameset_id, 1)
                last = 0
                for _ in range(6):
                    with stream.acquire(1000) as frame:
                        self.assertGreater(frame.frameset_id, last)
                        self.assertEqual(int(frame.color[0, 0, 0]) - 7, int(frame.depth[0, 0]) - 4096)
                        last = frame.frameset_id
                image, depth = stream.receive(1000)
                self.assertTrue(image.flags.writeable and depth.flags.writeable)
            finally:
                stop.set()
                thread.join()

    def test_single_stream_updates_do_not_mix_groups(self):
        self.deliver()
        with self.client.subscribe(streams=("color",)) as stream:
            stop = threading.Event()

            def producer():
                for sequence in range(2, 100):
                    if stop.wait(0.015):
                        return
                    image = np.full((12, 16, 3), sequence, np.uint8)
                    self.session.deliver(self.session.generation, Sample({
                        "color": RawFrame(image, sequence),
                    }, grouped=False))

            thread = threading.Thread(target=producer)
            thread.start()
            try:
                for _ in range(3):
                    shot = stream.receive(1000)
                    self.assertEqual(list(shot.frames), ["color"])
                    self.assertIsNone(shot.frameset_id)
                self.assertGreater(shot.frames["color"].metadata["frame_id"], 1)
                pair = self.client.capture()
                self.assertEqual(pair.frameset_id, 1)
                self.assertEqual(pair.color[0, 0].tolist(), [8, 40, 220])
                self.assertEqual(pair.depth[0, 0], 4097)
            finally:
                stop.set()
                thread.join()
        self.assertEqual(self.client.get_status()["active_leases"], 0)

    def test_capture_rpc_only_sends_a_descriptor(self):
        self.deliver()
        with self.client.context.socket(zmq.REQ) as sock:
            sock.setsockopt(zmq.LINGER, 0)
            sock.connect(self.client.endpoint)
            sock.send_json({"rpc_version": 2, "request_id": "wire", "op": "capture",
                            "params": {"device_sn": "TEST", "streams": ["color", "depth"]}})
            self.assertTrue(sock.poll(1000))
            response = sock.recv_json()
            self.assertFalse(sock.getsockopt(zmq.RCVMORE))
            self.assertEqual(response["status"], "ok")
            result = response["result"]
            try:
                self.assertEqual([m["format"] for m in result["frames"]], ["BGR8", "Y16"])
                for meta in result["frames"]:
                    self.assertEqual(meta["shm"], self.session.latest[meta["stream_type"]].slot.memory.name)
                    self.assertNotIn("encoding", meta)
            finally:
                self.session.release(result["lease_id"])

    def test_malformed_rpc_does_not_break_next_query(self):
        with self.client.context.socket(zmq.REQ) as sock:
            sock.setsockopt(zmq.LINGER, 0)
            sock.connect(self.client.endpoint)
            sock.send(b"bad JSON")
            self.assertTrue(sock.poll(1000))
            self.assertEqual(sock.recv_json()["error"]["code"], "INVALID_REQUEST")
        self.assertEqual(self.client.list_devices()[0].device_sn, "TEST")

    def test_shutdown_interrupts_pending_next_request(self):
        pending = threading.Event()
        original = self.session.begin

        def begin(**kwargs):
            request = original(**kwargs)
            pending.set()
            return request

        with patch.object(self.session, "begin", begin), self.client.context.socket(zmq.REQ) as sock:
            sock.setsockopt(zmq.LINGER, 0)
            sock.connect(self.client.endpoint)
            sock.send_json({"rpc_version": 2, "request_id": "stop", "op": "capture",
                            "params": {"device_sn": "TEST", "sample": "next",
                                       "streams": ["color", "depth"], "timeout_ms": 10000}})
            self.assertTrue(pending.wait(2))
            self.transport.stop()
            self.assertIsNone(self.transport.error)
            self.assertIsNone(self.session.on_change)


if __name__ == "__main__":
    unittest.main()
