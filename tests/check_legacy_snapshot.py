"""旧版快照。在文件末尾设置连接和测试参数。"""

if __package__:
    from . import _support as support
else:
    import _support as support

from camera_client import CameraClient, Frame
from zmq_snapshot_client import ZmqSnapshotClient


def test_legacy_snapshot(sn: str, endpoint: str, streams: tuple[str, ...], timeout_ms: int) -> None:
    """验证 5559 兼容接口能解码按路读取的最近帧。"""
    with ZmqSnapshotClient(sn, endpoint, timeout_ms) as client:
        photos = client.capture(streams)
    for metadata, image in photos.values():
        support.log_frame(Frame(image, metadata))


if __name__ == "__main__":
    host = "127.0.0.1"
    control_port = 5560
    device_sn = ""  # 多台设备时填写目标 SN
    snapshot_endpoint = f"tcp://{host}:5559"
    streams = None  # 显式填写 SN 和 streams 时，只连接旧快照端点
    timeout_ms = 3000

    if not device_sn or streams is None:
        with CameraClient(host, control_port) as client:
            device_sn = support.select_sn(client, device_sn)
            if streams is None:
                streams = client.get_device_info(device_sn).enabled_streams
    test_legacy_snapshot(device_sn, snapshot_endpoint, streams, timeout_ms)
