"""Orbbec stream recovery without USB access."""
import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np

from camera.models import RawFrame, Sample
from camera.orbbec_driver import OrbbecSource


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


if __name__ == "__main__":
    unittest.main()
