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

3. 打开第二个相同环境的终端，在仓库根目录运行 `python tests/check_list_devices.py` 查看设备号与状态。若目标设备已就绪并启用双流，再运行 `python tests/check_rgbd_capture.py` 拍一组彩色和深度图。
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

## 四个入口分别做什么

日常开发只需在相机主机运行一个 `zmq_server.py`，在业务程序中导入一个 `CameraClient`。预览窗口和旧系统联调各有独立工具。

| 文件 | 运行位置与默认 TCP 端口 | 职责 |
| --- | --- | --- |
| [zmq_server.py](zmq_server.py) | 相机主机监听 5560、5558、5559 | 读取配置，启动设备发现、采集和三个网络端点；退出时释放设备。|
| [camera_client.py](camera_client.py) | 业务程序连 5560，订阅时再连 5558 | 统一 Python API。查设备和状态、单拍、RGB-D 同组拍照、按流订阅；视频端口通过控制接口查询。|
| [zmq_client.py](zmq_client.py) | 预览端直连 5558 | 与 `CameraClient.subscribe()` 都接收视频。此工具只需 PUB 地址和 SN，可调接收队列并打开 OpenCV 预览。|
| [zmq_snapshot_client.py](zmq_snapshot_client.py) | 旧客户端直连 5559 | 与 `CameraClient.capture()` 都能拍照。旧协议按路读最近缓存，支持预览和保存；需要 RGB-D 同组保证时使用 `CameraClient.capture()`。|

## 如何逐项测试

先启动服务，再从仓库根目录运行需要的脚本。每个文件都有自己的测试函数，连接参数和调用都在末尾的 `if __name__ == "__main__":`。修改 `host` 可连接其他主机；`device_sn` 留空时选择唯一就绪设备。多台就绪或要查询某台离线设备时，填写其物理 SN。

| 功能 | 命令 | 看什么 |
| --- | --- | --- |
| 设备号 | `python tests/check_list_devices.py` | 设备清单、SN、状态和驱动枚举异常 |
| 基础信息 | `python tests/check_device_info.py` | 型号、已启用的流、实际 Profile、配对能力 |
| 运行状态 | `python tests/check_device_status.py` | 连接代次、帧龄、最近错误 |
| 彩色单拍 | `python tests/check_color_capture.py` | 帧号、BGR 三通道、`uint8` |
| 深度单拍 | `python tests/check_depth_capture.py` | 原始 `uint16` 和毫米换算比例 |
| RGB-D 同组拍照 | `python tests/check_rgbd_capture.py` | 帧组号、设备时差和对齐目标；可设置 `max_skew_ms` |
| 实时订阅 | `python tests/check_subscription.py` | 指定时限内每路收到的帧数 |
| 旧版快照 | `python tests/check_legacy_snapshot.py` | 5559 返回的各路缓存帧；同时填入 SN 和流名可单独测试此端口 |

取图脚本要求目标设备已启用对应流。设备显示 `discovered` 时核对配置中的 SN；显示 `offline` 或 `error` 时用状态脚本查看 `last_error`。
