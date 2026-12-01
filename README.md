# Camera Server

在相机所在的 Windows 主机运行一个 Python 服务，客户端通过物理序列号（SN）查设备、拍照和订阅视频。当前支持一台或多台 Orbbec，每台可以单独启用彩色、深度或双流。Hik 2D 和 RealSense 已预留驱动位置。架构、同步语义和后续验收见[工程开发方案](docs/Python多相机服务工程开发方案.md)。

## 首次运行

1. 将 Orbbec 接到服务主机，确认设备驱动及 Orbbec SDK 运行时可用。项目环境为 Windows、Conda `camera-server`、Python 3.10.21，Python 包版本见 `requirements.txt`。
2. 打开 Anaconda Prompt，执行以下命令。如果是首次配置，先按[服务端配置](#服务端配置)核对序列号及两路采集规格。

   ```cmd
   conda activate camera-server
   cd /d E:\projects\camera-server
   python zmq_server.py
   ```

3. 打开第二个相同环境的终端，在仓库根目录运行 `python check_camera_service.py`。脚本先打印设备号及状态，再对唯一就绪设备逐项测试。多台就绪时，在脚本末尾填写 `device_sn`。远程连接时将 `host` 改为相机主机的局域网地址。
4. 服务端按 `Ctrl+C` 停止采集并释放设备及端口。

## 服务端配置

编辑 `configs/config.yaml` 后重启服务。[当前配置文件](configs/config.yaml)

| 配置位置 | 怎么填 |
| --- | --- |
| 单机 `camera.device_sn` | 填物理 SN。启动时本机恰有一台 Orbbec，也可以填空字符串自动选择。|
| 单机 `stream.type` | `color`、`depth` 或 `depth_and_color`。只为启用的流配置设备支持的宽、高、格式和帧率。|
| `stream.color` / `stream.depth` | 自动曝光开启时，手动曝光和增益留空。彩色自动白平衡开启时，手动白平衡留空。|
| `stream.align_mode` | 双流可选 `DISABLE`（原始坐标）、`SW_D2C`（主机把深度投影到彩色坐标）、`HW_D2C`（设备执行，需要兼容的彩色和深度 Profile）。单流使用 `DISABLE`。|
| 编码与缓存 | 单机 `stream.jpeg_quality`、多机 `encoding.jpeg_quality` 控制彩色 JPEG 质量（1–100）。`zmq.snapshot_max_frame_age_ms` 限制缓存帧龄，`zmq.send_hwm` 设置视频发送队列上限。|
| 日志 | 级别及保留数量由 `logging.level`、`logging.backup_count` 控制。日志写入 `project.directory` 下的 `logs/<项目名>.log`。|

**多机示例。** 保留 `project`、`logging`、`zmq`，用下面两段替换原来的 `camera` 和 `stream`。每台填写唯一物理 SN 和实际支持的 Profile。示例中的两台分别启用 RGB-D 和纯彩色。

```yaml
encoding: {jpeg_quality: 85}
cameras:
  - driver: orbbec
    device_sn: "OB-DEMO-01"
    streams: [color, depth]
    align_mode: DISABLE
    color: {width: 1280, height: 720, fps: 30, format: MJPG}
    depth: {width: 1280, height: 720, fps: 30, format: Y16}
  - driver: orbbec
    device_sn: "OB-DEMO-02"
    streams: [color]
    color: {width: 1280, height: 720, fps: 30, format: MJPG}
```

## 客户端接口

| 目的 | Python 调用 | 读取结果 |
| --- | --- | --- |
| 找设备号 | `client.list_devices()` | SN、品牌、型号、配置标志、状态。枚举异常见 `client.driver_errors`。|
| 查设备能力 | `client.get_device_info(sn)` | 硬件支持的流、已启用的流、实际 Profile、配对和时差校验能力。|
| 查运行状态 | `client.get_status(sn)` | 连接代次、各路最近帧号和帧龄、最近错误。|
| 拍照 | `client.capture(sn, streams, ...)` | 单彩色用 `("color",)`，单深度用 `("depth",)`，双流用 `("color", "depth")`。|
| 接入实时流 | `client.subscribe(sn, streams)` | 在 `with` 块内调用 `receive(timeout_ms)`，每次返回一帧。|

下面的示例从同一台就绪设备拍一组新 RGB-D 图，再订阅一帧彩色图。`frameset_id` 标识 SDK 帧组。若算法要求两帧设备时间戳相差至多 5 ms，可在 `capture` 调用中加 `max_skew_ms=5`。需要逐像素对应时，还应在服务端开启 D2C，并检查 `shot.aligned_to` 及输出尺寸。

```python
from camera_client import CameraClient

with CameraClient("127.0.0.1") as client:
    for device in client.list_devices():
        if device.state == "ready" and device.supports_frameset:
            sn = device.device_sn
            shot = client.capture(sn, ("color", "depth"), sample="next", timeout_ms=3000)
            color_bgr = shot.frames["color"].image
            depth = shot.frames["depth"]
            depth_mm = depth.image.astype("float32") * depth.depth_scale
            with client.subscribe(sn, ("color",)) as stream:
                live_frame = stream.receive(timeout_ms=3000)
            break
```

| 默认 TCP 端口 | 用途 | 客户端入口 |
| --- | --- | --- |
| 5560 · 控制 RPC v1 | 查询、单拍、同组拍照。由 `zmq.control_endpoint` 指定。 | `camera_client.py` 提供 `CameraClient` 和快速联调示例。|
| 5558 · 视频 PUB v2 | 按 SN 订阅，接收交错的独立帧。由 `zmq.publisher_endpoint` 指定。 | `zmq_client.py` 可预览；`aruco_detect.py` 可识别彩色图中的 ArUco 中心点。|
| 5559 · 兼容快照 v1 | 按路取最近缓存。由 `zmq.snapshot_endpoint` 指定。 | `zmq_snapshot_client.py` 可预览或保存图像，保存的深度 PNG 保留原始 16 位数值。|

## 如何测试

- **现场逐项测试**用 `python check_camera_service.py`。打开文件末尾的 `if __name__ == "__main__":`，按编号修改主机、SN、取帧方式、时差阈值、订阅帧数或超时。独立的 `test_*` 函数也可单独调用。[根目录测试脚本](check_camera_service.py)
- **观察结果**时，先确认目标 SN 为 `ready`，再看单拍显示的 `shape`、`dtype` 和深度比例，以及双拍显示的帧组号、设备时差和对齐目标。订阅按启用的每一路计数。纯彩色或纯深度配置仅执行适用的取图项。
- **无硬件回归**运行 `python -m unittest discover -s tests -v`。测试使用模拟相机和本机 ZeroMQ，覆盖配置、日志、取帧、配对、订阅、兼容快照、超时和重连。
- **查故障**时，服务连不上先核对主机和控制端口。设备显示 `discovered` 时核对 YAML 中的 SN；显示 `offline` 或 `error` 时用 `get_status(sn)["last_error"]` 查看具体原因。双流请求等不到符合条件的新组时会返回 `CAPTURE_TIMEOUT`。
