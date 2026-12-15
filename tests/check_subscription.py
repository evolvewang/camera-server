"""实时订阅。在文件末尾设置连接和测试参数。"""
import math
import time


if __package__:
    from . import _support as support
else:
    import _support as support

from camera_client import CameraClient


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
                shot = subscription.receive(remaining_ms)
            except TimeoutError as exc:
                raise TimeoutError(f"订阅超时，已收到 {counts}，每路目标 {frames_per_stream} 帧") from exc
            for name in shot.frames:
                counts[name] += 1
    support.logger.info("订阅通过 SN=%s 各路帧数=%s", sn, counts)


if __name__ == "__main__":
    control_port = 5560
    device_sn = ""  # 多台设备时填写目标 SN
    streams = None  # 默认订阅全部启用流，可改为 ("color",) 或 ("depth",)
    frames_per_stream = 3
    timeout_ms = 5000

    with CameraClient(control_port=control_port) as client:
        sn = support.select_sn(client, device_sn)
        if streams is None:
            streams = client.get_device_info(sn).enabled_streams
        test_subscription(client, sn, streams, frames_per_stream, timeout_ms)
