"""相机服务的手动联调入口。先启动 zmq_server.py，再运行本文件。"""
import math
import time

from camera_client import CameraClient, DeviceInfo, Frame
from core.logger import get_logger
from zmq_snapshot_client import ZmqSnapshotClient


logger = get_logger(__name__)


def test_list_devices(client: CameraClient) -> list[DeviceInfo]:
    """列出服务发现或配置的设备，包括离线设备。"""
    devices = client.list_devices()
    logger.info("设备数 %d", len(devices))
    for device in devices:
        logger.info("SN=%s 型号=%s 已配置=%s 状态=%s",
                    device.device_sn, device.model, device.configured, device.state)
    if client.driver_errors:
        logger.warning("驱动枚举异常 %s", client.driver_errors)
    return devices


def test_device_info(client: CameraClient, sn: str) -> DeviceInfo:
    """查询指定 SN 的身份、已启用的流、实际 Profile 和配对能力。"""
    info = client.get_device_info(sn)
    logger.info("设备信息 %s", info.details)
    return info


def test_device_status(client: CameraClient, sn: str) -> dict:
    """读取连接代次、各路帧龄和最近错误。"""
    status = client.get_status(sn)
    logger.info("设备状态 %s", status)
    return status


def _log_frame(frame: Frame) -> None:
    logger.info("SN=%s 流=%s 帧号=%s shape=%s dtype=%s depth_scale=%s",
                frame.device_sn, frame.stream_type, frame.metadata["frame_id"],
                frame.image.shape, frame.image.dtype, frame.depth_scale)


def test_color_capture(client: CameraClient, sn: str, sample: str, timeout_ms: int) -> None:
    """拍一张彩色图，检查客户端能解码为 BGR uint8。"""
    shot = client.capture(sn, ("color",), sample=sample, timeout_ms=timeout_ms)
    _log_frame(shot.frames["color"])


def test_depth_capture(client: CameraClient, sn: str, sample: str, timeout_ms: int) -> None:
    """拍一张深度图，读取原始 uint16 图和毫米换算比例。"""
    shot = client.capture(sn, ("depth",), sample=sample, timeout_ms=timeout_ms)
    _log_frame(shot.frames["depth"])


def test_rgbd_capture(client: CameraClient, sn: str, sample: str,
                      max_skew_ms: float | None, timeout_ms: int) -> None:
    """请求同一 SDK 帧组，并输出可测的采集时差与空间对齐目标。"""
    shot = client.capture(sn, ("color", "depth"), sample=sample, pairing="frameset",
                          max_skew_ms=max_skew_ms, timeout_ms=timeout_ms)
    logger.info("RGB-D 代次=%s 帧组=%s 时差(ms)=%s 时钟域=%s 空间对齐目标=%s",
                shot.generation, shot.frameset_id, shot.skew_ms, shot.clock_domain, shot.aligned_to)
    for frame in shot.frames.values():
        _log_frame(frame)


def test_subscription(client: CameraClient, sn: str, streams: tuple[str, ...],
                      frames_per_stream: int, timeout_ms: int) -> None:
    """在总时限内，从每一路订阅流各接收指定数量的帧。"""
    if frames_per_stream <= 0 or timeout_ms <= 0:
        raise ValueError("每路帧数和总超时必须大于 0")
    counts = dict.fromkeys(streams, 0)
    deadline = time.monotonic() + timeout_ms / 1000
    with client.subscribe(sn, streams) as subscription:
        while min(counts.values()) < frames_per_stream:
            remaining_ms = math.ceil((deadline - time.monotonic()) * 1000)
            try:
                if remaining_ms <= 0:
                    raise TimeoutError
                frame = subscription.receive(remaining_ms)
            except TimeoutError as exc:
                raise TimeoutError(f"订阅超时，已收到 {counts}，每路目标 {frames_per_stream} 帧") from exc
            counts[frame.stream_type] += 1
    logger.info("订阅通过 SN=%s 各路帧数=%s", sn, counts)


def test_legacy_snapshot(sn: str, endpoint: str, streams: tuple[str, ...], timeout_ms: int) -> None:
    """验证 5559 兼容接口能解码按路读取的最近帧。"""
    with ZmqSnapshotClient(sn, endpoint, timeout_ms) as client:
        photos = client.capture(streams)
    for metadata, image in photos.values():
        _log_frame(Frame(image, metadata))


if __name__ == "__main__":
    host = "127.0.0.1"
    control_port = 5560
    device_sn = ""  # 有多台就绪相机时填写目标 SN

    with CameraClient(host, control_port) as client:
        # 1. 测试查询设备号
        devices = test_list_devices(client)
        if not device_sn:
            ready = [d.device_sn for d in devices if d.state == "ready"]
            if len(ready) != 1:
                raise SystemExit(f"就绪设备 {ready}。请检查服务配置和连接，或在入口填写目标 device_sn。")
            device_sn = ready[0]

        # 2. 测试查询指定设备的基础信息
        info = test_device_info(client, device_sn)

        # 3. 测试查询运行状态
        status = test_device_status(client, device_sn)
        if status["state"] != "ready":
            raise SystemExit(f"{device_sn} 状态为 {status['state']}，请在设备就绪后测试取图。")

        # 4. 测试彩色单拍
        color_sample = "next"
        color_timeout_ms = 3000
        if "color" in info.enabled_streams:
            test_color_capture(client, device_sn, color_sample, color_timeout_ms)

        # 5. 测试深度单拍
        depth_sample = "next"
        depth_timeout_ms = 3000
        if "depth" in info.enabled_streams:
            test_depth_capture(client, device_sn, depth_sample, depth_timeout_ms)

        # 6. 测试 RGB-D 同组拍照
        rgbd_sample = "next"
        max_skew_ms = None  # 例如填 5.0，要求可比较的设备时间戳相差至多 5 ms
        rgbd_timeout_ms = 3000
        if {"color", "depth"}.issubset(info.enabled_streams):
            test_rgbd_capture(client, device_sn, rgbd_sample, max_skew_ms, rgbd_timeout_ms)

        # 7. 测试实时订阅
        video_streams = info.enabled_streams  # 也可改为 ("color",) 或 ("depth",)
        frames_per_stream = 3
        video_timeout_ms = 5000
        test_subscription(client, device_sn, video_streams, frames_per_stream, video_timeout_ms)

        # 8. 测试旧版拍照接口
        snapshot_endpoint = f"tcp://{host}:5559"
        snapshot_streams = info.enabled_streams
        snapshot_timeout_ms = 3000
        test_legacy_snapshot(device_sn, snapshot_endpoint, snapshot_streams, snapshot_timeout_ms)
