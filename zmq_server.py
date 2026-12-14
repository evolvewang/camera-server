"""Run camera discovery, capture and streaming on the configured host."""
import signal
import threading

from camera.drivers import load_driver
from core.config import app_config
from core.logger import get_logger
from service.camera_service import CameraService, camera_specs
from service.camera_transport import CameraTransport

logger = get_logger(__name__)


class ZmqVideoServer:
    def __init__(self):
        self.service = None
        self.transport = None
        self.stop_requested = threading.Event()

    def start(self) -> int:
        def request_stop(signum, frame):
            self.stop_requested.set()

        try:
            for signum in (signal.SIGTERM, signal.SIGINT):
                signal.signal(signum, request_stop)
            specs = camera_specs(app_config)
            drivers = {name: load_driver(name) for name in dict.fromkeys(s["driver"] for s in specs)}
            settings = app_config["zmq"]
            quality = (app_config["encoding"]["jpeg_quality"] if "cameras" in app_config
                       else app_config["stream"]["jpeg_quality"])
            self.service = CameraService(specs, drivers, settings["snapshot_max_frame_age_ms"])
            self.transport = CameraTransport(self.service, settings, quality)
            # Reserve all ports before opening or configuring cameras.
            self.transport.start()
            self.service.start()
            logger.info("Camera endpoints ready; configured serials: %s", list(self.service.sessions))
            while not self.stop_requested.wait(0.25):
                if self.transport.error is not None:
                    raise RuntimeError("Camera network worker failed") from self.transport.error
            return 0
        except KeyboardInterrupt:
            return 0
        except Exception:
            logger.exception("Camera server failed")
            return 1
        finally:
            self.stop()

    def stop(self) -> None:
        self.stop_requested.set()
        try:
            if self.transport is not None:
                self.transport.stop()
        finally:
            if self.service is not None:
                self.service.stop()


if __name__ == "__main__":
    raise SystemExit(ZmqVideoServer().start())
