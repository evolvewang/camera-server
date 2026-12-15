"""Discovery, per-camera lifetimes and network-independent request routing."""
import threading
import time

from camera.models import CameraDriver, CameraError
from core.logger import get_logger
from service.camera_session import CameraSession

logger = get_logger(__name__)


_COLOR_GROUPS = {
    "exposure": {"auto": "auto_exposure", "time_us": "exposure_us", "gain": "gain",
                 "brightness": "brightness", "power_line_frequency": "power_line_frequency"},
    "white_balance": {"auto": "auto_white_balance", "temperature_k": "white_balance"},
    "image": {"contrast": "contrast", "saturation": "saturation", "sharpness": "sharpness"},
}


def _check_keys(settings: dict, allowed, path: str) -> None:
    if not isinstance(settings, dict):
        raise ValueError(f"{path} 必须是配置映射")
    unknown = settings.keys() - allowed
    if unknown:
        raise ValueError(f"{path} 中有未识别的字段: {', '.join(map(str, unknown))}")


def _grouped_stream(settings: dict, name: str, path: str) -> dict:
    """Resolve a grouped stream to the explicit dimensions and properties used by drivers."""
    groups = _COLOR_GROUPS.keys() if name == "color" else {"align_mode", "auto_exposure", "exposure", "gain"}
    _check_keys(settings, {"profile"} | groups, path)
    profile = settings["profile"]
    _check_keys(profile, {"width", "height", "fps", "format"}, f"{path}.profile")
    options = profile.copy()
    if name == "depth":
        options.update((k, v) for k, v in settings.items() if k != "profile")
        return options
    for group, fields in _COLOR_GROUPS.items():
        values = settings.get(group, {})
        _check_keys(values, fields.keys(), f"{path}.{group}")
        for key, value in values.items():
            expected = bool if key == "auto" else int
            if value is not None and type(value) is not expected:
                raise ValueError(f"{path}.{group}.{key} 必须为 {expected.__name__} 或 null")
            options[fields[key]] = value
    if options.get("exposure_us") is not None and options["exposure_us"] < 0:
        raise ValueError(f"{path}.exposure.time_us 必须为非负整数或 null")
    if options.get("power_line_frequency") not in (None, 0, 50, 60):
        raise ValueError(f"{path}.exposure.power_line_frequency 只支持 0、50、60 或 null")
    if options.get("auto_exposure") is not False and (
            options.get("exposure_us") is not None or options.get("gain") is not None):
        raise ValueError(f"{path}: 手动设置 time_us 或 gain 需要 exposure.auto 为 false")
    if options.get("white_balance") is not None and options.get("auto_white_balance") is not False:
        raise ValueError(f"{path}: 手动设置 temperature_k 需要 white_balance.auto 为 false")
    return options


def _stream_options(settings: dict, name: str, sn: str) -> dict:
    path = f"{sn}.streams.{name}"
    if not isinstance(settings, dict):
        raise ValueError(f"{path} 必须是配置映射")
    if "profile" in settings:
        settings = _grouped_stream(settings, name, path)
    elif ("image" in settings or isinstance(settings.get("exposure"), dict)
          or isinstance(settings.get("white_balance"), dict)):
        raise ValueError(f"{path}: 分组配置需要 profile")
    for key in ("width", "height", "fps"):
        if type(settings.get(key)) is not int or settings[key] <= 0:
            raise ValueError(f"{path}: {key} 必须为正整数")
    if not isinstance(settings.get("format"), str):
        raise ValueError(f"{path}: format 必须为字符串")
    return settings


def _normalize_streams(spec: dict) -> dict:
    """Convert deployment YAML into the stream list and profiles used by drivers."""
    sn = spec["device_sn"]
    if not isinstance(spec.get("driver"), str) or not spec["driver"]:
        raise ValueError(f"{sn}: driver must be a nonempty string")
    streams = spec.get("streams")
    if not isinstance(streams, (dict, list)) or not streams:
        raise ValueError(f"{sn}: streams must contain color or depth")
    names = list(streams)
    if any(n not in ("color", "depth") for n in names) or len(names) != len(set(names)):
        raise ValueError(f"Invalid streams for {sn}: {names!r}")

    if isinstance(streams, dict):
        if any(key in spec for key in ("color", "depth", "align_mode")):
            raise ValueError(f"{sn}: place profiles under streams and align_mode under streams.depth")
        profiles = streams
    else:
        # Older deployments list the enabled names separately from their profiles.
        profiles = {name: spec.get(name) for name in names}

    profiles = {name: _stream_options(settings, name, sn) for name, settings in profiles.items()}
    if profiles.get("color", {}).get("align_mode", "DISABLE") != "DISABLE":
        raise ValueError(f"{sn}: color supports only DISABLE; configure D2C under streams.depth.align_mode")

    depth = profiles.get("depth", {})
    if "align_mode" in depth and "align_mode" in spec and depth["align_mode"] != spec["align_mode"]:
        raise ValueError(f"{sn}: conflicting depth and camera align_mode settings")
    align_mode = depth.get("align_mode", spec.get("align_mode", "DISABLE"))
    if align_mode not in ("DISABLE", "SW_D2C", "HW_D2C"):
        raise ValueError(f"{sn}: unsupported depth align_mode {align_mode!r}")
    if align_mode != "DISABLE" and len(names) != 2:
        raise ValueError(f"{sn}: {align_mode} requires both color and depth")
    return {**spec, **profiles, "streams": names, "align_mode": align_mode}


def camera_specs(config: dict) -> list[dict]:
    """Validate configured cameras and resolve current and legacy stream layouts."""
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
    normalized = []
    for spec in specs:
        sn = spec["device_sn"]
        if not isinstance(sn, str) or not sn.strip() or sn != sn.strip() or sn in seen:
            raise ValueError(f"Invalid or duplicate device_sn: {sn!r}")
        seen.add(sn)
        normalized.append(_normalize_streams(spec))
    return normalized


class CameraService:
    def __init__(self, specs: list[dict], drivers: dict[str, CameraDriver], max_age_ms: int,
                 *, slots: int, lease_timeout_ms: int):
        if type(max_age_ms) is not int or max_age_ms <= 0:
            raise ValueError("snapshot_max_frame_age_ms must be positive")
        self.sessions = {s["device_sn"]: CameraSession(s, max_age_ms, slots, lease_timeout_ms)
                         for s in specs}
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
        previous_error = None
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
                    previous_error = None
                session.transition("offline", str(exc))
                if str(exc) != previous_error:
                    logger.warning("Camera %s offline: %s (retry in %ss, backoff up to 15s)",
                                   session.device_sn, exc, retry)
                    previous_error = str(exc)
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
