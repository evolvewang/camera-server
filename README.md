# Camera Server

在相机所在的 Windows 主机运行一个 Python 服务，客户端通过物理序列号（SN）查设备、拍照和订阅视频。当前支持一台或多台 Orbbec，每台可以单独启用彩色、深度或双流。Hik 2D 和 RealSense 已预留驱动位置。架构、同步语义和后续验收见[工程开发方案](docs/Python多相机服务工程开发方案.md)。

## 首次运行

1. 将 Orbbec 接到服务主机，确认设备驱动及 Orbbec SDK 运行时可用。项目环境为 Windows、Conda `camera-server`、Python 3.10.22（允许 3.10.x 补丁版本差异），Python 包版本见 `requirements.txt`。
2. 打开 Anaconda Prompt，执行以下命令。如果是首次配置，先按[服务端配置](#服务端配置)核对序列号及两路采集规格。

   ```cmd
   conda activate camera-server
   cd /d E:\projects\camera-server
   python zmq_server.py
   ```

3. 打开第二个相同环境的终端，在仓库根目录运行 `python tests/check_list_devices.py` 查看设备号与状态。若目标设备已就绪并启用双流，再运行 `python tests/check_rgbd_capture.py` 拍一组彩色和深度图。
4. 服务端按 `Ctrl+C` 停止采集并释放设备及端口。

默认的 5558、5559 和 5560 监听所有网卡，服务没有身份认证和传输加密。请限制在可信网络内使用。仅本机使用时，可将配置中三个端点的 `0.0.0.0` 都改为 `127.0.0.1`。

目前可直接使用上述 Windows 启动方式。仓库中的 `docker-compose.yml` 引用了缺失的 `Dockerfile`，无法从当前仓库直接构建容器镜像。

## 服务端配置

编辑 `configs/config.yaml` 后重启服务。[当前配置文件](configs/config.yaml)

| 配置位置 | 怎么填 |
| --- | --- |
| `cameras[].device_sn`、`driver` | 每台相机一个条目，填写唯一的物理 SN（带引号）和驱动名。当前使用 `orbbec`。|
| `cameras[].streams` | 写入 `color` 就启用彩色流，写入 `depth` 就启用深度流，至少填写一路。|
| 每路的 `profile` | `width` 和 `height` 分别填写像素宽度和高度，均为正整数。两者与 `format`、`fps` 须为相机支持的同一采集规格。深度填写对齐前的原生分辨率。|
| `color.exposure` | `auto` 控制自动曝光。设为 `false` 后可填 `time_us`（微秒）和 `gain`。Gemini 2 和 336L 的 10 ms 均填 `10000`，336L 只接受 100 µs 的整数倍。组内还可设置 `brightness`、`power_line_frequency`。|
| `color.white_balance`、`color.image` | `white_balance.auto` 设为 `false` 后可填 `temperature_k`（K）。`image` 组控制锐化、饱和度和对比度。可选组可省略，控制项省略或填 `null` 均跳过写入。|
| `streams.depth.align_mode` | 默认 `DISABLE`，输出原始深度坐标。同时启用彩色流时，可用 `SW_D2C` 在主机上将深度投影到彩色坐标，或用 `HW_D2C` 在设备上执行对齐。硬件对齐需要两路 Profile 兼容。|
| 编码与缓存 | 所有设备共用 `encoding.jpeg_quality` 控制彩色 JPEG 质量（1–100）。`zmq.snapshot_max_frame_age_ms` 限制缓存帧龄，`zmq.send_hwm` 设置视频发送队列上限。|
| 日志 | 级别及保留数量由 `logging.level`、`logging.backup_count` 控制。日志写入 `project.directory` 下的 `logs/<项目名>.log`。|

Gemini 2 的彩色采集为 1920×1080 MJPG，深度采集为 1280×800 Y16，两路均配置为 30 FPS。`SW_D2C` 将深度投影到彩色像素网格，输出 1080 行、1920 列。对同组图像，彩色像素 `color[v, u]` 对应的毫米深度为 `depth[v, u] * depth_scale`，深度值为 0 表示该位置没有有效测量。Gemini 336L 的双流配置为 1280×720、30 FPS，也使用 `SW_D2C`。`active_profiles` 显示采集规格，实际输出尺寸见帧元数据。

当前配置包含两台 Gemini 2 和一台 Gemini 336L，三台均使用 `SW_D2C`。只连接其中一台时，该设备可以采集，未接入的 SN 仍列在设备清单中。全部离线时也可查询设备和状态，向离线 SN 拍照返回 `DEVICE_OFFLINE`。服务按 SN 在后台重试，间隔最长 15 秒，接入已配置的设备后自动使用该条目的参数。

下面的例子分别启用深度对齐到彩色的 RGB-D 和纯彩色。仅采集原始深度时，只写 `streams.depth` 并省略 `align_mode`。服务兼容分开填写 `width`、`height` 的平铺配置、旧版多机流名列表及旧单机 `camera` 和 `stream` 配置。同一路迁移到分组格式时，一并迁移采集规格与彩色控制。旧彩色 `exposure` 数值沿用 SDK 原始单位；迁移到 `exposure.time_us` 时，Gemini 2 原值照填，336L 原值乘 100。旧单机配置留空 SN 时，启动时需恰好发现一台 Orbbec。

```yaml
encoding: {jpeg_quality: 85}
cameras:
  - driver: orbbec
    device_sn: "OB-DEMO-01"
    streams:
      color:
        profile: {width: 1280, height: 720, fps: 30, format: MJPG}
        exposure: {auto: true}
        white_balance: {auto: true}
      depth:
        profile: {width: 1280, height: 720, fps: 30, format: Y16}
        align_mode: SW_D2C
  - driver: orbbec
    device_sn: "OB-DEMO-02"
    streams:
      color:
        profile: {width: 1280, height: 720, fps: 30, format: MJPG}
```

## 客户端接口

### 一次请求获取对齐的 RGB 和深度

目标相机须启用 `color`、`depth` 以及 `streams.depth.align_mode: SW_D2C`（或设备支持的 `HW_D2C`）。服务启动后可以运行 `python tests/check_aligned_rgbd.py`，也可以直接在业务代码中取数组：

```python
from camera_client import CameraClient

with CameraClient("127.0.0.1") as client:
    frame = client.get_rgbd_frame("目标相机SN")
    rgb = frame.rgb      # uint8，H × W × 3，顺序为 R、G、B
    depth = frame.depth  # uint16，H × W，与彩色像素坐标一致
    y, x = depth.shape[0] // 2, depth.shape[1] // 2
    depth_mm = float(depth[y, x]) * frame.depth_scale if depth[y, x] else None
```

默认 `sample="latest"` 返回最近的完整 SDK 帧组，并受 `snapshot_max_frame_age_ms` 限制。连续调用可以返回同一组。使用 `sample="next"` 等待两路帧都更新，可设置 `timeout_ms`（默认 1000）。两种模式都复用持续采集，均不触发硬件快门。

`supports_skew_check` 根据当前连接最近完整帧组的设备时间戳报告。两路时间戳可比较时，`frame.skew_ms` 为实测差值，否则为 `None`。指定 `max_skew_ms=5` 等阈值时，仅接受有可比时间戳且满足该阈值的帧组。缺少可比时间戳时返回 `SYNC_UNSUPPORTED`。同组和 D2C 不保证两路同时曝光，也无法单凭输出尺寸证明空间配准精度。

其他语言可向 5560 发送单段 REQ：

```json
{"rpc_version":1,"request_id":"shot-1","op":"get_rgbd_frame","params":{"device_sn":"目标相机SN"}}
```

成功响应依次为 JSON、彩色 JPEG 字节、无损深度 PNG16 字节。JSON 的 `result` 包含 `device_sn`、`generation`、`frameset_id`、`pairing`、`skew_ms`、`clock_domain`、`aligned_to` 和按彩色、深度排列的 `frames` 元数据，毫米比例为 `frames[1].depth_scale`。失败时只返回错误 JSON。双流未启用时返回 `STREAM_DISABLED`，设备未开启 D2C 或输出尺寸不匹配时返回 `ALIGNMENT_UNAVAILABLE`，等待新帧超时返回 `CAPTURE_TIMEOUT`。

### 照片落盘与同机共享内存

服务进程只缓存各路最新帧和最近完整帧组，断开连接会清空缓存。客户端的 `capture()` 和 `get_rgbd_frame()` 都可以配合 [snapshot_store.py](snapshot_store.py) 使用。两种保存方式按需启用，默认不会写盘或创建共享内存。

```python
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from camera_client import CameraClient
from snapshot_store import SharedSnapshot, save_snapshot, share_snapshot


def count_valid_pixels(ref: SharedSnapshot) -> int:
    images = ref.read()
    return int((images["depth"] > 0).sum())


if __name__ == "__main__":
    sn = "目标相机SN"
    with CameraClient("127.0.0.1") as client:
        shot = client.get_rgbd_frame(sn, sample="next", timeout_ms=3000)
    folder = save_snapshot(shot, Path("data/snapshots"))
    with ProcessPoolExecutor(max_workers=1) as pool, share_snapshot(shot) as ref:
        valid_pixels = pool.submit(count_valid_pixels, ref).result()
```

- **落盘** 每次生成一个独立目录，按请求的流保存 `color.png`、`depth.png` 和 `metadata.json`。元数据记录文件名、设备、代次、配对、对齐、帧组、深度比例和原始传输元数据 `source_frames`。彩色 PNG 保留客户端 JPEG 解码后的像素。用 OpenCV 读彩色 PNG 得到 BGR，深度 PNG 用 `cv2.IMREAD_UNCHANGED` 读为 `uint16`。非零深度乘 `depth_scale` 得到毫米。
- **共享内存** 每次只共享一份已解码的快照。将轻量描述对象 `ref` 传给同机 Python 进程，在生产者退出 `with` 前完成读取。图像保存在命名共享内存中，`ref.read()` 复制出独立数组，退出后仍可使用。数组键为 `color` 和/或 `depth`。`ref.metadata["color_order"]` 对 `get_rgbd_frame()` 为 RGB，对 `capture()` 的彩色图为 BGR。此接口保留服务端到客户端的 ZMQ 传输，不提供持续更新的共享视频缓冲区。
- **旧版快照** `zmq_snapshot_client.py` 的 `save_dir` 启用时保存 JPG、PNG 和对应 JSON，深度比例见 `source_frames.depth.depth_scale`。5559 独立读取各路缓存，无法保证同一帧组。

### 其他查询、拍照与订阅接口

| 目的 | Python 调用 | 读取结果 |
| --- | --- | --- |
| 找设备号 | `client.list_devices()` | SN、品牌、型号、配置标志、状态。枚举异常见 `client.driver_errors`。|
| 查设备能力 | `client.get_device_info(sn)` | 硬件支持的流、已启用的流、实际 Profile、配对和时差校验能力。|
| 查运行状态 | `client.get_status(sn)` | 连接代次、各路最近帧号和帧龄、最近错误。|
| 拍照 | `client.capture(sn, streams, ...)` | 单彩色用 `("color",)`，单深度用 `("depth",)`，双流用 `("color", "depth")`。|
| 接入实时流 | `client.subscribe(sn, streams)` | 在 `with` 块内调用 `receive(timeout_ms)`，每次返回一帧。|

视频通过 ZeroMQ PUB/SUB 按 SN 推送，每次收到的是单路图像。订阅者处理过慢时可能丢帧。连续收到的彩色和深度帧没有同组保证，需要配对时调用双流拍照接口。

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

**测 ArUco 中心深度抖动**可运行 `python aruco_pixel_depth.py`。固定相机和纸张，在脚本末尾设置 `duration_seconds`（默认 30 秒）、`marker_ids`（默认 0～23）、字典和预览开关。脚本连续请求新的对齐 RGB-D 帧组，逐码读取当帧中心的单像素深度，同时读取该码首次识别的固定像素作为对照。Q 或 Esc 可提前结束并保存。

每次结果在 `data/depth_jitter/<时间>/`。`samples.csv` 每个采样帧对每个目标 ID 保留一行，含帧号、像素和深度；漏检、重复 ID 和无效深度分别标记。`summary.csv` 汇总各码有效数、平均深度、深度标准差、峰峰值、P95−P05、中心像素波动和固定像素深度标准差。零深度不计入毫米统计；中心波动按实际采样的整数像素计算。`run.json` 记录设备、实际采集规格、目标时长、实测时长和分析帧组数。

**手持相机检查棋盘格畸变**时，在相机主机启动服务，并在第二个终端运行 `python check_board_distortion.py`。先在脚本末尾按实物填写 `inner_corners`（列、行内角点数）。将预览窗口置于前台，停稳后按空格拍摄，按 Q 或 Esc 结束。每次运行的原始彩色 PNG、对应彩色标定参数和逐张 `results.csv` 保存在 `data/board_distortion/` 的时间子目录。比较同一张图的 `raw_rms_px` 和 `corrected_rms_px` 可判断校正后棋盘格行列是否更直。该分析只使用彩色流。

先启动服务，再从仓库根目录运行需要的脚本。每个文件都有自己的测试函数，连接参数和调用都在末尾的 `if __name__ == "__main__":`。修改 `host` 可连接其他主机；`device_sn` 留空时选择唯一就绪设备。多台就绪或要查询某台离线设备时，填写其物理 SN。

| 功能 | 命令 | 看什么 |
| --- | --- | --- |
| 设备号 | `python tests/check_list_devices.py` | 设备清单、SN、状态和驱动枚举异常 |
| 基础信息 | `python tests/check_device_info.py` | 型号、已启用的流、实际 Profile、配对能力 |
| 运行状态 | `python tests/check_device_status.py` | 连接代次、帧龄、最近错误 |
| 彩色单拍 | `python tests/check_color_capture.py` | 帧号、BGR 三通道、`uint8` |
| 深度单拍 | `python tests/check_depth_capture.py` | 原始 `uint16` 和毫米换算比例 |
| RGB-D 同组拍照 | `python tests/check_rgbd_capture.py` | 帧组号、设备时差和对齐目标；可设置 `max_skew_ms` |
| 对齐的 RGB-D 数组 | `python tests/check_aligned_rgbd.py` | RGB 与深度数组的形状、帧组号、设备时差、中心像素颜色与毫米深度。设置 `save_dir` 可一并落盘 |
| 实时订阅 | `python tests/check_subscription.py` | 指定时限内每路收到的帧数 |
| 旧版快照 | `python tests/check_legacy_snapshot.py` | 5559 返回的各路缓存帧；同时填入 SN 和流名可单独测试此端口 |

取图脚本要求目标设备已启用对应流。设备显示 `discovered` 时核对配置中的 SN；显示 `offline` 或 `error` 时用状态脚本查看 `last_error`。

无硬件回归测试可在项目根目录运行 `python -m unittest discover -s tests -v`，测试使用模拟帧、临时回环端口和本机子进程。
