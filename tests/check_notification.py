"""按设备 SN 接收一条 PUB/SUB 新帧通知，只检查元数据。"""
import json
import math
import time

import zmq

if __package__:
    from . import _support as support
else:
    import _support as support

from service.video_protocol import PROTOCOL_VERSION


def receive_notification(sub: zmq.Socket, device_sn: str, timeout_ms: int) -> dict:
    """SUB 按前缀过滤，等待与目标 SN 完全匹配的两段消息。"""
    topic = device_sn.encode()
    sub.setsockopt(zmq.SUBSCRIBE, topic)
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        remaining = math.ceil((deadline - time.monotonic()) * 1000)
        if remaining <= 0 or not sub.poll(remaining, zmq.POLLIN):
            raise TimeoutError(f"等待 {device_sn} 新帧通知超时")
        sn, payload = sub.recv_multipart()
        if sn != topic:
            continue
        notice = json.loads(payload)
        if notice["protocol_version"] != PROTOCOL_VERSION or not notice["frames"]:
            raise ValueError("通知协议版本或帧号异常")
        support.logger.info("新帧通知 ← %s %s", device_sn, json.dumps(notice, indent=2))
        return notice


if __name__ == "__main__":
    endpoint = "tcp://127.0.0.1:5560"
    network_timeout_ms = 2000
    device_sn = ""
    notice_timeout_ms = 3000

    with support.connect(endpoint, network_timeout_ms) as req:
        params = {"device_sn": support.select_sn(req, device_sn)}
        info = support.request(req, "get_device_info", params)
        with req.context.socket(zmq.SUB) as sub:
            sub.linger = 0
            sub.connect(f"tcp://127.0.0.1:{info['video_port']}")
            receive_notification(sub, params["device_sn"], notice_timeout_ms)
