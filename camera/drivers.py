"""Deployment driver registry. Vendor bindings are loaded only when selected."""
from importlib import import_module

from camera.models import CameraDriver


DRIVERS = {
    "orbbec": ("camera.orbbec_driver", "OrbbecDriver"),
}


def load_driver(name: str) -> CameraDriver:
    """Load the configured camera driver on demand."""
    if name not in DRIVERS:
        raise ValueError(f"未知相机驱动: {name}")
    module, factory = DRIVERS[name]
    return getattr(import_module(module), factory)()
