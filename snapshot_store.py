"""Opt-in storage for one decoded camera snapshot on the client host."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import json
from multiprocessing.shared_memory import SharedMemory
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Iterator
from uuid import uuid4

import cv2
import numpy as np

from camera_client import CaptureResult, RGBDFrame


def _snapshot_parts(shot: CaptureResult | RGBDFrame) -> tuple[dict, dict[str, np.ndarray]]:
    """Keep wire metadata separate from the decoded pixel layout."""
    if isinstance(shot, RGBDFrame):
        images = {"color": shot.rgb, "depth": shot.depth}
        source = shot.frame_metadata
        color_order = "RGB"
        pairing, aligned_to, scale = "frameset", "color", shot.depth_scale
    else:
        if not shot.frames or shot.frames.keys() - {"color", "depth"}:
            raise ValueError("Expected a color and/or depth snapshot")
        images = {name: frame.image for name, frame in shot.frames.items()}
        source = {name: frame.metadata for name, frame in shot.frames.items()}
        color_order = "BGR" if "color" in images else None
        pairing, aligned_to = shot.pairing, shot.aligned_to
        scale = shot.frames["depth"].depth_scale if "depth" in images else None
    metadata = {
        "device_sn": shot.device_sn, "generation": shot.generation, "pairing": pairing,
        "frameset_id": shot.frameset_id, "skew_ms": shot.skew_ms, "clock_domain": shot.clock_domain,
        "aligned_to": aligned_to, "depth_scale": scale, "color_order": color_order,
        "source_frames": {name: meta.copy() for name, meta in source.items()},
    }
    return metadata, images


def save_snapshot(shot: CaptureResult | RGBDFrame, directory: Path) -> Path:
    """Publish one complete directory containing PNG images and metadata.json."""
    metadata, images = _snapshot_parts(shot)
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    destination = root / (datetime.now().strftime("%Y%m%d_%H%M%S_%f_") + uuid4().hex[:8])
    with TemporaryDirectory(dir=root) as temp:
        staging = Path(temp) / "snapshot"
        staging.mkdir()
        for name, image in images.items():
            if name == "color" and metadata["color_order"] == "RGB":
                image = cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
            success, encoded = cv2.imencode(".png", image)
            if not success:
                raise OSError(f"Failed to encode {name}.png")
            encoded.tofile(staging / f"{name}.png")
        metadata["files"] = {name: f"{name}.png" for name in images}
        (staging / "metadata.json").write_text(
            json.dumps(metadata, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8"
        )
        staging.rename(destination)
    return destination


@dataclass(frozen=True)
class SharedSnapshot:
    """Small descriptor for a local process queue. Only the pixels use shared memory."""

    name: str
    metadata: dict
    shapes: dict[str, tuple[int, ...]]

    def _arrays(self, block: SharedMemory) -> dict[str, np.ndarray]:
        arrays = {}
        offset = 0
        for name, shape in self.shapes.items():
            dtype = np.uint16 if name == "depth" else np.uint8
            arrays[name] = np.ndarray(shape, dtype=dtype, buffer=block.buf, offset=offset)
            offset += arrays[name].nbytes
        return arrays

    def read(self) -> dict[str, np.ndarray]:
        """Copy pixels to independent arrays while the producer holds the block open."""
        block = SharedMemory(name=self.name)
        try:
            return {name: image.copy() for name, image in self._arrays(block).items()}
        finally:
            block.close()


@contextmanager
def share_snapshot(shot: CaptureResult | RGBDFrame) -> Iterator[SharedSnapshot]:
    """Share one immutable snapshot until all consumers have finished reading it."""
    metadata, images = _snapshot_parts(shot)
    block = SharedMemory(create=True, size=sum(image.nbytes for image in images.values()))
    try:
        ref = SharedSnapshot(block.name, metadata, {name: image.shape for name, image in images.items()})
        arrays = ref._arrays(block)
        for name, image in images.items():
            np.copyto(arrays[name], image, casting="no")
        del arrays
        yield ref
    finally:
        block.close()
        block.unlink()
