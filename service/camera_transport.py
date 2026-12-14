"""ZeroMQ endpoints for camera discovery, capture and streaming."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import threading

import zmq

from camera.models import CameraError
from core.logger import get_logger
from service.camera_service import CameraService
from service.frame_codec import encode_frame
from service.video_protocol import SNAPSHOT_PROTOCOL_VERSION

logger = get_logger(__name__)
RPC_VERSION = 1
LEGACY_ERRORS = {
    "NOT_CONFIGURED": "DEVICE_MISMATCH", "DEVICE_NOT_FOUND": "DEVICE_MISMATCH",
    "STREAM_DISABLED": "STREAM_UNAVAILABLE", "STREAM_UNSUPPORTED": "STREAM_UNAVAILABLE",
    "DEVICE_OFFLINE": "NO_FRAME", "FRAME_STALE": "NO_FRAME",
}


def json_bytes(value: dict) -> bytes:
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode()


def envelope(legacy, rid, result=None, error=None):
    if legacy:
        base = {"protocol_version": SNAPSHOT_PROTOCOL_VERSION}
    else:
        base = {"rpc_version": RPC_VERSION, "request_id": rid}
    if error:
        code = LEGACY_ERRORS.get(error.code, error.code) if legacy else error.code
        return {**base, "status": "error", "error": {"code": code, "message": str(error)}}
    return {**base, "status": "ok", **(result if legacy else {"result": result})}


class CameraTransport:
    """Own sockets on their worker threads; never wait for a camera on the RPC loop."""

    def __init__(self, service: CameraService, settings: dict, quality: int, context=None):
        if type(quality) is not int or not 1 <= quality <= 100:
            raise ValueError("jpeg_quality must be 1..100")
        if type(settings["send_hwm"]) is not int or settings["send_hwm"] <= 0:
            raise ValueError("send_hwm must be positive")
        self.service = service
        self.settings = {"control_endpoint": "tcp://0.0.0.0:5560", **settings}
        self.quality = quality
        self.context = context
        self._owns_context = context is None
        self._stop = threading.Event()
        self._threads = []
        self.error = None
        self.video_port = None
        self.bound_endpoints = {}

    def start(self) -> None:
        if self._threads:
            return
        self.error = None
        self._stop.clear()
        self.bound_endpoints.clear()
        if self.context is None:
            self.context = zmq.Context()
        try:
            for target in (self._publish, self._requests):
                ready = threading.Event()
                worker = threading.Thread(target=self._worker, args=(target, ready), daemon=True)
                self._threads.append(worker)
                worker.start()
                if not ready.wait(5):
                    raise TimeoutError("ZMQ endpoint did not start")
                if self.error is not None:
                    raise RuntimeError("ZMQ endpoint failed to start") from self.error
        except BaseException:
            self.stop()
            raise

    def _worker(self, target, ready):
        try:
            target(ready)
        except Exception as exc:
            self.error = exc
            self._stop.set()
            logger.exception("Camera transport stopped")
        finally:
            ready.set()

    def stop(self) -> None:
        self._stop.set()
        for worker in self._threads:
            worker.join(5)
        self._threads = [worker for worker in self._threads if worker.is_alive()]
        if self._threads:
            raise RuntimeError("Camera transport did not stop")
        if self._owns_context and self.context is not None:
            self.context.term()
            self.context = None

    def _publish(self, ready):
        previous = {}
        with self.context.socket(zmq.PUB) as pub:
            pub.setsockopt(zmq.LINGER, 0)
            pub.setsockopt(zmq.SNDHWM, self.settings["send_hwm"])
            pub.bind(self.settings["publisher_endpoint"])
            endpoint = pub.getsockopt_string(zmq.LAST_ENDPOINT)
            self.bound_endpoints["publisher_endpoint"] = endpoint
            if endpoint.startswith("tcp://"):
                self.video_port = int(endpoint.rsplit(":", 1)[1])
            ready.set()
            while not self._stop.is_set():
                sent = False
                for sn, session in self.service.sessions.items():
                    for name in session.stream_types:
                        generation = session.generation
                        packet = session.get_frame_packet(name)
                        if packet is None or previous.get((sn, name)) == packet.frame_id:
                            continue
                        previous[sn, name] = packet.frame_id
                        try:
                            meta, data = encode_frame(sn, name, packet, self.quality)
                        except ValueError as exc:
                            logger.warning("Cannot encode %s/%s: %s", sn, name, exc)
                            continue
                        if session.generation == generation and session.get_frame_packet(name) is not None:
                            pub.send_multipart([sn.encode(), json_bytes(meta), data])
                            sent = True
                if not sent:
                    self._stop.wait(0.005)

    def _requests(self, ready):
        pending = {}
        counts = Counter()
        workers = max(2, min(32, 2 * len(self.service.sessions)))
        with (ThreadPoolExecutor(max_workers=workers) as pool,
              self.context.socket(zmq.ROUTER) as control, self.context.socket(zmq.ROUTER) as legacy):
            poller = zmq.Poller()
            for sock, key in ((control, "control_endpoint"), (legacy, "snapshot_endpoint")):
                sock.setsockopt(zmq.LINGER, 0)
                sock.bind(self.settings[key])
                self.bound_endpoints[key] = sock.getsockopt_string(zmq.LAST_ENDPOINT)
                poller.register(sock, zmq.POLLIN)
            ready.set()
            try:
                while not self._stop.is_set():
                    for sock, _ in poller.poll(10):
                        parts = sock.recv_multipart()
                        if len(parts) < 2 or parts[1] != b"":
                            continue
                        route = parts[:2]
                        old = sock is legacy
                        rid = None
                        try:
                            if len(parts) != 3:
                                raise CameraError("INVALID_REQUEST", "Expected one JSON part")
                            req = json.loads(parts[2].decode("utf-8"))
                            if not isinstance(req, dict):
                                raise CameraError("INVALID_REQUEST", "Expected JSON object")
                            rid = req.get("request_id") if isinstance(req.get("request_id"), str) else None
                            op, params = self._parse(req, old)
                            if op in ("capture", "get_rgbd_frame"):
                                session = self.service.session(params["device_sn"])
                                args = {k: v for k, v in params.items() if k != "device_sn"}
                                aligned_rgbd = op == "get_rgbd_frame"
                                if aligned_rgbd:
                                    if args.keys() - {"sample", "max_skew_ms", "timeout_ms"}:
                                        raise CameraError("INVALID_REQUEST", "Unexpected get_rgbd_frame parameter")
                                    args.update(streams=("color", "depth"), pairing="frameset")
                                capture = session.begin(**args, require_color_alignment=aligned_rgbd)
                                sn = session.device_sn
                                if counts[sn] >= 2 or len(pending) >= workers:
                                    raise CameraError("BUSY", "Capture slots in use")
                                future = pool.submit(self._encode_capture, session, capture)
                                pending[future] = (sock, route, old, rid, session, capture.generation)
                                counts[sn] += 1
                            else:
                                result = self._query(op, params)
                                self._reply(sock, route, [json_bytes(envelope(old, rid, result))])
                        except (UnicodeError, ValueError, KeyError, TypeError, RecursionError) as exc:
                            self._fail(sock, route, old, rid, CameraError("INVALID_REQUEST", str(exc)))
                        except CameraError as exc:
                            self._fail(sock, route, old, rid, exc)
                    for future in list(pending):
                        if not future.done():
                            continue
                        sock, route, old, rid, session, generation = pending.pop(future)
                        counts[session.device_sn] -= 1
                        try:
                            result, images = future.result()
                            if session.generation != generation:
                                raise CameraError("DEVICE_OFFLINE", "Connection changed")
                            if old:
                                result = {"device_sn": session.device_sn, "frames": result["frames"]}
                            self._reply(sock, route, [json_bytes(envelope(old, rid, result)), *images])
                        except CameraError as exc:
                            self._fail(sock, route, old, rid, exc)
                        except Exception as exc:
                            logger.exception("Capture failed for %s", session.device_sn)
                            self._fail(sock, route, old, rid, CameraError("INTERNAL_ERROR", str(exc)))
            finally:
                self._stop.set()
                for session in self.service.sessions.values():
                    with session.condition:
                        session.condition.notify_all()
                for future in pending:
                    future.cancel()

    @staticmethod
    def _parse(req, old):
        if old:
            if type(req.get("protocol_version")) is not int or req["protocol_version"] != SNAPSHOT_PROTOCOL_VERSION:
                raise CameraError("INVALID_REQUEST", "Invalid snapshot version")
            return "capture", {"device_sn": req.get("device_sn"), "streams": req.get("stream_types"),
                               "pairing": "independent"}
        if (type(req.get("rpc_version")) is not int or req["rpc_version"] != RPC_VERSION
                or not isinstance(req.get("request_id"), str) or not req["request_id"]
                or not isinstance(req.get("params"), dict) or not isinstance(req.get("op"), str)):
            raise CameraError("INVALID_REQUEST", "Invalid RPC envelope")
        return req["op"], req["params"]

    def _query(self, op, params):
        if op == "list_devices" and not params:
            result = self.service.list_devices()
            return {**result, "video_port": self.video_port, "video_protocol_version": 2}
        if op == "get_device_info":
            return {**self.service.get_device_info(params["device_sn"]), "video_port": self.video_port,
                    "video_protocol_version": 2}
        if op == "get_status":
            return self.service.get_status(params["device_sn"])
        raise CameraError("INVALID_REQUEST", f"Unknown query or arguments: {op}")

    def _encode_capture(self, session, request):
        result, packets = session.capture(request, self._stop)
        metadata = []
        images = []
        for name, packet in packets.items():
            meta, data = encode_frame(session.device_sn, name, packet, self.quality)
            metadata.append(meta)
            images.append(data)
        return {**result, "frames": metadata}, images

    @staticmethod
    def _reply(sock, route, parts):
        try:
            sock.send_multipart([*route, *parts], flags=zmq.DONTWAIT)
        except zmq.Again:
            logger.warning("Dropping response to stalled client")

    def _fail(self, sock, route, old, rid, error):
        self._reply(sock, route, [json_bytes(envelope(old, rid, error=error))])
