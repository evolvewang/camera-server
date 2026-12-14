"""Python API for discovery, RGB-D capture and live video."""
from dataclasses import dataclass, field
import json
import math
import time
from uuid import uuid4

import cv2
import numpy as np
import zmq

from camera.models import CameraError
from service.frame_codec import decode_frame
from service.video_protocol import PROTOCOL_VERSION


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


@dataclass(frozen=True)
class RGBDFrame:
    """One SDK frameset. RGB is uint8 and depth is uint16 on the same pixel grid."""

    device_sn: str
    generation: int
    frameset_id: int
    skew_ms: float | None
    clock_domain: str | None
    rgb: np.ndarray
    depth: np.ndarray
    depth_scale: float  # Millimetres per depth unit.
    frame_metadata: dict[str, dict] = field(default_factory=dict)


class Subscription:
    """Receive one decoded frame per call. A subscription belongs to one thread."""

    def __init__(self, context, endpoint, sn, streams):
        self.sn = sn
        self.streams = tuple(streams)
        self.socket = context.socket(zmq.SUB)
        try:
            self.socket.setsockopt(zmq.LINGER, 0)
            self.socket.setsockopt(zmq.RCVHWM, 2)
            self.socket.setsockopt(zmq.SUBSCRIBE, sn.encode())
            self.socket.connect(endpoint)
        except BaseException:
            self.close()
            raise

    def receive(self, timeout_ms: int = 1000) -> Frame:
        if type(timeout_ms) is not int or timeout_ms <= 0:
            raise ValueError("Expected a positive timeout")
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            remaining = math.ceil((deadline - time.monotonic()) * 1000)
            if remaining <= 0 or not self.socket.poll(remaining, zmq.POLLIN):
                raise TimeoutError(f"Video receive timed out: {self.sn}")
            parts = self.socket.recv_multipart()
            if parts[0] != self.sn.encode():
                continue
            if len(parts) != 3:
                raise ValueError("Invalid video multipart response")
            meta = json.loads(parts[1])
            if (not isinstance(meta, dict) or meta.get("device_sn") != self.sn
                    or meta.get("protocol_version") != PROTOCOL_VERSION
                    or meta.get("stream_type") not in ("color", "depth")):
                raise ValueError("Video metadata does not match subscription")
            if meta.get("stream_type") not in self.streams:
                continue
            return Frame(decode_frame(meta, parts[2], self.sn), meta)

    def close(self) -> None:
        self.socket.close(0)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class CameraClient:
    """Control client for a camera host. Close subscriptions via their context manager."""

    def __init__(self, host: str, control_port: int = 5560, network_timeout_ms: int = 2000):
        if type(network_timeout_ms) is not int or network_timeout_ms <= 0:
            raise ValueError("Expected positive network_timeout_ms")
        self.host = host
        self.endpoint = f"tcp://{host}:{control_port}"
        self.network_timeout_ms = network_timeout_ms
        self.context = zmq.Context.instance()
        self.closed = False
        self.driver_errors = {}

    def _rpc(self, op, params, allowance_ms=0):
        if self.closed:
            raise RuntimeError("CameraClient is closed")
        rid = uuid4().hex
        with self.context.socket(zmq.REQ) as sock:
            sock.setsockopt(zmq.LINGER, 0)
            sock.connect(self.endpoint)
            sock.send_json({"rpc_version": 1, "request_id": rid, "op": op, "params": params})
            if not sock.poll(self.network_timeout_ms + allowance_ms, zmq.POLLIN):
                raise TimeoutError(f"{op}: no response from {self.endpoint}")
            parts = sock.recv_multipart()
        msg = json.loads(parts[0])
        if not isinstance(msg, dict) or msg.get("rpc_version") != 1 or msg.get("request_id") != rid:
            raise ValueError("Unexpected camera RPC response")
        if msg.get("status") == "error":
            err = msg["error"]
            raise CameraError(err["code"], err["message"])
        if msg.get("status") != "ok" or not isinstance(msg.get("result"), dict):
            raise ValueError("Invalid camera RPC response")
        if op not in ("capture", "get_rgbd_frame") and len(parts) != 1:
            raise ValueError("Unexpected image parts in query result")
        return msg["result"], parts[1:]

    def list_devices(self) -> list[DeviceInfo]:
        """Return discovered and configured devices, including offline cameras."""
        result, _ = self._rpc("list_devices", {})
        self.driver_errors = result["driver_errors"]
        return [DeviceInfo.from_dict(row) for row in result["devices"]]

    def get_device_info(self, sn: str) -> DeviceInfo:
        result, _ = self._rpc("get_device_info", {"device_sn": sn})
        return DeviceInfo.from_dict(result)

    def get_status(self, sn: str) -> dict:
        result, _ = self._rpc("get_status", {"device_sn": sn})
        return result

    def capture(self, sn: str, streams, *, sample: str = "latest", pairing: str | None = None,
                max_skew_ms: float | None = None, timeout_ms: int = 1000) -> CaptureResult:
        """Dual-stream capture defaults to one SDK frameset; next waits for new members."""
        return self._request_capture("capture", sn, list(streams), sample, pairing, max_skew_ms, timeout_ms)

    def get_rgbd_frame(self, sn: str, *, sample: str = "latest", max_skew_ms: float | None = None,
                       timeout_ms: int = 1000) -> RGBDFrame:
        """Return aligned RGB and depth from one fresh frameset. Use next to wait for new members."""
        shot = self._request_capture("get_rgbd_frame", sn, ("color", "depth"), sample, "frameset",
                                     max_skew_ms, timeout_ms)
        color = shot.frames["color"].image
        depth = shot.frames["depth"]
        if shot.aligned_to != "color" or color.shape[:2] != depth.image.shape:
            raise ValueError("RGB-D response is not aligned to the color pixel grid")
        return RGBDFrame(sn, shot.generation, shot.frameset_id, shot.skew_ms, shot.clock_domain,
                         cv2.cvtColor(color, cv2.COLOR_BGR2RGB), depth.image, depth.depth_scale,
                         {name: frame.metadata for name, frame in shot.frames.items()})

    def _request_capture(self, op, sn, names, sample, pairing, max_skew_ms, timeout_ms) -> CaptureResult:
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= 60000:
            raise ValueError("timeout_ms must be in 1..60000")
        params = {"device_sn": sn, "sample": sample, "max_skew_ms": max_skew_ms, "timeout_ms": timeout_ms}
        if op == "capture":
            params.update(streams=names, pairing=pairing)
        result, images = self._rpc(op, params, timeout_ms)
        metadata = result["frames"]
        expected = pairing or ("frameset" if len(names) == 2 else "independent")
        if (result["device_sn"] != sn or len(metadata) != len(images) or len(images) != len(names)
                or result.get("pairing") != expected
                or (expected == "frameset" and type(result.get("frameset_id")) is not int)):
            raise ValueError("Capture response does not match request")
        if max_skew_ms is not None:
            skew = result.get("skew_ms")
            if type(skew) not in (float, int) or not 0 <= skew <= max_skew_ms or not result.get("clock_domain"):
                raise ValueError("Capture did not satisfy the requested skew")
        frames = {}
        for name, meta, image in zip(names, metadata, images):
            if meta["stream_type"] != name:
                raise ValueError("Unexpected stream order")
            frames[name] = Frame(decode_frame(meta, image, sn), meta)
        return CaptureResult(sn, result["generation"], expected, result["frameset_id"],
                             result["skew_ms"], result["clock_domain"], result["aligned_to"], frames)

    def subscribe(self, sn: str, streams) -> Subscription:
        """Open a SUB socket for selected streams on the camera host."""
        names = tuple(streams)
        info = self.get_device_info(sn)
        if not info.configured:
            raise CameraError("NOT_CONFIGURED", sn)
        if not names or any(n not in info.enabled_streams for n in names):
            raise CameraError("STREAM_DISABLED", str(names))
        if info.details.get("video_protocol_version") != PROTOCOL_VERSION:
            raise ValueError("Unsupported video protocol")
        port = info.details["video_port"]
        return Subscription(self.context, f"tcp://{self.host}:{port}", sn, names)

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def check_camera(host: str, device_sn: str, timeout_ms: int) -> None:
    """List cameras, capture one new sample and receive one live frame."""
    from core.logger import get_logger

    logger = get_logger(__name__)
    with CameraClient(host) as client:
        devices = client.list_devices()
        for device in devices:
            logger.info("Device %s: vendor=%s model=%s state=%s streams=%s",
                        device.device_sn, device.vendor, device.model, device.state, device.enabled_streams)
        if client.driver_errors:
            logger.warning("Device discovery errors: %s", client.driver_errors)
        candidates = [d for d in devices if d.state == "ready"
                      and (not device_sn or device_sn == d.device_sn)]
        if len(candidates) != 1:
            logger.info("Expected one ready camera; found %d. Select device_sn when several are ready.",
                        len(candidates))
            return
        device = candidates[0]
        shot = client.capture(device.device_sn, device.enabled_streams, sample="next", timeout_ms=timeout_ms)
        logger.info("Snapshot: SN=%s group=%s skew_ms=%s clock=%s aligned_to=%s",
                    shot.device_sn, shot.frameset_id, shot.skew_ms, shot.clock_domain, shot.aligned_to)
        for name, frame in shot.frames.items():
            logger.info("%s: shape=%s dtype=%s depth_scale=%s", name, frame.image.shape,
                        frame.image.dtype, frame.depth_scale)
        with client.subscribe(device.device_sn, device.enabled_streams) as stream:
            frame = stream.receive(timeout_ms)
            logger.info("Video: SN=%s stream=%s ID=%s", frame.device_sn, frame.stream_type, frame.metadata["frame_id"])


if __name__ == "__main__":
    host = "127.0.0.1"
    device_sn = ""
    timeout_ms = 3000
    check_camera(host, device_sn, timeout_ms)
