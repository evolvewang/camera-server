"""One physical connection and its read-only frame store."""
import math
import threading
import time
from dataclasses import dataclass

from camera.models import CameraError, Sample
from service.shared_frames import Packet, SharedFrames


@dataclass(frozen=True)
class CaptureRequest:
    streams: tuple[str, ...]
    pairing: str
    next_frame: bool
    skew: float | None
    deadline: float
    generation: int
    baseline: dict[str, int]
    require_color_alignment: bool = False


class CameraSession:
    def __init__(self, spec: dict, max_age_ms: int, slots: int, lease_timeout_ms: int):
        self.spec = spec
        self.device_sn = spec["device_sn"]
        self.stream_types = tuple(spec["streams"])
        self.max_age = max_age_ms / 1000
        self.lock = threading.RLock()
        self.buffers = SharedFrames(self.stream_types, slots, lease_timeout_ms)
        self.on_change = None
        self.generation = 0
        self.state = "connecting"
        self.last_error = None
        self.info = {}
        self.latest = {}
        self.group = {}
        self.frame_ids = dict.fromkeys(self.stream_types, 0)
        self.group_id = 0
        self.changed_at = time.time()

    def transition(self, state: str, error: str | None = None) -> None:
        with self.lock:
            self.generation += 1
            self.latest.clear()
            self.group.clear()
            self.buffers.close()
            self.group_id = 0
            self.state = state
            self.last_error = error
            self.changed_at = time.time()
            if self.on_change:
                self.on_change()

    def opened(self, generation: int, info: dict) -> None:
        with self.lock:
            if self.generation == generation:
                self.info = dict(info)
                self.state = "warming_up"
                self.changed_at = time.time()

    def deliver(self, generation: int, sample: Sample) -> None:
        with self.lock:
            if generation != self.generation:
                return
            received, timestamp = time.perf_counter(), time.time()
            members = {}
            fresh = {}
            for name, raw in sample.frames.items():
                if name not in self.frame_ids:
                    continue
                previous = self.latest.get(name)
                if previous is None or raw.sequence > previous.source_seq:
                    fresh[name] = raw
                elif raw.sequence == previous.source_seq:
                    members[name] = previous
            protected = {p.slot for p in (*self.latest.values(), *self.group.values())}
            slots = self.buffers.write(fresh, protected)
            if slots is None:
                return
            for name, raw in fresh.items():
                self.frame_ids[name] += 1
                packet = Packet(slots[name], self.frame_ids[name], timestamp, received, raw.image.shape,
                                raw.sequence, raw.depth_scale, raw.device_ms, raw.clock)
                self.latest[name] = members[name] = packet
            if sample.grouped and members.keys() == {"color", "depth"}:
                if any(self.group.get(n) is not p for n, p in members.items()):
                    self.group_id += 1
                    self.group = members
            if len(self.latest) == len(self.stream_types):
                self.state = "ready"
            if self.on_change:
                self.on_change()

    def _group_timing(self) -> tuple[float | None, str | None]:
        """Use only comparable device timestamps from this connection's current group."""
        if not self.group or not self.info.get("supports_skew_check"):
            return None, None
        color, depth = self.group["color"], self.group["depth"]
        if not color.clock or color.clock != depth.clock:
            return None, None
        if any(t is None or not math.isfinite(t) for t in (color.device_ms, depth.device_ms)):
            return None, None
        return abs(color.device_ms - depth.device_ms), color.clock

    def describe(self) -> dict:
        with self.lock:
            online = self.state in ("warming_up", "ready")
            return {**self.info, "device_sn": self.device_sn, "driver": self.spec["driver"],
                    "enabled_streams": list(self.stream_types), "state": self.state,
                    "supports_frameset": online and self.info.get("supports_frameset", False),
                    "supports_skew_check": online and self._group_timing()[0] is not None,
                    "aligned_to": self.info.get("aligned_to") if online else None,
                    "active_profiles": self.info.get("active_profiles", {}) if online else {}}

    def status(self) -> dict:
        with self.lock:
            self.buffers.expire()
            now = time.perf_counter()
            streams = {}
            for name in self.stream_types:
                packet = self.latest.get(name)
                streams[name] = {"last_frame_id": packet.frame_id if packet else None,
                                 "last_frame_age_ms": (now - packet.received) * 1000 if packet else None}
            return {"device_sn": self.device_sn, "generation": self.generation, "state": self.state,
                    "last_error": self.last_error, "streams": streams, "connection_changed_at": self.changed_at,
                    "dropped_samples": self.buffers.dropped, "active_leases": len(self.buffers.leases)}

    def notification(self) -> dict:
        """Return only publication counters. Readers must obtain a lease via RPC."""
        with self.lock:
            return {"generation": self.generation, "frameset_id": self.group_id,
                    "frames": {name: p.frame_id for name, p in self.latest.items()}}

    def release(self, token: str) -> None:
        with self.lock:
            self.buffers.release(token)

    def begin(self, streams, sample="latest", pairing=None, max_skew_ms=None,
              timeout_ms=1000, *, require_color_alignment=False) -> CaptureRequest:
        if type(require_color_alignment) is not bool:
            raise CameraError("INVALID_REQUEST", "Expected boolean require_color_alignment")
        if (not isinstance(streams, (list, tuple)) or not streams or
                any(n not in ("color", "depth") for n in streams) or len(set(streams)) != len(streams)):
            raise CameraError("INVALID_REQUEST", "streams must contain unique color/depth names")
        dual = len(streams) == 2
        if pairing is None:
            pairing = "frameset" if dual else "independent"
        if (sample not in ("latest", "next") or pairing not in ("independent", "frameset")
                or (pairing == "frameset" and not dual)
                or type(timeout_ms) is not int or not 0 < timeout_ms <= 60000):
            raise CameraError("INVALID_REQUEST", "Invalid sampling mode, pairing or timeout (1..60000 ms)")
        if max_skew_ms is not None and (
            pairing != "frameset" or type(max_skew_ms) not in (int, float)
            or not 0 <= max_skew_ms < math.inf
        ):
            raise CameraError("INVALID_REQUEST", "max_skew_ms requires frameset and a finite nonnegative value")
        with self.lock:
            if self.state not in ("ready", "warming_up"):
                raise CameraError("DEVICE_OFFLINE", self.last_error or self.state)
            for name in streams:
                supported = self.info.get("supported_streams")
                if supported is not None and name not in supported:
                    raise CameraError("STREAM_UNSUPPORTED", name)
                if name not in self.stream_types:
                    raise CameraError("STREAM_DISABLED", name)
            if pairing == "frameset" and not self.info.get("supports_frameset"):
                raise CameraError("SYNC_UNSUPPORTED", "Device cannot provide a trusted frameset")
            if max_skew_ms is not None and not self.info.get("supports_skew_check"):
                raise CameraError("SYNC_UNSUPPORTED", "No comparable acquisition clocks")
            if require_color_alignment and (pairing != "frameset" or self.info.get("aligned_to") != "color"):
                raise CameraError("ALIGNMENT_UNAVAILABLE", "Set streams.depth.align_mode to SW_D2C or HW_D2C")
            return CaptureRequest(tuple(streams), pairing, sample == "next", max_skew_ms,
                                  time.perf_counter() + timeout_ms / 1000, self.generation, self.frame_ids.copy(),
                                  require_color_alignment)

    def try_capture(self, request: CaptureRequest) -> dict | None:
        """Return a leased snapshot, or None while a next-frame request is pending."""
        with self.lock:
            if request.generation != self.generation:
                raise CameraError("DEVICE_OFFLINE", "Connection changed while capturing")
            now = time.perf_counter()
            if request.next_frame and now >= request.deadline:
                raise CameraError("CAPTURE_TIMEOUT", "No matching new sample before deadline")
            grouped = request.pairing == "frameset"
            source = self.group if grouped else self.latest
            if any(n not in source for n in request.streams):
                if request.next_frame:
                    return None
                raise CameraError("NO_FRAME", "Requested sample is incomplete")
            packets = {name: source[name] for name in request.streams}
            if request.next_frame and any(p.frame_id <= request.baseline[n] for n, p in packets.items()):
                return None
            if any(now - p.received > self.max_age for p in packets.values()):
                if request.next_frame:
                    return None
                raise CameraError("FRAME_STALE", "Sample exceeded maximum age")
            skew = clock = None
            if grouped:
                if request.require_color_alignment and packets["color"].shape[:2] != packets["depth"].shape:
                    raise CameraError("ALIGNMENT_UNAVAILABLE", "Depth and color output dimensions differ")
                skew, clock = self._group_timing()
                if request.skew is not None:
                    if skew is None:
                        raise CameraError("SYNC_UNSUPPORTED", "Missing common acquisition timestamps")
                    if skew > request.skew:
                        if request.next_frame:
                            return None
                        raise CameraError("SKEW_EXCEEDED", f"Measured {skew} ms")
            frames = [p.describe(self.device_sn, n) for n, p in packets.items()]
            token, deadline = self.buffers.acquire(packets)
            return {"device_sn": self.device_sn, "generation": self.generation, "frames": frames,
                    "pairing": request.pairing, "skew_ms": skew, "clock_domain": clock,
                    "aligned_to": self.info.get("aligned_to"), "lease_id": token, "expires": deadline,
                    "frameset_id": self.group_id if grouped else None}
