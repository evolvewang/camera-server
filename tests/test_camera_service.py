from concurrent.futures import ThreadPoolExecutor
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np
import zmq

from camera.models import CameraError, RawFrame, Sample
from camera_client import CameraClient
from camera.drivers import load_driver
from service.camera_service import CameraService, camera_specs
from service.camera_session import CameraSession
from service.camera_transport import CameraTransport
from zmq_snapshot_client import ZmqSnapshotClient, SnapshotRemoteError


COLOR = np.zeros((16, 24, 3), np.uint8)
DEPTH = np.arange(384, dtype=np.uint16).reshape(16, 24)


def frame(name, seq, ms):
    if name == "color":
        return RawFrame(COLOR.copy(), seq, device_ms=ms, clock="device")
    return RawFrame(DEPTH.copy(), seq, 0.25, ms, "device")


def spec(sn, driver):
    streams = ["color"] if driver == "hik2d" else ["color", "depth"]
    return {"device_sn": sn, "driver": driver, "streams": streams}


def info(names):
    return {"supported_streams": names, "supports_frameset": len(names) == 2,
            "supports_skew_check": len(names) == 2, "model": "test"}


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.s = CameraSession(spec("A", "orbbec"), 1000)
        self.s.opened(0, info(["color", "depth"]))

    def emit(self, color=None, depth=None):
        frames = {}
        for name, seq in (("color", color), ("depth", depth)):
            if seq is not None:
                frames[name] = frame(name, seq, seq * 10 + (2 if name == "depth" else 0))
        self.s.deliver(0, Sample(frames, len(frames) == 2))

    def test_group_membership_skew_and_unit(self):
        self.emit(color=1)
        self.emit(depth=1)
        request = self.s.begin(["color", "depth"])
        with self.assertRaisesRegex(CameraError, "incomplete"):
            self.s.capture(request)
        self.emit(2, 2)
        result, data = self.s.capture(self.s.begin(["depth", "color"], max_skew_ms=2))
        self.assertEqual(list(data), ["depth", "color"])
        self.assertEqual(result["skew_ms"], 2)
        self.assertEqual(data["depth"].depth_scale, 0.25)
        with self.assertRaises(CameraError) as err:
            self.s.capture(self.s.begin(["depth", "color"], max_skew_ms=1))
        self.assertEqual(err.exception.code, "SKEW_EXCEEDED")

    def test_next_reused_member_timeout_and_disconnect(self):
        self.emit(4, 4)
        req = self.s.begin(["color", "depth"], sample="next", timeout_ms=35)
        self.emit(5, 4)
        with self.assertRaises(CameraError) as err:
            self.s.capture(req)
        self.assertEqual(err.exception.code, "CAPTURE_TIMEOUT")
        req = self.s.begin(["color"], sample="next")
        self.s.transition("offline", "disconnected")
        self.s.deliver(0, Sample({"color": frame("color", 6, 5)}))
        with self.assertRaises(CameraError) as err:
            self.s.capture(req)
        self.assertEqual(err.exception.code, "DEVICE_OFFLINE")
        self.assertIsNone(self.s.get_frame_packet("color"))

    def test_stale_and_invalid_sync(self):
        self.emit(1, 1)
        req = self.s.begin(["color"])
        with patch("service.camera_session.time.monotonic", return_value=self.s.latest["color"].received + 2):
            with self.assertRaises(CameraError) as err:
                self.s.capture(req)
        self.assertEqual(err.exception.code, "FRAME_STALE")
        self.s.info["supports_skew_check"] = False
        with self.assertRaises(CameraError) as err:
            self.s.begin(["color", "depth"], max_skew_ms=0)
        self.assertEqual(err.exception.code, "SYNC_UNSUPPORTED")

    def test_spec_validation(self):
        bad = spec("A", "hik2d")
        bad["streams"] = ["depth"]
        with self.assertRaisesRegex(ValueError, "Hik"):
            camera_specs({"cameras": [bad]})
        for driver in ("hik2d", "realsense"):
            with self.assertRaisesRegex(ValueError, "预留驱动"):
                load_driver(driver)


class FakeDriver:
    def __init__(self, devices):
        self.devices = devices
        self.disconnect = threading.Event()
        self.pause = threading.Event()

    def discover(self):
        return [{"device_sn": sn, "model": "fake", "vendor": "test"} for sn in self.devices]

    def open(self, settings):
        names = settings["streams"]
        driver = self

        class Source:
            def run(self, stop, ready, emit):
                ready(info(names))
                seq = 0
                while not stop.wait(0.015):
                    if driver.disconnect.is_set():
                        raise OSError("test disconnect")
                    if driver.pause.is_set():
                        continue
                    seq += 1
                    emit(Sample({name: frame(name, seq, seq * 20) for name in names}, len(names) == 2))

        return Source()


class NetworkTests(unittest.TestCase):
    def setUp(self):
        specs = [spec("A", "hik2d"), spec("A1", "orbbec"), spec("B", "realsense")]
        drivers = {s["driver"]: FakeDriver([s["device_sn"]]) for s in specs}
        drivers["hik2d"].devices.append("free")
        self.service = CameraService(specs, drivers, 1000)
        self.service.start()
        self.addCleanup(self.service.stop)
        settings = dict.fromkeys(("control_endpoint", "snapshot_endpoint", "publisher_endpoint"), "tcp://127.0.0.1:*")
        self.transport = CameraTransport(self.service, {**settings, "send_hwm": 4}, 85)
        self.transport.start()
        self.addCleanup(self.transport.stop)
        port = int(self.transport.bound_endpoints["control_endpoint"].rsplit(":", 1)[1])
        self.client = CameraClient("127.0.0.1", port)
        self.addCleanup(self.client.close)
        until = time.monotonic() + 2
        while self.client.get_status("A1")["state"] != "ready" and time.monotonic() < until:
            time.sleep(0.01)

    def test_queries_capture_subscription_and_legacy(self):
        self.assertEqual([d.device_sn for d in self.client.list_devices()], ["A", "A1", "B", "free"])
        self.assertTrue(self.client.get_device_info("B").supports_frameset)
        self.assertEqual(self.client.get_status("free")["state"], "discovered")
        for sn, code in (("missing", "DEVICE_NOT_FOUND"), ("free", "NOT_CONFIGURED"),
                         ("A", "STREAM_UNSUPPORTED")):
            with self.assertRaises(CameraError) as err:
                self.client.capture(sn, ["depth"])
            self.assertEqual(err.exception.code, code)
        with self.client.subscribe("A", ("color",)) as subscription:
            self.assertEqual(subscription.receive().device_sn, "A")
            result = self.client.capture("B", ("depth", "color"), sample="next", max_skew_ms=0)
            self.assertEqual(result.pairing, "frameset")
            self.assertEqual(result.skew_ms, 0)
            np.testing.assert_array_equal(result.frames["depth"].image, DEPTH)
        endpoint = self.transport.bound_endpoints["snapshot_endpoint"]
        with ZmqSnapshotClient("A1", endpoint, 1000) as client:
            photos = client.capture(["depth", "color"])
            self.assertEqual(list(photos), ["depth", "color"])
            self.assertEqual(photos["depth"][0]["depth_scale"], 0.25)
        with ZmqSnapshotClient("A", endpoint, 1000) as client:
            with self.assertRaises(SnapshotRemoteError) as err:
                client.capture(["depth"])
            self.assertEqual(err.exception.code, "STREAM_UNAVAILABLE")

    def test_disconnect_recover_and_next_timeout(self):
        driver = self.service.drivers["orbbec"]
        previous = self.client.get_status("A1")["generation"]
        driver.pause.set()
        time.sleep(0.05)
        with ThreadPoolExecutor(2) as callers:
            future = callers.submit(self.client.capture, "A1", ["color", "depth"], sample="next", timeout_ms=2000)
            # Latest capture on another device and the discovery API remain responsive.
            self.assertEqual(self.client.capture("B", ["depth"]).device_sn, "B")
            self.assertTrue(self.client.list_devices())
            driver.disconnect.set()
            with self.assertRaises(CameraError) as err:
                future.result(timeout=2)
            self.assertEqual(err.exception.code, "DEVICE_OFFLINE")
            driver.disconnect.clear()
            driver.pause.clear()
            until = time.monotonic() + 3
            while self.client.get_status("A1")["state"] != "ready" and time.monotonic() < until:
                time.sleep(0.02)
            self.assertGreater(self.client.capture("A1", ["depth"]).generation, previous)
            driver.pause.set()
            time.sleep(0.05)
            future = callers.submit(self.client.capture, "A1", ["depth"], sample="next", timeout_ms=150)
            with self.assertRaises(CameraError) as err:
                future.result(timeout=2)
            self.assertEqual(err.exception.code, "CAPTURE_TIMEOUT")

    def test_protocol_error_and_stop_with_pending_capture(self):
        endpoint = self.transport.bound_endpoints["control_endpoint"]
        with zmq.Context.instance().socket(zmq.REQ) as request:
            request.setsockopt(zmq.LINGER, 0)
            request.connect(endpoint)
            request.send(b"broken JSON")
            self.assertTrue(request.poll(1000, zmq.POLLIN))
            self.assertEqual(request.recv_json()["error"]["code"], "INVALID_REQUEST")
        self.service.drivers["orbbec"].pause.set()
        session = self.service.session("A1")
        started = threading.Event()
        capture = session.capture

        def mark_start(*args):
            started.set()
            return capture(*args)

        with patch.object(session, "capture", side_effect=mark_start):
            with zmq.Context.instance().socket(zmq.REQ) as request:
                request.setsockopt(zmq.LINGER, 0)
                request.connect(endpoint)
                request.send_json({"rpc_version": 1, "request_id": "pending", "op": "capture",
                                   "params": {"device_sn": "A1", "streams": ["depth"],
                                              "sample": "next", "timeout_ms": 60000}})
                self.assertTrue(started.wait(1))
                self.transport.stop()
        self.transport.start()
        port = int(self.transport.bound_endpoints["control_endpoint"].rsplit(":", 1)[1])
        with CameraClient("127.0.0.1", port) as client:
            self.assertTrue(client.list_devices())


if __name__ == "__main__":
    unittest.main()
