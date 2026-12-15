"""list_devices：查询已配置和已发现的设备，无需连接相机。"""
if __package__:
    from . import _support as support
else:
    import _support as support


if __name__ == "__main__":
    endpoint = "tcp://127.0.0.1:5560"
    network_timeout_ms = 2000

    with support.connect(endpoint, network_timeout_ms) as req:
        params = {}
        result = support.request(req, "list_devices", params)
        if not isinstance(result["devices"], list) or not isinstance(result["driver_errors"], dict):
            raise ValueError("设备清单或驱动错误格式异常")
