"""Measure local BGR-D delivery. Set the workload in the entry block."""
from contextlib import nullcontext
import time

import numpy as np

if __package__:
    from . import _support as support
else:
    import _support as support

from camera_client import CameraClient, CaptureResult


def _stats(values: list[float]) -> str:
    median, p95 = np.percentile(values, (50, 95))
    return f"P50={median:.3f} ms P95={p95:.3f} ms"


def _check(shot: CaptureResult) -> None:
    if (shot.aligned_to != "color" or shot.frameset_id is None or shot.depth_scale <= 0
            or shot.depth.dtype != np.uint16 or shot.color.dtype != np.uint8
            or shot.color.shape != (*shot.depth.shape, 3)):
        raise ValueError("Expected a complete, aligned BGR8/Y16 group")


def measure(camera: CameraClient, sn: str, samples: int, seconds: float) -> None:
    """Time calls including release. Frame age starts at service receipt after SDK processing."""
    if samples < 1 or not 0 < seconds < float("inf"):
        raise ValueError("Choose a positive sample count and stream duration")
    info = camera.get_device_info(sn)
    generation = camera.get_status(sn)["generation"]
    support.logger.info("Device %s %s profiles=%s", sn, info.model, info.active_profiles)
    for mode in ("latest", "next", "acquire"):
        times, ages, groups = [], [], set()
        for i in range(samples + 5):
            start = time.perf_counter()
            if mode == "acquire":
                with camera.acquire(sn) as shot:
                    if shot.color.flags.writeable or shot.depth.flags.writeable:
                        raise RuntimeError("Expected read-only views")
                    _check(shot)
                end = time.perf_counter()
            else:
                shot = camera.capture(sn, sample=mode, timeout_ms=2000)
                end = time.perf_counter()
                _check(shot)
            if i >= 5:
                times.append((end - start) * 1000)
                ages.append((end - shot.frames["color"].metadata["received_perf_s"]) * 1000)
                groups.add(shot.frameset_id)
        if mode == "next" and len(groups) != samples:
            raise RuntimeError("A next-frame request returned a repeated group")
        support.logger.info("%s n=%d unique=%d call %s | age %s", mode, samples, len(groups),
                            _stats(times), _stats(ages))

    for borrowed in (False, True):
        _stream(camera, sn, seconds, generation, borrowed)


def _stream(camera: CameraClient, sn: str, seconds: float, generation: int, borrowed: bool) -> None:
    with camera.subscribe(sn) as stream:
        for _ in range(10):
            stream.receive(3000)
        ages = {"color": [], "depth": []}
        first, last = {}, {}
        start = time.perf_counter()
        cpu_start = time.process_time()
        while time.perf_counter() - start < seconds:
            with (stream.acquire(2000) if borrowed else nullcontext(stream.receive(2000))) as shot:
                now = time.perf_counter()
                _check(shot)
                for name, frame in shot.frames.items():
                    seq = frame.metadata["frame_id"]
                    if seq <= last.get(name, 0):
                        raise RuntimeError(f"Repeated or out-of-order {name} frame")
                    first.setdefault(name, seq)
                    last[name] = seq
                    ages[name].append((now - frame.metadata["received_perf_s"]) * 1000)
        duration = time.perf_counter() - start
        cpu_time = time.process_time() - cpu_start
    status = camera.get_status(sn)
    if status["generation"] != generation:
        raise RuntimeError("Camera reconnected during measurement")
    support.logger.info("Stream %s %.3f s, client CPU %.3f s", "view" if borrowed else "copy",
                        duration, cpu_time)
    for name, values in ages.items():
        support.logger.info("%s n=%d FPS=%.2f skipped=%d age %s", name, len(values),
                            len(values) / duration, last[name] - first[name] + 1 - len(values), _stats(values))


if __name__ == "__main__":
    device_sn = ""  # 唯一就绪相机时可留空
    control_port = 5560
    samples = 80
    seconds = 12
    with CameraClient(control_port=control_port) as client:
        if not device_sn:
            device_sn = support.only_ready([d.device_sn for d in client.list_devices() if d.state == "ready"])
        measure(client, device_sn, samples, seconds)
