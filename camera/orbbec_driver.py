"""Adapt one Orbbec SDK delivery to the multi-camera capture contract."""
import threading
import time
from typing import Callable

import pyorbbecsdk as ob

from camera.orbbec_camera import OrbbecCamera
from camera.models import CaptureSource
from core.logger import get_logger

logger = get_logger(__name__)


class OrbbecDriver:
    def __init__(self):
        self.context = ob.Context()

    def discover(self) -> list[dict]:
        devices = self.context.query_devices()
        return [{"device_sn": devices.get_device_serial_number_by_index(i), "vendor": "Orbbec",
                 "model": devices.get_device_name_by_index(i)} for i in range(devices.get_count())]

    def open(self, spec: dict) -> CaptureSource:
        return OrbbecSource(spec, self.context)


class OrbbecSource:
    def __init__(self, spec: dict, context):
        self.spec = spec
        self.context = context

    def run(self, stop: threading.Event, ready: Callable, emit: Callable) -> None:
        streams = self.spec["streams"]
        dual = len(streams) == 2
        config = {**self.spec, "type": "depth_and_color" if dual else streams[0],
                  "align_mode": self.spec.get("align_mode", "DISABLE")}
        camera = OrbbecCamera(self.spec["device_sn"], config, self.context)
        info = camera.device.get_device_info()
        frameset_supported = dual
        if dual:
            try:
                camera.pipeline.enable_frame_sync()
            except ob.OBError as exc:
                frameset_supported = False
                logger.warning("Frame sync unavailable for %s: %s", camera.device_sn, exc)
        sensors = camera.device.get_sensor_list()
        types = [sensors.get_sensor_by_index(i).get_type() for i in range(sensors.get_count())]
        supported = [name for name, kind in (("color", ob.OBSensorType.COLOR_SENSOR),
                                               ("depth", ob.OBSensorType.DEPTH_SENSOR)) if kind in types]
        camera.pipeline.start(camera.config)
        try:
            ready({"vendor": "Orbbec", "model": info.get_name(), "transport": info.get_connection_type(),
                   "firmware": info.get_firmware_version(), "supported_streams": supported,
                   "supports_frameset": frameset_supported, "supports_skew_check": frameset_supported,
                   "aligned_to": "color" if dual and config["align_mode"] != "DISABLE" else None,
                   "active_profiles": camera.active_profiles})
            last_update = dict.fromkeys(streams, time.monotonic())
            last_sequence = {}
            while not stop.is_set():
                try:
                    sample = camera.read_sample(250)
                except ValueError as exc:
                    # A malformed runtime buffer should not permanently disable the device.
                    raise RuntimeError(f"Invalid Orbbec frame: {exc}") from exc
                now = time.monotonic()
                if sample is not None:
                    for name, frame in sample.frames.items():
                        if name not in last_sequence or frame.sequence > last_sequence[name]:
                            last_update[name] = now
                            last_sequence[name] = frame.sequence
                    emit(sample)
                stalled = [name for name in streams if now - last_update[name] > 5]
                if stalled:
                    raise TimeoutError(f"Orbbec received no new {', '.join(stalled)} frames for 5 seconds")
        finally:
            camera.pipeline.stop()

