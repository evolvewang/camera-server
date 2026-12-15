"""release：申请本次测试专用的读取权，验证释放和重复释放。"""
import time

import zmq

if __package__:
    from . import _support as support
else:
    import _support as support


def check_release(req: zmq.Socket, capture_params: dict) -> None:
    """只释放本次 capture 返回的凭证，不影响其他客户端。"""
    shot = support.request(req, "capture", capture_params)
    params = {"device_sn": capture_params["device_sn"], "lease_id": shot["lease_id"]}
    try:
        if shot["device_sn"] != params["device_sn"] or not params["lease_id"]:
            raise ValueError("读取凭证或设备 SN 异常")
        if time.perf_counter() >= shot["expires"]:
            raise TimeoutError("读取权在释放前已过期")
    finally:
        result = support.request(req, "release", params)
    if result != {}:
        raise ValueError("释放成功时应返回空对象")
    if support.request(req, "release", params) != {}:
        raise ValueError("重复释放同一凭证时应返回空对象")


if __name__ == "__main__":
    endpoint = "tcp://127.0.0.1:5560"
    network_timeout_ms = 2000
    device_sn = ""
    stream = "color"  # 纯深度设备改为 depth

    with support.connect(endpoint, network_timeout_ms) as req:
        capture_params = {"device_sn": support.select_sn(req, device_sn), "streams": [stream]}
        check_release(req, capture_params)
