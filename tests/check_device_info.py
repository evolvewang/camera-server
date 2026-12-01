"""查询设备基础信息。在文件末尾设置连接和测试参数。"""

if __package__:
    from . import _support as support
else:
    import _support as support

from camera_client import CameraClient, DeviceInfo


def test_device_info(client: CameraClient, sn: str) -> DeviceInfo:
    """查询指定 SN 的身份、已启用的流、实际 Profile 和配对能力。"""
    info = client.get_device_info(sn)
    support.logger.info("设备信息 %s", info.details)
    return info


if __name__ == "__main__":
    host = "127.0.0.1"
    control_port = 5560
    device_sn = ""  # 多台设备时填写目标 SN

    with CameraClient(host, control_port) as client:
        sn = support.select_sn(client, device_sn)
        test_device_info(client, sn)
