"""Orbbec stream recovery and exact serial selection without USB access."""
import json
import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np

from camera.models import RawFrame, Sample
from camera.orbbec_driver import OrbbecSource
from service.frame_codec import encode_frame
from zmq_client import ZmqVideoSubscriber


class CaptureRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.source = OrbbecSource({"device_sn": "TEST", "streams": ["color", "depth"]}, Mock())
        camera = patch("camera.orbbec_driver.OrbbecCamera")
        self.camera = camera.start().return_value
        self.addCleanup(camera.stop)
        self.camera.device.get_sensor_list.return_value.get_count.return_value = 0

    def test_one_missing_or_repeated_stream_triggers_reconnect(self):
        depth = RawFrame(np.ones((4, 4), np.uint16), 1, 1.0)
        color = np.zeros((4, 4, 3), np.uint8)
        for remaining in ({}, {"depth": depth}):
            with self.subTest(remaining=list(remaining)), patch("camera.orbbec_driver.time") as clock:
                clock.monotonic.side_effect = [0, 1, 7]
                self.camera.read_sample.side_effect = [
                    Sample({"color": RawFrame(color, 1), "depth": depth}, grouped=True),
                    Sample({"color": RawFrame(color, 2), **remaining}, grouped=bool(remaining)),
                ]
                with self.assertRaisesRegex(TimeoutError, "no new depth"):
                    self.source.run(threading.Event(), Mock(), Mock())
                self.camera.pipeline.stop.assert_called_once()
                self.camera.pipeline.stop.reset_mock()

    def test_invalid_runtime_buffer_is_retryable(self):
        self.camera.read_sample.side_effect = ValueError("invalid shape")
        with self.assertRaisesRegex(RuntimeError, "invalid shape"):
            self.source.run(threading.Event(), Mock(), Mock())
        self.camera.pipeline.stop.assert_called_once()

    def test_subscriber_skips_nonmatching_serial_with_same_prefix(self):
        context = Mock()
        packet = Mock(frame=np.ones((4, 4), np.uint16), frame_id=1, timestamp=1.0, depth_scale=0.5)
        meta, data = encode_frame("SN1", "depth", packet, 85)
        context.socket.return_value.recv_multipart.side_effect = [
            [b"SN10", b"{}", b""], [b"SN1", json.dumps(meta).encode(), data],
        ]
        with ZmqVideoSubscriber("SN1", "inproc://test", 1000, 2, context) as sub:
            result, image = sub.receive()
        self.assertEqual(result["device_sn"], "SN1")
        np.testing.assert_array_equal(image, packet.frame)


if __name__ == "__main__":
    unittest.main()
