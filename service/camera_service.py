"""Discovery, per-camera lifetimes and network-independent request routing."""
import threading
import time

from camera.models import CameraDriver, CameraError
from core.logger import get_logger
from service.camera_session import CameraSession

logger = get_logger(__name__)


def camera_specs(config: dict) -> list[dict]:
    """Normalize the old single-camera schema or validate a multi-camera deployment."""
    if "cameras" not in config:
        stream = config["stream"]
        mode = stream["type"]
        if mode not in ("color", "depth", "depth_and_color"):
            raise ValueError("Invalid stream.type")
        specs = [{**stream, "device_sn": config["camera"]["device_sn"], "driver": "orbbec",
                  "streams": ["color", "depth"] if mode == "depth_and_color" else [mode]}]
        if not specs[0]["device_sn"]:
            from camera.orbbec_camera import discover_device_serial_numbers
            serials = discover_device_serial_numbers()
            if len(serials) != 1:
                raise ValueError("Automatic selection requires exactly one Orbbec device")
            specs[0]["device_sn"] = serials[0]
    else:
        if "camera" in config or "stream" in config:
            raise ValueError("Use either cameras or the legacy camera/stream configuration")
        specs = config["cameras"]
    if not isinstance(specs, list) or not specs:
        raise ValueError("cameras must be a nonempty list")
    seen = set()
    for spec in specs:
        sn = spec["device_sn"]
        streams = spec["streams"]
        if not isinstance(sn, str) or not sn.strip() or sn != sn.strip() or sn in seen:
            raise ValueError(f"Invalid or duplicate device_sn: {sn!r}")
        seen.add(sn)
        if (not isinstance(streams, list) or not streams or any(n not in ("color", "depth") for n in streams)
                or len(streams) != len(set(streams))):
            raise ValueError(f"Invalid streams for {sn}")
        if spec["driver"] == "hik2d" and streams != ["color"]:
            raise ValueError("Hik 2D supports color only")
        if len(streams) == 1 and spec.get("align_mode", "DISABLE") != "DISABLE":
            raise ValueError("Alignment requires both streams")
        for name in streams:
            profile = spec.get(name, {})
            if (not isinstance(profile.get("format"), str) or
                    any(type(profile.get(k)) is not int or profile[k] <= 0 for k in ("width", "height", "fps"))):
                raise ValueError(f"Invalid {name} profile for {sn}: width, height, fps and format required")
    return specs


class CameraService:
    def __init__(self, specs: list[dict], drivers: dict[str, CameraDriver], max_age_ms: int):
        if type(max_age_ms) is not int or max_age_ms <= 0:
            raise ValueError("snapshot_max_frame_age_ms must be positive")
        self.sessions = {s["device_sn"]: CameraSession(s, max_age_ms) for s in specs}
        self.drivers = drivers
        self._registry = {driver: {} for driver in drivers}
        self._lock = threading.RLock()
        self._diagnostics = {}
        self._stop = threading.Event()
        self._threads = []

    def start(self) -> None:
        if self._threads:
            return
        self._stop.clear()
        for name in self.drivers:
            self._spawn(self._scan_loop, name)
        for session in self.sessions.values():
            self._spawn(self._run_device, session)

    def _spawn(self, target, arg):
        thread = threading.Thread(target=target, args=(arg,), daemon=True)
        self._threads.append(thread)
        thread.start()

    def _scan_loop(self, name):
        while not self._stop.is_set():
            try:
                timestamp = time.time()
                devices = {d["device_sn"]: {**d, "driver": name, "last_seen": timestamp}
                           for d in self.drivers[name].discover()}
                with self._lock:
                    self._registry[name] = devices
                    self._diagnostics.pop(name, None)
                    for sn, session in self.sessions.items():
                        if self._conflict(sn) and session.state != "error":
                            session.transition("error", "Ambiguous serial number")
            except Exception as exc:
                with self._lock:
                    if self._diagnostics.get(name) != str(exc):
                        logger.warning("Discovery failed for %s: %s", name, exc)
                    self._diagnostics[name] = str(exc)
            self._stop.wait(3)

    def _conflict(self, sn):
        owners = {name for name, rows in self._registry.items() if sn in rows}
        if sn in self.sessions:
            owners.add(self.sessions[sn].spec["driver"])
        return len(owners) > 1

    def _run_device(self, session):
        retry = 1
        while not self._stop.is_set():
            with self._lock:
                conflict = self._conflict(session.device_sn)
                if not conflict:
                    session.transition("connecting")
                    generation = session.generation
            if conflict:
                self._stop.wait(1)
                continue
            try:
                source = self.drivers[session.spec["driver"]].open(session.spec)
                def emit(sample):
                    if session.generation != generation:
                        raise CameraError("DEVICE_OFFLINE", "Connection invalidated")
                    session.deliver(generation, sample)

                source.run(self._stop, lambda info: session.opened(generation, info), emit)
                if not self._stop.is_set():
                    raise RuntimeError("Capture source exited")
            except ValueError as exc:
                # Unsupported profiles and invalid runtime settings require a config change.
                session.transition("error", str(exc))
                logger.error("Invalid settings for %s: %s", session.device_sn, exc)
                return
            except Exception as exc:
                if self._stop.is_set():
                    break
                if session.state == "ready":
                    retry = 1
                session.transition("offline", str(exc))
                logger.warning("Camera %s offline: %s (retry in %ss)", session.device_sn, exc, retry)
                self._stop.wait(retry)
                retry = min(retry * 2, 15)
        session.transition("offline", "Service stopped")

    def stop(self) -> None:
        self._stop.set()
        for session in self.sessions.values():
            session.transition("offline", "Service stopped")
        for thread in self._threads:
            thread.join(timeout=5)
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        if self._threads:
            raise RuntimeError("Camera workers failed to stop")

    def session(self, sn: str) -> CameraSession:
        if not isinstance(sn, str) or not sn:
            raise CameraError("INVALID_REQUEST", "Expected device_sn")
        with self._lock:
            if self._conflict(sn):
                raise CameraError("IDENTITY_CONFLICT", sn)
            if sn in self.sessions:
                return self.sessions[sn]
            if any(sn in rows for rows in self._registry.values()):
                raise CameraError("NOT_CONFIGURED", sn)
        raise CameraError("DEVICE_NOT_FOUND", sn)

    def get_device_info(self, sn: str) -> dict:
        if not isinstance(sn, str) or not sn:
            raise CameraError("INVALID_REQUEST", "Expected device_sn")
        with self._lock:
            identities = [rows[sn] for rows in self._registry.values() if sn in rows]
            if self._conflict(sn):
                raise CameraError("IDENTITY_CONFLICT", sn)
            info = {"device_sn": sn, "model": None, "firmware": None, "transport": None,
                    "supported_streams": None, "last_seen": None, "configured": sn in self.sessions,
                    "supports_frameset": False, "supports_skew_check": False,
                    "enabled_streams": [], "active_profiles": {}, "state": "discovered"}
            if identities:
                info.update(identities[0])
            if sn in self.sessions:
                info.update(self.sessions[sn].describe())
                info.setdefault("vendor", self.sessions[sn].spec["driver"])
            elif not identities:
                raise CameraError("DEVICE_NOT_FOUND", sn)
            return info

    def list_devices(self) -> dict:
        with self._lock:
            serials = set(self.sessions).union(*self._registry.values())
            devices = []
            for sn in sorted(serials):
                if self._conflict(sn):
                    devices.append({"device_sn": sn, "state": "error", "error": "IDENTITY_CONFLICT",
                                    "configured": sn in self.sessions, "vendor": None, "model": None})
                else:
                    devices.append(self.get_device_info(sn))
            return {"devices": devices, "driver_errors": self._diagnostics.copy()}

    def get_status(self, sn: str) -> dict:
        info = self.get_device_info(sn)
        if not info["configured"]:
            return {"device_sn": sn, "state": "discovered", "generation": None, "streams": {}, "last_error": None}
        return self.session(sn).status()
