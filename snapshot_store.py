"""Optional client-side PNG export, independent of shared-memory delivery."""
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import cv2

from camera_client import CaptureResult


def save_snapshot(shot: CaptureResult, directory: Path) -> Path:
    """Write one complete photo directory, preserving BGR pixels and raw depth counts."""
    if not shot.frames or shot.frames.keys() - {"color", "depth"}:
        raise ValueError("Expected a color and/or depth snapshot")
    images = {name: frame.image for name, frame in shot.frames.items()}
    metadata = {
        "device_sn": shot.device_sn, "generation": shot.generation, "pairing": shot.pairing,
        "frameset_id": shot.frameset_id, "skew_ms": shot.skew_ms, "clock_domain": shot.clock_domain,
        "aligned_to": shot.aligned_to, "depth_scale": shot.depth_scale if "depth" in images else None,
        "color_order": "BGR" if "color" in images else None,
        "source_frames": {n: {k: v for k, v in f.metadata.items() if k != "shm"}
                          for n, f in shot.frames.items()},
    }
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    destination = root / (datetime.now().strftime("%Y%m%d_%H%M%S_%f_") + uuid4().hex[:8])
    with TemporaryDirectory(dir=root) as temp:
        staging = Path(temp) / "snapshot"
        staging.mkdir()
        for name, image in images.items():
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
