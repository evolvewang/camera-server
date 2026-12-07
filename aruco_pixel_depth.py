"""定时监测 ArUco 中心像素位置及其对齐深度，同时记录固定像素对照。"""
import csv
import json
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

from camera.models import CameraError
from camera_client import CameraClient
from core.logger import get_logger


logger = get_logger(__name__)
SAMPLE_FIELDS = ("elapsed_s", "frameset_id", "depth_frame_id", "timestamp", "id", "status",
                 "u", "v", "z_mm", "fixed_u", "fixed_v", "fixed_z_mm")


def marker_centers(detector: cv2.aruco.ArucoDetector, color: np.ndarray) -> list:
    """以两条对角线的交点估计透视图中码的中心，返回最近的整数像素。"""
    corners, ids, _ = detector.detectMarkers(color)
    markers = []
    if ids is not None:
        for marker_id, points in zip(ids.ravel(), corners):
            quad = points.reshape(4, 2)
            hom = np.column_stack((quad, np.ones(4)))
            center = np.cross(np.cross(hom[0], hom[2]), np.cross(hom[1], hom[3]))
            if abs(center[2]) > 1e-9:
                pixel = np.rint(center[:2] / center[2]).astype(int)
                markers.append((int(marker_id), quad, (int(pixel[0]), int(pixel[1]))))
    return sorted(markers, key=lambda marker: marker[0])


def pixel_depth(depth: np.ndarray, pixel: tuple[int, int], scale: float) -> float | None:
    """读取单像素深度，越界和零值记为缺测。"""
    u, v = pixel
    if 0 <= u < depth.shape[1] and 0 <= v < depth.shape[0]:
        raw = int(depth[v, u])
        if raw:
            return raw * scale
    return None


def draw_markers(color: np.ndarray, markers: list, depth: np.ndarray, scale: float) -> list[str]:
    """在预览图中标记中心，零深度表示该像素无有效读数。"""
    height, width = depth.shape
    if color.shape[:2] != (height, width):
        raise ValueError("对齐深度和彩色图尺寸不一致")
    labels = []
    for marker_id, quad, (u, v) in markers:
        z = pixel_depth(depth, (u, v), scale)
        value = f"{z:.1f}mm" if z is not None else "N/A"
        label = f"ID {marker_id} ({u},{v}) {value}"
        labels.append(label)
        cv2.polylines(color, [np.rint(quad).astype(np.int32)], True, (0, 220, 0), 2)
        cv2.drawMarker(color, (u, v), (0, 0, 255), cv2.MARKER_CROSS, 12, 2)
        origin = (max(0, min(u + 4, width - 34)), max(16, v - 7))
        for ink, thickness in (((0, 0, 0), 3), ((0, 255, 255), 1)):
            cv2.putText(color, str(marker_id), origin, cv2.FONT_HERSHEY_SIMPLEX, 0.5, ink, thickness, cv2.LINE_AA)
    return labels


def preview_image(color: np.ndarray, labels: list[str]) -> np.ndarray:
    """把读数列在图像右侧，避免相邻标记的文字相互遮挡。"""
    lines = ["Marker    (u,v)    depth"] + (labels or ["No markers"])
    bottom = max(0, len(lines) * 25 + 8 - color.shape[0])
    canvas = cv2.copyMakeBorder(color, 0, bottom, 0, 300, cv2.BORDER_CONSTANT, value=(32, 32, 32))
    for row, line in enumerate(lines):
        cv2.putText(canvas, line, (color.shape[1] + 8, 22 + row * 25),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.56, (230, 230, 230), 1, cv2.LINE_AA)
    return canvas


def sample_markers(markers, ids, anchors, depth, scale):
    by_id = defaultdict(list)
    for marker_id, _, pixel in markers:
        by_id[marker_id].append(pixel)
    for marker_id in ids:
        pixels = by_id[marker_id]
        u = v = z = None
        status = "duplicate_id" if pixels else "missing"
        if len(pixels) == 1:
            u, v = pixels[0]
            anchors.setdefault(marker_id, pixels[0])
            z = pixel_depth(depth, pixels[0], scale)
            status = "ok" if z is not None else "no_depth"
        fixed = anchors.get(marker_id)
        fixed_z = pixel_depth(depth, fixed, scale) if fixed is not None else None
        yield (marker_id, status, u, v, z, *(fixed or (None, None)), fixed_z)


def summarize(folder: Path, ids: tuple[int, ...]) -> list[dict]:
    """逐 ID 统计整数中心的位置和有效毫米深度；标准差采用总体标准差。"""
    data = defaultdict(list)
    with (folder / "samples.csv").open(encoding="utf-8-sig", newline="") as source:
        for row in csv.DictReader(source):
            data[int(row["id"])].append(row)
    summaries = []
    for marker_id in ids:
        rows = data[marker_id]
        found = [r for r in rows if r["u"]]
        uv = np.array([(int(r["u"]), int(r["v"])) for r in found])
        z = np.array([float(r["z_mm"]) for r in rows if r["z_mm"]])
        fixed_z = np.array([float(r["fixed_z_mm"]) for r in rows if r["fixed_z_mm"]])
        stats = dict(id=marker_id, frames=len(rows), detected=len(found), valid_z=z.size,
                     missed=sum(r["status"] == "missing" for r in rows),
                     duplicate=sum(r["status"] == "duplicate_id" for r in rows),
                     no_depth=len(found) - z.size, fixed_valid_z=fixed_z.size)
        stats.update(mean_u=uv[:, 0].mean() if found else None, mean_v=uv[:, 1].mean() if found else None,
                     u_span_px=np.ptp(uv[:, 0]) if found else None, v_span_px=np.ptp(uv[:, 1]) if found else None,
                     center_rms_px=np.sqrt(uv.var(axis=0).sum()) if len(found) >= 2 else None,
                     mean_z_mm=z.mean() if z.size else None, min_z_mm=z.min() if z.size else None,
                     max_z_mm=z.max() if z.size else None, std_z_mm=z.std() if z.size >= 2 else None,
                     span_z_mm=np.ptp(z) if z.size >= 2 else None,
                     p95_p05_mm=np.percentile(z, 95) - np.percentile(z, 5) if z.size >= 2 else None,
                     fixed_std_z_mm=fixed_z.std() if fixed_z.size >= 2 else None)
        summaries.append(stats)
    with (folder / "summary.csv").open("w", encoding="utf-8-sig", newline="") as dest:
        writer = csv.DictWriter(dest, fieldnames=summaries[0].keys())
        writer.writeheader()
        writer.writerows(summaries)
    return summaries


def preview(host: str, device_sn: str, dictionary_id: int, *, duration_seconds: float = 30,
            marker_ids: tuple[int, ...] = tuple(range(24)), show_preview: bool = True,
            output_dir: Path = Path(__file__).resolve().parent / "data" / "depth_jitter") -> Path:
    """在给定时段内取新的 RGB-D 帧组，返回含逐帧测量、逐码统计和运行记录的目录。"""
    if not np.isfinite(duration_seconds) or duration_seconds <= 0:
        raise ValueError("监测时长必须是有限正数")
    if not marker_ids or len(set(marker_ids)) != len(marker_ids):
        raise ValueError("请指定不重复的目标 ID")
    detector = cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(dictionary_id))
    window = "ArUco depth monitor | Q: finish"
    with CameraClient(host) as client:
        if not device_sn:
            ready = [d.device_sn for d in client.list_devices() if d.state == "ready" and d.supports_frameset]
            if len(ready) != 1:
                raise ValueError(f"就绪 RGB-D 设备 {ready}，请检查服务或在入口指定 device_sn")
            device_sn = ready[0]
        info = client.get_device_info(device_sn)
        folder = output_dir / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        folder.mkdir(parents=True)
        run = dict(device_sn=device_sn, model=info.model, profiles=info.active_profiles,
                   requested_s=duration_seconds, marker_ids=marker_ids, dictionary_id=dictionary_id,
                   frames=0, timeouts=0, status="interrupted")
        anchors = {}
        start = time.monotonic()
        try:
            if show_preview:
                cv2.namedWindow(window, cv2.WINDOW_NORMAL)
            with (folder / "samples.csv").open("w", newline="", encoding="utf-8-sig") as dest:
                writer = csv.writer(dest)
                writer.writerow(SAMPLE_FIELDS)
                start = time.monotonic()
                deadline = start + duration_seconds
                logger.info("开始监测 %s，时长 %s 秒，结果目录 %s", device_sn, duration_seconds, folder)
                while time.monotonic() < deadline:
                    timeout_ms = max(1, min(3000, int((deadline - time.monotonic()) * 1000)))
                    try:
                        shot = client.capture(device_sn, ("color", "depth"), sample="next",
                                              pairing="frameset", timeout_ms=timeout_ms)
                    except CameraError as exc:
                        if exc.code != "CAPTURE_TIMEOUT":
                            raise
                        run["timeouts"] += 1
                        continue
                    received = time.monotonic()
                    if received > deadline:
                        break
                    color = shot.frames["color"].image
                    depth = shot.frames["depth"]
                    if shot.aligned_to != "color" or depth.image.shape != color.shape[:2]:
                        raise ValueError("需要与彩色图同尺寸、已对齐到彩色的深度图，请检查服务端 D2C 配置")
                    if run.setdefault("generation", shot.generation) != shot.generation:
                        raise RuntimeError("监测期间设备重连，请重新采集")
                    markers = marker_centers(detector, color)
                    key = (round(received - start, 6), shot.frameset_id,
                           depth.metadata["frame_id"], depth.metadata["timestamp"])
                    for values in sample_markers(markers, marker_ids, anchors, depth.image, depth.depth_scale):
                        writer.writerow((*key, *values))
                    run["frames"] += 1
                    if show_preview:
                        labels = draw_markers(color, markers, depth.image, depth.depth_scale)
                        cv2.imshow(window, preview_image(color, labels))
                        if ((cv2.waitKey(1) & 0xff) in (27, ord("q"), ord("Q")) or
                                cv2.getWindowProperty(window, cv2.WND_PROP_VISIBLE) < 1):
                            run["status"] = "stopped_early"
                            break
                if run["status"] != "stopped_early":
                    run["status"] = "complete" if run["frames"] else "no_frames"
        finally:
            run["elapsed_s"] = round(time.monotonic() - start, 4)
            if show_preview:
                cv2.destroyAllWindows()
            (folder / "run.json").write_text(json.dumps(run, indent=2, ensure_ascii=False), encoding="utf-8")
            if (folder / "samples.csv").exists():
                for stats in summarize(folder, marker_ids):
                    if stats["std_z_mm"] is None:
                        logger.info("ID %d 深度有效样本 %d，无法估计抖动", stats["id"], stats["valid_z"])
                    else:
                        logger.info("ID %d 有效 %d/%d，平均 %.2f mm，标准差 %.3f mm，峰峰值 %.1f mm",
                                    stats["id"], stats["valid_z"], stats["frames"], stats["mean_z_mm"],
                                    stats["std_z_mm"], stats["span_z_mm"])
            logger.info("采集结束：%s，%d 个帧组。逐码统计见 %s", run["status"], run["frames"], folder / "summary.csv")
        return folder


if __name__ == "__main__":
    host = "127.0.0.1"
    device_sn = ""  # 多台就绪 RGB-D 相机时填写目标设备 SN
    dictionary_id = cv2.aruco.DICT_4X4_50
    duration_seconds = 30
    marker_ids = tuple(range(24))  # 当前 A4 板的 ID 为 0～23
    show_preview = True
    preview(host, device_sn, dictionary_id, duration_seconds=duration_seconds,
            marker_ids=marker_ids, show_preview=show_preview)
