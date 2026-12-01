"""查询设备号。在文件末尾设置连接和测试参数。"""

if __package__:
    from . import _support as support
else:
    import _support as support

from camera_client import CameraClient, DeviceInfo


def test_list_devices(client: CameraClient) -> list[DeviceInfo]:
    """列出服务发现或配置的设备，包括离线设备。"""
    devices = client.list_devices()
    support.logger.info("设备数 %d", len(devices))
    for device in devices:
        support.logger.info("SN=%s 型号=%s 已配置=%s 状态=%s",
                    device.device_sn, device.model, device.configured, device.state)
    if client.driver_errors:
        support.logger.warning("驱动枚举异常 %s", client.driver_errors)
    return devices


if __name__ == "__main__":
    host = "127.0.0.1"
    control_port = 5560

    with CameraClient(host, control_port) as client:
        test_list_devices(client)
