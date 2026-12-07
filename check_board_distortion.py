"""在相机主机上预览彩色流，按空格拍照并检查棋盘格直线误差。"""
import csv
import json
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import pyorbbecsdk as ob

from camera_client import CameraClient
from core.logger import get_logger


logger = get_logger(__name__)


def read_color_calibration(sn: str, profile: dict) -> tuple[np.ndarray, np.ndarray, str]:
    """按服务实际使用的彩色 Profile 读取本机 Orbbec 参数，不启动采集。"""
    context = ob.Context()
    device = context.query_devices().get_device_by_serial_number(sn)
    sensor = device.get_sensor(ob.OBSensorType.COLOR_SENSOR)
    video = sensor.get_stream_profile_list().get_video_stream_profile(
        profile["width"], profile["height"], getattr(ob.OBFormat, profile["format"]), profile["fps"]
    )
    intr = video.get_intrinsic()
    dist = video.get_distortion()
    if (intr.width, intr.height) != (profile["width"], profile["height"]):
        raise ValueError("SDK 内参分辨率与服务彩色 Profile 不匹配")
    if dist.model not in (ob.OBCameraDistortionModel.BROWN_CONRADY,
                          ob.OBCameraDistortionModel.BROWN_CONRADY_K6):
        raise ValueError(f"当前脚本只分析 Brown-Conrady 模型，设备返回 {dist.model}")
    matrix = np.array([[intr.fx, 0, intr.cx], [0, intr.fy, intr.cy], [0, 0, 1]], dtype=float)
    coeffs = np.array([dist.k1, dist.k2, dist.p1, dist.p2, dist.k3, dist.k4, dist.k5, dist.k6])
    return matrix, coeffs, dist.model.name


def line_rms(grid: np.ndarray) -> float:
    """分别拟合棋盘每行、每列的直线，返回所有角点到对应直线的 RMS（像素）。"""
    squared_error = 0.0
    for lines in (grid, grid.transpose(1, 0, 2)):
        centered = lines - lines.mean(axis=1, keepdims=True)
        # 最小奇异值的平方等于该行或列各点正交距离的平方和。
        singular_values = np.linalg.svd(centered, compute_uv=False)
        squared_error += np.sum(singular_values[:, -1] ** 2)
    return float(np.sqrt(squared_error / (2 * grid.shape[0] * grid.shape[1])))


def analyze_board(image: np.ndarray, pattern: tuple[int, int], matrix: np.ndarray,
                  coeffs: np.ndarray) -> tuple[float, float, float, float] | None:
    """返回棋盘中心 u/v、原始与校正后的直线误差。未检出完整棋盘时返回 None。"""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    found, corners = cv2.findChessboardCornersSB(gray, pattern, flags=cv2.CALIB_CB_NORMALIZE_IMAGE)
    if not found:
        return None
    corners = corners.astype(np.float64)
    corrected = cv2.undistortPoints(corners, matrix, coeffs, P=matrix)
    cols, rows = pattern
    u, v = corners.reshape(-1, 2).mean(axis=0)
    return u, v, line_rms(corners.reshape(rows, cols, 2)), line_rms(corrected.reshape(rows, cols, 2))


def capture_board(device_sn: str, pattern: tuple[int, int], output_dir: Path) -> None:
    """从本机运行中的服务拍照，保存原始彩色图及逐张测量结果。"""
    if min(pattern) < 3:
        raise ValueError("棋盘格的行、列各至少需要 3 个内角点")
    with CameraClient("127.0.0.1") as client:
        if not device_sn:
            ready = [d.device_sn for d in client.list_devices()
                     if d.state == "ready" and "color" in d.enabled_streams]
            if len(ready) != 1:
                raise ValueError(f"就绪彩色设备 {ready}，请检查连接或填写 device_sn")
            device_sn = ready[0]
        profile = client.get_device_info(device_sn).active_profiles.get("color")
        if not profile:
            raise ValueError(f"{device_sn} 没有活动的彩色流")
        matrix, coeffs, model = read_color_calibration(device_sn, profile)
        folder = output_dir / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        folder.mkdir(parents=True)
        calibration = {"device_sn": device_sn, "color_profile": profile, "model": model,
                       "K": matrix.tolist(), "D": coeffs.tolist(), "inner_corners": list(pattern)}
        (folder / "calibration.json").write_text(json.dumps(calibration, indent=2), encoding="utf-8")
        logger.info("棋盘内角点 %s；预览窗口按空格拍照，Q 或 Esc 退出。输出目录 %s", pattern, folder)
        window = "Color | SPACE: capture | Q: quit"
        report_path = folder / "results.csv"
        with client.subscribe(device_sn, ("color",)) as stream, report_path.open(
            "w", newline="", encoding="utf-8-sig"
        ) as report:
            writer = csv.writer(report)
            writer.writerow(["image", "frame_id", "status", "center_u_px", "center_v_px",
                             "raw_rms_px", "corrected_rms_px"])
            try:
                cv2.namedWindow(window, cv2.WINDOW_NORMAL)
                while True:
                    cv2.imshow(window, stream.receive(3000).image)
                    key = cv2.waitKey(15) & 0xff
                    if key in (27, ord("q"), ord("Q")) or cv2.getWindowProperty(window, cv2.WND_PROP_VISIBLE) < 1:
                        break
                    if key != ord(" "):
                        continue
                    frame = client.capture(device_sn, ("color",), sample="next", timeout_ms=3000).frames["color"]
                    if frame.image.shape[:2] != (profile["height"], profile["width"]):
                        raise ValueError("拍摄分辨率与标定参数不同，请重新启动本脚本")
                    filename = datetime.now().strftime("%H%M%S_%f.png")
                    success, png = cv2.imencode(".png", frame.image)
                    if not success:
                        raise OSError(f"原图编码失败 {filename}")
                    png.tofile(folder / filename)
                    metrics = analyze_board(frame.image, pattern, matrix, coeffs)
                    if metrics is None:
                        logger.warning("%s 已保存，未检出完整棋盘。请核对内角点数、清晰度和白边。", filename)
                        writer.writerow([filename, frame.metadata["frame_id"], "not_found", "", "", "", ""])
                    else:
                        logger.info("%s 中心=(%.0f, %.0f) 直线 RMS：原图 %.3f px，校正后 %.3f px",
                                    filename, *metrics)
                        writer.writerow([filename, frame.metadata["frame_id"], "ok", *metrics])
                    report.flush()
            finally:
                cv2.destroyAllWindows()


if __name__ == "__main__":
    device_sn = ""  # 唯一就绪彩色设备可留空
    inner_corners = (9, 6)  # 横、纵内角点数。10 × 7 个方格对应 (9, 6)
    output_dir = Path(__file__).resolve().parent / "data" / "board_distortion"
    capture_board(device_sn, inner_corners, output_dir)
