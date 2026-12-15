"""get_status：查询连接状态、各路帧龄、读取权计数和最近错误。"""
if __package__:
    from . import _support as support
else:
    import _support as support


if __name__ == "__main__":
    endpoint = "tcp://127.0.0.1:5560"
    network_timeout_ms = 2000
    device_sn = ""  # 查询离线设备时填写其物理 SN

    with support.connect(endpoint, network_timeout_ms) as req:
        params = {"device_sn": support.select_sn(req, device_sn)}
        status = support.request(req, "get_status", params)
        if status["device_sn"] != params["device_sn"] or not isinstance(status["streams"], dict):
            raise ValueError("设备 SN 或流状态异常")
