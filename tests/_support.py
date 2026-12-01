"""为 tests 下直接运行的脚本定位项目，并复用设备选择和帧信息输出。"""
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camera_client import CameraClient, Frame
from core.logger import get_logger


logger = get_logger(__name__)


def select_sn(client: CameraClient, device_sn: str) -> str:
    """优先使用指定 SN；留空时仅自动选择唯一就绪设备。"""
    if device_sn:
        return device_sn
    ready = [device.device_sn for device in client.list_devices() if device.state == "ready"]
    if len(ready) != 1:
        raise SystemExit(f"就绪设备 {ready}。请检查服务配置和连接，或在脚本末尾填写 device_sn。")
    return ready[0]


def log_frame(frame: Frame) -> None:
    logger.info("SN=%s 流=%s 帧号=%s shape=%s dtype=%s depth_scale=%s",
                frame.device_sn, frame.stream_type, frame.metadata["frame_id"],
                frame.image.shape, frame.image.dtype, frame.depth_scale)
