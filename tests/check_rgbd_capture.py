"""RGB-D 同组拍照。在文件末尾设置连接和测试参数。"""

if __package__:
    from . import _support as support
else:
    import _support as support

from camera_client import CameraClient


def test_rgbd_capture(client: CameraClient, sn: str, sample: str,
                      max_skew_ms: float | None, timeout_ms: int) -> None:
    """请求同一 SDK 帧组，并输出可测的采集时差与空间对齐目标。"""
    shot = client.capture(sn, ("color", "depth"), sample=sample, pairing="frameset",
                          max_skew_ms=max_skew_ms, timeout_ms=timeout_ms)
    support.logger.info("RGB-D 代次=%s 帧组=%s 时差(ms)=%s 时钟域=%s 空间对齐目标=%s",
                shot.generation, shot.frameset_id, shot.skew_ms, shot.clock_domain, shot.aligned_to)
    for frame in shot.frames.values():
        support.log_frame(frame)


if __name__ == "__main__":
    host = "127.0.0.1"
    control_port = 5560
    device_sn = ""  # 多台设备时填写目标 SN
    sample = "next"
    max_skew_ms = None  # 例如填 5.0，要求设备时间戳相差至多 5 ms
    timeout_ms = 3000

    with CameraClient(host, control_port) as client:
        sn = support.select_sn(client, device_sn)
        test_rgbd_capture(client, sn, sample, max_skew_ms, timeout_ms)
