"""通过 5560 请求一组对齐的 RGB-D 数组，在文件末尾填写连接参数。"""
from pathlib import Path

if __package__:
    from . import _support as support
else:
    import _support as support

from camera_client import CameraClient
from snapshot_store import save_snapshot


def check_aligned_rgbd(client: CameraClient, device_sn: str, sample: str,
                       max_skew_ms: float | None, timeout_ms: int, save_dir: Path | None = None) -> None:
    """读取一组对齐图像，输出中心像素的 RGB 和有效深度。"""
    if not device_sn:
        candidates = [d.device_sn for d in client.list_devices()
                      if d.state == "ready" and d.supports_frameset and d.details.get("aligned_to") == "color"]
        if len(candidates) != 1:
            raise SystemExit(f"已就绪并对齐的设备 {candidates}。请确认启用双流及 D2C，多台时填写 device_sn。")
        device_sn = candidates[0]
    frame = client.get_rgbd_frame(device_sn, sample=sample, max_skew_ms=max_skew_ms, timeout_ms=timeout_ms)
    height, width = frame.depth.shape
    x, y = width // 2, height // 2
    raw = int(frame.depth[y, x])
    depth_mm = f"{raw * frame.depth_scale:.2f} mm" if raw else "无有效测量"
    support.logger.info("SN=%s 代次=%s 帧组=%s 设备时差(ms)=%s RGB=%s %s depth=%s %s",
                        device_sn, frame.generation, frame.frameset_id, frame.skew_ms,
                        frame.rgb.shape, frame.rgb.dtype, frame.depth.shape, frame.depth.dtype)
    support.logger.info("像素 (%d, %d) RGB=%s 深度=%s", x, y, frame.rgb[y, x].tolist(), depth_mm)
    if save_dir is not None:
        support.logger.info("快照已保存到 %s", save_snapshot(frame, save_dir))


if __name__ == "__main__":
    host = "127.0.0.1"
    control_port = 5560
    device_sn = ""  # 留空时选取唯一就绪且启用 D2C 的双流设备
    sample = "latest"  # next 会等待受理请求后的新帧组
    max_skew_ms = None  # 如填 5.0，则要求两路设备时间戳相差至多 5 ms
    timeout_ms = 3000
    save_dir = None  # 填 Path("data/snapshots") 保存彩色、原始 16 位深度和元数据

    with CameraClient(host, control_port) as client:
        check_aligned_rgbd(client, device_sn, sample, max_skew_ms, timeout_ms, save_dir)
