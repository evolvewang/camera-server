"""Python API for discovery, RGB-D capture and live video."""
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, replace
from multiprocessing.shared_memory import SharedMemory
from typing import Iterator
import json
import math
import time
from uuid import uuid4

import numpy as np
import zmq

from camera.models import CameraError
from service.video_protocol import PROTOCOL_VERSION, RPC_VERSION


@dataclass(frozen=True)
class DeviceInfo:
    device_sn: str
    state: str
    vendor: str | None
    model: str | None
    configured: bool
    enabled_streams: tuple[str, ...]
    supported_streams: tuple[str, ...] | None
    supports_frameset: bool
    supports_skew_check: bool
    details: dict

    @property
    def transport(self) -> str | None:
        return self.details.get("transport")

    @property
    def active_profiles(self) -> dict:
        return self.details.get("active_profiles", {})

    @property
    def last_seen(self) -> float | None:
        return self.details.get("last_seen")

    @classmethod
    def from_dict(cls, row: dict):
        supported = row.get("supported_streams")
        return cls(row["device_sn"], row["state"], row.get("vendor"), row.get("model"),
                   row["configured"], tuple(row.get("enabled_streams", ())),
                   tuple(supported) if supported is not None else None,
                   row.get("supports_frameset", False), row.get("supports_skew_check", False), row)


@dataclass(frozen=True)
class Frame:
    image: np.ndarray
    metadata: dict

    @property
    def depth_scale(self) -> float | None:
        return self.metadata.get("depth_scale")

    @property
    def stream_type(self) -> str:
        return self.metadata["stream_type"]

    @property
    def device_sn(self) -> str:
        return self.metadata["device_sn"]


@dataclass(frozen=True)
class CaptureResult:
    device_sn: str
    generation: int
    pairing: str
    frameset_id: int | None
    skew_ms: float | None
    clock_domain: str | None
    aligned_to: str | None
    frames: dict[str, Frame]

    @property
    def color(self) -> np.ndarray:
        """OpenCV BGR, uint8."""
        return self.frames["color"].image

    @property
    def depth(self) -> np.ndarray:
        """Sensor depth counts, uint16. Multiply nonzero pixels by depth_scale for mm."""
        return self.frames["depth"].image

    @property
    def depth_scale(self) -> float:
        return self.frames["depth"].depth_scale

    def __iter__(self) -> Iterator[np.ndarray]:
        """Allow image_arr, depth_arr = camera.capture()."""
        for name in ("color", "depth"):
            if name in self.frames:
                yield self.frames[name].image


class _Mapping:
    """NumPy retains this owner as array.base, even after client cache eviction."""

    def __init__(self, name: str, shape: tuple, dtype: np.dtype):
        self.block = SharedMemory(name=name)
        size = math.prod(shape) * dtype.itemsize
        if size > self.block.size:
            self.block.close()
            raise ValueError("Shared image exceeds its mapping")
        view = np.ndarray(shape, dtype, buffer=self.block.buf)
        view.flags.writeable = False
        self.__array_interface__ = view.__array_interface__


class CameraClient:
    """Local client. Each thread should own its client and subscriptions."""

    def __init__(self, device_sn: str = "", control_port: int = 5560, network_timeout_ms: int = 2000):
        if type(network_timeout_ms) is not int or network_timeout_ms <= 0:
            raise ValueError("Expected positive network_timeout_ms")
        self.device_sn = device_sn
        self.endpoint = f"tcp://127.0.0.1:{control_port}"
        self.network_timeout_ms = network_timeout_ms
        self.context = zmq.Context.instance()
        self.closed = False
        self.driver_errors = {}
        self._socket = None
        self._mappings = OrderedDict()

    def _disconnect(self):
        if self._socket is not None:
            self._socket.close(0)
            self._socket = None

    def _rpc(self, op, params, allowance_ms=0):
        if self.closed:
            raise RuntimeError("CameraClient is closed")
        rid = uuid4().hex
        try:
            if self._socket is None:
                self._socket = self.context.socket(zmq.REQ)
                self._socket.setsockopt(zmq.LINGER, 0)
                self._socket.connect(self.endpoint)
            self._socket.send_json({"rpc_version": RPC_VERSION, "request_id": rid, "op": op, "params": params})
            if not self._socket.poll(self.network_timeout_ms + allowance_ms, zmq.POLLIN):
                raise TimeoutError(f"{op}: no response from {self.endpoint}")
            msg = self._socket.recv_json()
        except BaseException:
            self._disconnect()
            raise
        if not isinstance(msg, dict) or msg.get("rpc_version") != RPC_VERSION or msg.get("request_id") != rid:
            raise ValueError("Unexpected local camera RPC response")
        if msg.get("status") == "error":
            raise CameraError(msg["error"]["code"], msg["error"]["message"])
        if msg.get("status") != "ok" or not isinstance(msg.get("result"), dict):
            raise ValueError("Invalid camera RPC response")
        return msg["result"]

    def list_devices(self) -> list[DeviceInfo]:
        """Return discovered and configured devices, including offline cameras."""
        result = self._rpc("list_devices", {})
        self.driver_errors = result["driver_errors"]
        return [DeviceInfo.from_dict(row) for row in result["devices"]]

    def get_device_info(self, sn: str | None = None) -> DeviceInfo:
        """Query current profiles and synchronization capabilities."""
        return DeviceInfo.from_dict(self._rpc("get_device_info", {"device_sn": sn or self.device_sn}))

    def get_status(self, sn: str | None = None) -> dict:
        """Return connection state, latest frame ages and buffer pressure."""
        return self._rpc("get_status", {"device_sn": sn or self.device_sn})

    def _view(self, sn, name, meta):
        h, w = meta["height"], meta["width"]
        color = name == "color"
        if (meta["device_sn"] != sn or meta["stream_type"] != name
                or meta["protocol_version"] != PROTOCOL_VERSION
                or meta["format"] != ("BGR8" if color else "Y16")
                or any(type(v) is not int or v <= 0 for v in (h, w, meta["frame_id"]))):
            raise ValueError("Invalid shared image descriptor")
        if not color:
            scale = meta["depth_scale"]
            if type(scale) not in (int, float) or not 0 < scale < math.inf:
                raise ValueError("Invalid depth scale")
        shape = (h, w, 3) if color else (h, w)
        key = (meta["shm"], shape)
        if key not in self._mappings:
            try:
                owner = _Mapping(meta["shm"], shape, np.dtype(np.uint8 if color else np.uint16))
            except FileNotFoundError as exc:
                raise CameraError("FRAME_EXPIRED", "Frame mapping was retired") from exc
            self._mappings[key] = np.asarray(owner)
            if len(self._mappings) > 24:
                self._mappings.popitem(last=False)
        self._mappings.move_to_end(key)
        return self._mappings[key].view()

    @contextmanager
    def acquire(self, sn: str | None = None, streams: tuple[str, ...] | None = None, *,
                sample: str = "latest", max_skew_ms: float | None = None,
                timeout_ms: int = 1000) -> Iterator[CaptureResult]:
        """Borrow read-only shared arrays for the with block. Default requires aligned RGB-D."""
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= 60000:
            raise ValueError("timeout_ms must be in 1..60000")
        sn = sn or self.device_sn
        names = ("color", "depth") if streams is None else tuple(streams)
        result = self._rpc("capture", {"device_sn": sn, "streams": names, "sample": sample,
                                       "timeout_ms": timeout_ms, "max_skew_ms": max_skew_ms,
                                       "require_color_alignment": streams is None}, timeout_ms)
        try:
            if (result["device_sn"] != sn or len(result["frames"]) != len(names)
                    or (len(names) == 2 and (result["pairing"] != "frameset"
                                             or type(result["frameset_id"]) is not int))):
                raise ValueError("Capture response does not match request")
            if max_skew_ms is not None:
                skew = result.get("skew_ms")
                if type(skew) not in (float, int) or not 0 <= skew <= max_skew_ms or not result.get("clock_domain"):
                    raise ValueError("Missing or invalid acquisition time difference")
            frames = {name: Frame(self._view(sn, name, meta), meta)
                      for name, meta in zip(names, result["frames"])}
            if streams is None and (result["aligned_to"] != "color" or
                                    frames["color"].image.shape[:2] != frames["depth"].image.shape):
                raise ValueError("Expected depth registered to color")
            if time.perf_counter() >= result["expires"]:
                raise CameraError("FRAME_EXPIRED", "Frame lease expired before mapping")
            yield CaptureResult(sn, result["generation"], result["pairing"], result["frameset_id"],
                                result["skew_ms"], result["clock_domain"], result["aligned_to"], frames)
        finally:
            if not self.closed:
                self._rpc("release", {"device_sn": sn, "lease_id": result["lease_id"]})

    def capture(self, sn: str | None = None, streams: tuple[str, ...] | None = None, *,
                sample: str = "latest", max_skew_ms: float | None = None, timeout_ms: int = 1000) -> CaptureResult:
        """Return writable arrays that outlive the client. Default is one aligned BGR-D group."""
        with self.acquire(sn, streams, sample=sample, max_skew_ms=max_skew_ms, timeout_ms=timeout_ms) as shot:
            return _copy(shot)

    def capture_color(self, sn: str | None = None, *, sample: str = "latest", timeout_ms: int = 1000) -> np.ndarray:
        """Return one independent BGR image."""
        return self.capture(sn, ("color",), sample=sample, timeout_ms=timeout_ms).color

    def capture_depth(self, sn: str | None = None, *, sample: str = "latest", timeout_ms: int = 1000) -> np.ndarray:
        """Return one independent raw uint16 depth image."""
        return self.capture(sn, ("depth",), sample=sample, timeout_ms=timeout_ms).depth

    def subscribe(self, sn: str | None = None, streams: tuple[str, ...] | None = None) -> "Subscription":
        """Subscribe to new snapshots from this camera. Omit streams for aligned pairs."""
        sn = sn or self.device_sn
        device = self.get_device_info(sn)
        if not device.configured:
            raise CameraError("NOT_CONFIGURED", sn)
        names = ("color", "depth") if streams is None else tuple(streams)
        if not names or len(set(names)) != len(names) or any(n not in device.enabled_streams for n in names):
            raise CameraError("STREAM_DISABLED", str(names))
        if device.details.get("video_protocol_version") != PROTOCOL_VERSION:
            raise ValueError("Unsupported notification protocol")
        return Subscription(self, sn, None if streams is None else names, device.details["video_port"])

    def close(self) -> None:
        """Close the persistent control connection and release cached mappings."""
        self._disconnect()
        self._mappings.clear()
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def _copy(shot: CaptureResult) -> CaptureResult:
    frames = {name: Frame(frame.image.copy(), frame.metadata) for name, frame in shot.frames.items()}
    return replace(shot, frames=frames)


class Subscription:
    """Use notices as wakeups. Never read pixels without a fresh lease."""

    def __init__(self, client: CameraClient, sn: str, streams: tuple[str, ...] | None, port: int):
        self.client = client
        self.sn = sn
        self.streams = streams
        self.last = None
        self.socket = client.context.socket(zmq.SUB)
        try:
            self.socket.setsockopt(zmq.LINGER, 0)
            self.socket.setsockopt(zmq.RCVHWM, 2)
            self.socket.setsockopt(zmq.SUBSCRIBE, sn.encode())
            self.socket.connect(f"tcp://127.0.0.1:{port}")
        except BaseException:
            self.close()
            raise

    @contextmanager
    def acquire(self, timeout_ms: int = 1000) -> Iterator[CaptureResult]:
        """Borrow a new single image or complete group without copying pixels."""
        if type(timeout_ms) is not int or timeout_ms <= 0:
            raise ValueError("Expected a positive timeout")
        deadline = time.perf_counter() + timeout_ms / 1000
        while True:
            remaining = math.ceil((deadline - time.perf_counter()) * 1000)
            if remaining <= 0 or not self.socket.poll(remaining, zmq.POLLIN):
                raise TimeoutError(f"Video receive timed out: {self.sn}")
            topic, payload = self.socket.recv_multipart()
            if topic != self.sn.encode():
                continue
            notice = json.loads(payload)
            if notice.get("protocol_version") != PROTOCOL_VERSION:
                raise ValueError("Invalid notification protocol")
            if self.streams is None or len(self.streams) == 2:
                if not notice["frameset_id"]:
                    continue
            elif self.streams[0] not in notice["frames"]:
                continue
            with self.client.acquire(self.sn, self.streams) as shot:
                key = tuple((f.metadata["shm"], f.metadata["frame_id"]) for f in shot.frames.values())
                if self.last == key:
                    continue
                self.last = key
                yield shot
                return

    def receive(self, timeout_ms: int = 1000) -> CaptureResult:
        """Wait for a new frame or pair and return independent writable arrays."""
        with self.acquire(timeout_ms) as shot:
            return _copy(shot)

    def close(self) -> None:
        self.socket.close(0)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
