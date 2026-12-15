"""capture：按 streams 取单路或双路图像，读取共享内存后自动释放。"""
from contextlib import closing
from multiprocessing.shared_memory import SharedMemory
import time

import numpy as np
import zmq

if __package__:
    from . import _support as support
else:
    import _support as support

from service.video_protocol import PROTOCOL_VERSION


def read_image(frame: dict, expires: float) -> np.ndarray:
    """按描述符复制一张图像，副本可在归还读取权后继续使用。"""
    h, w = frame["height"], frame["width"]
    if frame["protocol_version"] != PROTOCOL_VERSION or h <= 0 or w <= 0:
        raise ValueError("帧协议版本或图像尺寸异常")
    if frame["stream_type"] == "color" and frame["format"] == "BGR8":
        shape, dtype = (h, w, 3), np.uint8
    elif frame["stream_type"] == "depth" and frame["format"] == "Y16":
        shape, dtype = (h, w), np.uint16
    else:
        raise ValueError("无法识别帧格式")
    with closing(SharedMemory(name=frame["shm"])) as memory:
        if time.perf_counter() >= expires:
            raise TimeoutError("共享内存读取权已过期")
        return np.ndarray(shape, dtype, buffer=memory.buf).copy()


def capture(req: zmq.Socket, params: dict) -> dict[str, np.ndarray]:
    """验证请求与帧组一致，并返回独立的彩色图和/或深度图。"""
    result = support.request(req, "capture", params)
    try:
        frames = result["frames"]
        if result["device_sn"] != params["device_sn"] or any(
                frame["device_sn"] != params["device_sn"] for frame in frames):
            raise ValueError("返回了其他设备的帧")
        if [frame["stream_type"] for frame in frames] != params["streams"]:
            raise ValueError("返回的流与请求不符")
        if len(frames) == 2 and params.get("pairing") != "independent":
            if result["pairing"] != "frameset" or result["frameset_id"] is None:
                raise ValueError("双流未返回完整帧组")
        images = {f["stream_type"]: read_image(f, result["expires"]) for f in frames}
        if params.get("require_color_alignment"):
            if result["aligned_to"] != "color" or images["color"].shape[:2] != images["depth"].shape:
                raise ValueError("深度未对齐到彩色图像")
        return images
    finally:
        support.request(req, "release", {"device_sn": params["device_sn"], "lease_id": result["lease_id"]})


if __name__ == "__main__":
    endpoint = "tcp://127.0.0.1:5560"
    network_timeout_ms = 2000
    device_sn = ""
    streams = ["color", "depth"]  # 单路改为 ["color"] 或 ["depth"]

    with support.connect(endpoint, network_timeout_ms) as req:
        params = {
            "device_sn": support.select_sn(req, device_sn),
            "streams": streams,
            "sample": "latest",  # next 等待请求受理后各路都更新
            "require_color_alignment": len(streams) == 2,  # 允许未对齐的同组双流时改为 False
            "max_skew_ms": None,
            "timeout_ms": 1000,
        }
        images = capture(req, params)
        for name, image in images.items():
            h, w = image.shape[:2]
            support.logger.info("%s shape=%s dtype=%s 中心像素=%s", name, image.shape, image.dtype,
                                image[h // 2, w // 2])
