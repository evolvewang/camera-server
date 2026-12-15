"""手动联调用的原始 ZeroMQ 连接、请求与设备选择。"""
from contextlib import contextmanager
import json
from pathlib import Path
import sys
from typing import Iterator
from uuid import uuid4

import zmq

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.logger import get_logger
from service.video_protocol import RPC_VERSION

logger = get_logger(__name__)


@contextmanager
def connect(endpoint: str, timeout_ms: int) -> Iterator[zmq.Socket]:
    """为一次测试建立 REQ 连接，退出或超时时关闭套接字。"""
    if timeout_ms <= 0:
        raise ValueError("网络超时必须大于 0")
    with zmq.Context() as context, context.socket(zmq.REQ) as req:
        req.linger = 0
        req.sndtimeo = req.rcvtimeo = timeout_ms
        req.connect(endpoint)
        yield req


def request(req: zmq.Socket, op: str, params: dict) -> dict:
    """发送一条 JSON 请求，记录原始消息并核对响应。"""
    message = {
        "rpc_version": RPC_VERSION,
        "request_id": uuid4().hex,
        "op": op,
        "params": params,
    }
    logger.info("请求 → %s", json.dumps(message, ensure_ascii=False, indent=2))
    req.send_json(message)
    wait_ms = req.rcvtimeo
    if op == "capture" and params.get("sample") == "next":
        wait_ms += params.get("timeout_ms", 1000)
    if not req.poll(wait_ms, zmq.POLLIN):
        raise TimeoutError(f"{op} 等待响应超时，请检查服务和控制端口")
    reply = req.recv_json()
    logger.info("响应 ← %s", json.dumps(reply, ensure_ascii=False, indent=2))
    if req.rcvmore or not isinstance(reply, dict):
        raise ValueError("预期单段 JSON 对象")
    if reply.get("rpc_version") != RPC_VERSION or reply.get("request_id") != message["request_id"]:
        raise ValueError("响应协议版本或请求 ID 不匹配")
    if reply.get("status") == "error":
        raise RuntimeError(f"{op} 失败 [{reply['error']['code']}] {reply['error']['message']}")
    if reply.get("status") != "ok" or not isinstance(reply.get("result"), dict):
        raise ValueError("响应格式异常")
    return reply["result"]


def only_ready(serials: list[str]) -> str:
    """仅在有一台就绪设备时自动选择。"""
    if len(serials) != 1:
        raise SystemExit(f"就绪设备 {serials}。请检查连接或在脚本末尾填写 device_sn。")
    return serials[0]


def select_sn(req: zmq.Socket, device_sn: str) -> str:
    """直接使用指定的 SN，留空时通过 list_devices 选择。"""
    if device_sn:
        return device_sn
    devices = request(req, "list_devices", {})["devices"]
    return only_ready([d["device_sn"] for d in devices if d["state"] == "ready"])
