"""深度单拍。在文件末尾设置连接和测试参数。"""

if __package__:
    from . import _support as support
else:
    import _support as support

from camera_client import CameraClient


def test_depth_capture(client: CameraClient, sn: str, sample: str, timeout_ms: int) -> None:
    """拍一张深度图，读取原始 uint16 图和毫米换算比例。"""
    shot = client.capture(sn, ("depth",), sample=sample, timeout_ms=timeout_ms)
    support.log_frame(shot.frames["depth"])


if __name__ == "__main__":
    host = "127.0.0.1"
    control_port = 5560
    device_sn = ""  # 多台设备时填写目标 SN
    sample = "next"
    timeout_ms = 3000

    with CameraClient(host, control_port) as client:
        sn = support.select_sn(client, device_sn)
        test_depth_capture(client, sn, sample, timeout_ms)
