"""SDK-independent inputs to the camera service. Images handed off by drivers are owned."""
from dataclasses import dataclass
from threading import Event
from typing import Callable, Protocol

import numpy as np


class CameraError(Exception):
    """A stable error code that can be returned by the control API."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RawFrame:
    image: np.ndarray
    sequence: int
    depth_scale: float | None = None
    device_ms: float | None = None
    clock: str | None = None


@dataclass(frozen=True)
class Sample:
    frames: dict[str, RawFrame]
    grouped: bool = False


@dataclass(frozen=True)
class Packet:
    frame_id: int
    timestamp: float
    frame: np.ndarray
    depth_scale: float | None
    received: float
    source_seq: int
    device_ms: float | None
    clock: str | None


class CaptureSource(Protocol):
    def run(self, stop: Event, ready: Callable[[dict], None],
            emit: Callable[[Sample], None]) -> None:
        """Open, announce active capabilities, deliver samples, and close on exit."""
        ...


class CameraDriver(Protocol):
    def discover(self) -> list[dict]:
        """Return physical device identities without starting acquisition."""
        ...

    def open(self, spec: dict) -> CaptureSource:
        """Create a source bound to the requested serial number."""
        ...
