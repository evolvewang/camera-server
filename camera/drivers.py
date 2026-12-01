"""Deployment driver registry. Vendor bindings are loaded only when selected."""
from importlib import import_module

from camera.models import CameraDriver


# Replace a reserved entry with (module, class) when its CaptureSource is ready.
DRIVERS = {
    "orbbec": ("camera.orbbec_driver", "OrbbecDriver"),
    "hik2d": None,       # Future Hik MVS color source
    "realsense": None,   # Future RealSense RGB-D source
}


def load_driver(name: str) -> CameraDriver:
    """Load an implemented driver or name the reserved integration explicitly."""
    if name not in DRIVERS:
        raise ValueError(f"未知相机驱动: {name}")
    entry = DRIVERS[name]
    if entry is None:
        raise ValueError(f"{name} 是预留驱动，当前可用驱动为 orbbec")
    module, factory = entry
    return getattr(import_module(module), factory)()
