"""One local ZeroMQ event loop for metadata, frame leases and update notifications."""
import json
import math
import socket
import threading
import time

import zmq

from camera.models import CameraError
from core.logger import get_logger
from service.camera_service import CameraService
from service.video_protocol import PROTOCOL_VERSION, RPC_VERSION

logger = get_logger(__name__)


class CameraTransport:
    """Pixels never enter a socket. Camera workers wake the poller after publication."""

    def __init__(self, service: CameraService, settings: dict):
        for key in ("control_endpoint", "publisher_endpoint"):
            address, _, port = settings[key].rpartition(":")
            if address != "tcp://127.0.0.1" or not (port == "*" or port.isdecimal() and 0 < int(port) <= 65535):
                raise ValueError(f"{key} must bind to 127.0.0.1")
        if type(settings["send_hwm"]) is not int or settings["send_hwm"] <= 0:
            raise ValueError("send_hwm must be positive")
        self.service = service
        self.settings = settings
        self.bound_endpoints = {}
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread = None
        self.error = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self.error = None
        self._stop.clear()
        self._ready.clear()
        self._read, self._write = socket.socketpair()
        for sock in (self._read, self._write):
            sock.setblocking(False)
            if sock.family == socket.AF_INET:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        for session in self.service.sessions.values():
            with session.lock:
                session.on_change = self._wake
        self._thread = threading.Thread(target=self._worker, name="CameraTransport", daemon=True)
        self._thread.start()
        if not self._ready.wait(5) or self.error is not None:
            self.stop()
            raise RuntimeError("Camera transport failed to bind") from self.error

    def _wake(self):
        try:
            self._write.send(b"x")
        except BlockingIOError:
            pass  # A pending wakeup already covers the newest frame.

    def stop(self) -> None:
        if self._thread is None:
            return
        self._stop.set()
        self._wake()
        self._thread.join(5)
        if self._thread.is_alive():
            raise RuntimeError("Camera transport did not stop")
        for session in self.service.sessions.values():
            with session.lock:
                session.on_change = None
        self._read.close()
        self._write.close()
        self._thread = None

    def _worker(self):
        try:
            with (zmq.Context() as ctx, ctx.socket(zmq.ROUTER) as control, ctx.socket(zmq.PUB) as pub):
                pub.setsockopt(zmq.SNDHWM, self.settings["send_hwm"])
                for sock, key in ((control, "control_endpoint"), (pub, "publisher_endpoint")):
                    sock.setsockopt(zmq.LINGER, 0)
                    sock.bind(self.settings[key])
                    self.bound_endpoints[key] = sock.getsockopt_string(zmq.LAST_ENDPOINT)
                self.video_port = int(self.bound_endpoints["publisher_endpoint"].rsplit(":", 1)[1])
                self._serve(control, pub)
        except Exception as exc:
            self.error = exc
            logger.exception("Camera transport stopped")
        finally:
            self._ready.set()

    @staticmethod
    def _reply(sock, route, rid, result=None, error=None):
        msg = {"rpc_version": RPC_VERSION, "request_id": rid}
        if error is not None:
            msg.update(status="error", error={"code": error.code, "message": str(error)})
        else:
            msg.update(status="ok", result=result)
        try:
            sock.send_multipart([route, b"", json.dumps(msg, allow_nan=False).encode()], zmq.DONTWAIT)
        except zmq.Again:
            logger.warning("Stalled control client, dropping response")

    def _serve(self, control, pub):
        poller = zmq.Poller()
        poller.register(control, zmq.POLLIN)
        poller.register(self._read.fileno(), zmq.POLLIN)
        pending = {}
        previous = {}
        self._ready.set()
        while not self._stop.is_set():
            wait = None
            if pending:
                deadline = min(req.deadline for _, _, req in pending.values())
                wait = max(0, math.ceil((deadline - time.perf_counter()) * 1000))
            events = dict(poller.poll(wait))
            if self._stop.is_set():
                break
            if self._read.fileno() in events:
                self._read.recv(65536)
                for sn, session in self.service.sessions.items():
                    head = session.notification()
                    if head == previous.get(sn):
                        continue
                    previous[sn] = head
                    if head["frames"]:
                        notice = {"protocol_version": PROTOCOL_VERSION, **head}
                        pub.send_multipart([sn.encode(), json.dumps(notice).encode()])
            for route, (rid, session, req) in list(pending.items()):
                try:
                    result = session.try_capture(req)
                    if result is None:
                        continue
                    self._reply(control, route, rid, result)
                except CameraError as exc:
                    self._reply(control, route, rid, error=exc)
                del pending[route]
            if control in events:
                self._request(control, pending)
        for route, (rid, _, _) in pending.items():
            self._reply(control, route, rid, error=CameraError("SERVICE_STOPPED", "Camera service stopped"))

    def _request(self, sock, pending):
        parts = sock.recv_multipart()
        if len(parts) < 2 or parts[1] != b"":
            return
        route, rid = parts[0], None
        try:
            if len(parts) != 3:
                raise ValueError("Expected a single JSON request")
            request = json.loads(parts[2])
            if (not isinstance(request, dict) or type(request.get("rpc_version")) is not int
                    or request["rpc_version"] != RPC_VERSION):
                raise ValueError("Expected local camera RPC v2")
            rid = request.get("request_id")
            params = request.get("params")
            if not isinstance(rid, str) or not rid or not isinstance(params, dict):
                rid = None
                raise ValueError("Invalid request ID or parameters")
            op = request["op"]
            if op == "capture":
                session = self.service.session(params.pop("device_sn"))
                req = session.begin(**params)
                if req.next_frame:
                    if route in pending or len(pending) >= 128:
                        raise CameraError("BUSY", "Too many pending captures")
                    pending[route] = (rid, session, req)
                    return
                result = session.try_capture(req)
            elif op == "release":
                token = params["lease_id"]
                if not isinstance(token, str):
                    raise ValueError("Invalid lease")
                self.service.session(params["device_sn"]).release(token)
                result = {}
            elif op == "get_status":
                result = self.service.get_status(params["device_sn"])
            elif op in ("list_devices", "get_device_info"):
                result = (self.service.list_devices() if op == "list_devices"
                          else self.service.get_device_info(params["device_sn"]))
                result.update(video_port=self.video_port, video_protocol_version=PROTOCOL_VERSION)
            else:
                raise ValueError("Unknown operation")
            self._reply(sock, route, rid, result)
        except CameraError as exc:
            self._reply(sock, route, rid, error=exc)
        except (TypeError, ValueError, KeyError, RecursionError, OverflowError) as exc:
            self._reply(sock, route, rid, error=CameraError("INVALID_REQUEST", str(exc)))
