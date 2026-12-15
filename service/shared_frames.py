"""Server-owned pixel buffers. All operations run under the camera session lock."""
from dataclasses import dataclass
import math
from multiprocessing.shared_memory import SharedMemory
import time
from uuid import uuid4

import numpy as np

from camera.models import CameraError, RawFrame
from service.video_protocol import PROTOCOL_VERSION


@dataclass(eq=False)
class Slot:
    memory: SharedMemory | None = None
    readers: int = 0
    retired: bool = False

    def close(self) -> None:
        if self.memory is not None:
            self.memory.unlink()
            self.memory.close()
            self.memory = None

    def write(self, image: np.ndarray) -> None:
        if self.memory is None or self.retired or self.memory.size != image.nbytes:
            self.close()
            self.memory = SharedMemory(create=True, size=image.nbytes)
            self.retired = False
        target = np.ndarray(image.shape, image.dtype, buffer=self.memory.buf)
        np.copyto(target, image, casting="no")


@dataclass(frozen=True)
class Packet:
    slot: Slot
    frame_id: int
    timestamp: float
    received: float
    shape: tuple[int, ...]
    source_seq: int
    depth_scale: float | None
    device_ms: float | None
    clock: str | None

    def describe(self, sn: str, stream: str) -> dict:
        """Describe one packed BGR8 or Y16 array starting at byte zero."""
        return {"device_sn": sn, "stream_type": stream, "frame_id": self.frame_id,
                "timestamp": self.timestamp, "received_perf_s": self.received,
                "height": self.shape[0], "width": self.shape[1],
                "format": "BGR8" if stream == "color" else "Y16", "depth_scale": self.depth_scale,
                "protocol_version": PROTOCOL_VERSION, "shm": self.slot.memory.name}


class SharedFrames:
    """Bounded per-stream buffers with joint leases for complete SDK groups."""

    def __init__(self, streams: tuple[str, ...], slots: int, lease_timeout_ms: int):
        if type(slots) is not int or slots < 3:
            raise ValueError("shared_memory.slots must be at least 3")
        if type(lease_timeout_ms) is not int or lease_timeout_ms <= 0:
            raise ValueError("lease_timeout_ms must be positive")
        self.pools = {name: [Slot() for _ in range(slots)] for name in streams}
        self.timeout = lease_timeout_ms / 1000
        self.leases = {}
        self.dropped = 0

    def write(self, frames: dict[str, RawFrame], protected: set[Slot]) -> dict[str, Slot] | None:
        """Reserve every new member before writing. Never overwrite a published or pinned slot."""
        self.expire()
        selected = {}
        for name, raw in frames.items():
            image = raw.image
            color = name == "color"
            if not image.size or (color and (image.dtype != np.uint8 or image.ndim != 3 or image.shape[2] != 3)):
                raise RuntimeError("Expected nonempty BGR8 data")
            if not color and (image.ndim != 2 or image.dtype != np.uint16 or
                              type(raw.depth_scale) not in (int, float) or
                              not math.isfinite(raw.depth_scale) or raw.depth_scale <= 0):
                raise RuntimeError("Expected Y16 data with a positive depth scale")
            pool = self.pools[name]
            slot = next((s for s in pool if not s.readers and s not in protected), None)
            if slot is None:
                self.dropped += 1
                return None
            selected[name] = slot
        for name, slot in selected.items():
            slot.write(frames[name].image)
            pool = self.pools[name]
            pool.remove(slot)
            pool.append(slot)
        return selected

    def acquire(self, packets: dict[str, Packet]) -> tuple[str, float]:
        self.expire()
        if len(self.leases) >= 256:
            raise CameraError("BUSY", "Too many outstanding frame leases")
        token = uuid4().hex
        deadline = time.perf_counter() + self.timeout
        slots = [packet.slot for packet in packets.values()]
        for slot in slots:
            slot.readers += 1
        self.leases[token] = (deadline, slots)
        return token, deadline

    def release(self, token: str, *, expired: bool = False) -> None:
        lease = self.leases.pop(token, None)
        if lease is not None:
            for slot in lease[1]:
                slot.readers -= 1
                # A lost client might still own a mapping. Replace it before any future write.
                slot.retired |= expired

    def expire(self) -> None:
        now = time.perf_counter()
        for token, (deadline, _) in list(self.leases.items()):
            if now >= deadline:
                self.release(token, expired=True)

    def close(self) -> None:
        self.leases.clear()
        for pool in self.pools.values():
            for slot in pool:
                slot.close()
                slot.readers = 0
