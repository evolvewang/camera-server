"""get_device_info：查询相机型号、采集规格和通知端口。"""
if __package__:
    from . import _support as support
else:
    import _support as support

from service.video_protocol import PROTOCOL_VERSION


if __name__ == "__main__":
    endpoint = "tcp://127.0.0.1:5560"
    network_timeout_ms = 2000
    device_sn = ""  # 留空时自动选择唯一就绪设备

    with support.connect(endpoint, network_timeout_ms) as req:
        params = {"device_sn": support.select_sn(req, device_sn)}
        info = support.request(req, "get_device_info", params)
        if info["device_sn"] != params["device_sn"] or info["video_protocol_version"] != PROTOCOL_VERSION:
            raise ValueError("设备 SN 或通知协议版本不匹配")
