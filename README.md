# Camera Server

Camera Server 为同一台 Windows 主机、同一会话中的可信客户端提供 Orbbec 相机拍照和流式取图。服务按物理序列号（SN）管理相机，持续采集彩色和深度图像。拍照和订阅共用一套共享内存缓冲区，客户端可以取得独立数组，也可以在读取期间直接访问只读视图。

[相机服务拍照与流式取图技术报告](docs/相机服务拍照与流式取图技术报告.md) 说明取图时序、内存占用和真机性能。[工程开发方案](docs/Python多相机服务工程开发方案.md) 列出协议字段、故障处理和版本迁移约定。

## 图像与通信

| 通道 | 内容 |
| --- | --- |
| 控制 RPC v2 · `127.0.0.1:5560` | 设备查询、选帧、获取帧描述符与释放读取权 |
| 帧通知 v3 · `127.0.0.1:5558` | 按 SN 通知订阅者有新帧可读，慢客户端可能跳帧 |
| Windows 共享内存 | OpenCV BGR `uint8` 彩色图和 `uint16` 深度图。非零深度计数乘以 `depth_scale` 得到毫米，零表示无效测量 |

ZeroMQ 只传递元数据。相机输出的 MJPG 在服务端解码一次，取图过程无需再次编码或读写图片文件。服务和客户端需使用匹配的协议版本。

## ZeroMQ 接口

控制端口提供 5 个操作。客户端使用 REQ 套接字，每次发送一个 JSON 对象，收到响应后再发送下一条。请求包含 `rpc_version`（当前为 `2`）、唯一的 `request_id`、操作名 `op` 和参数对象 `params`。响应回显版本和请求 ID，成功时包含 `result`，失败时包含 `error.code` 和 `error.message`。

| `op` 与接口测试 | 必填 `params` | 结果 |
| --- | --- | --- |
| [`list_devices`](tests/check_list_devices.py) | `{}` | 已配置和已发现的设备、状态、驱动枚举错误及通知端口 |
| [`get_device_info`](tests/check_get_device_info.py) | `device_sn` | 设备型号、支持和启用的流、实际采集规格、对齐目标及通知端口 |
| [`get_status`](tests/check_get_status.py) | `device_sn` | 连接状态、各路帧号与帧龄、未释放的读取权数、丢弃计数和最近错误 |
| [`capture`](tests/check_capture.py) | `device_sn`、`streams` | 帧描述符、共享内存映射名、读取凭证 `lease_id` 及到期时间 |
| [`release`](tests/check_release.py) | `device_sn`、`lease_id` | 释放该次取图的读取权，成功返回 `{}` |

`capture` 的 `streams` 可以是 `["color"]`、`["depth"]` 或 `["color", "depth"]`。双流默认要求同组，原始 RPC 需显式指定 `require_color_alignment: true` 才要求深度对齐到彩色。`sample` 可选 `latest` 或 `next`，`timeout_ms` 限定等待时间，`max_skew_ms` 限制同组成员的设备时间差。

订阅客户端通过 SUB 套接字按 SN 接收[新帧通知](tests/check_notification.py)，再通过控制端口调用 `capture` 和 `release`。接口测试直接使用 [pyzmq 收发 JSON](tests/_support.py)。[CameraClient](camera_client.py) 为业务代码封装了这些步骤。

## 拍照

```python
from camera_client import CameraClient

with CameraClient("目标相机SN") as camera:
    image_arr, depth_arr = camera.capture()
    shot = camera.capture(sample="next", timeout_ms=2000)
    y, x = shot.depth.shape[0] // 2, shot.depth.shape[1] // 2
    raw = int(shot.depth[y, x])
    depth_mm = raw * shot.depth_scale if raw else None
```

`capture()` 返回可解包的 `CaptureResult`。默认要求同一 SDK 帧组、深度已投影到彩色像素网格且尺寸一致。返回的数组可修改，客户端关闭后仍有效。

| 需求 | 调用 |
| --- | --- |
| 最快取得近期缓存，允许重复 | `camera.capture()` |
| 等待受理后两路都更新 | `camera.capture(sample="next")` |
| 单独获取 BGR 或原始深度 | `camera.capture_color()` 或 `camera.capture_depth()` |
| 获取单路并保留元数据 | `camera.capture(streams=("depth",))` |
| 只要求同组，允许未对齐或不同尺寸 | `camera.capture(streams=("color", "depth"))` |
| 查询设备、活动规格和状态 | `camera.list_devices()`、`camera.get_device_info()`、`camera.get_status()` |

需要按设备时间戳限制两路时差时，给双流调用传入 `max_skew_ms`。缺少可比较的设备时间戳会返回 `SYNC_UNSUPPORTED`。同组和 D2C 均不能证明两路同时曝光。所有拍照复用持续采集，`next` 以服务端收到新帧为准，不触发硬件快门。

## 推流和只读访问

```python
from camera_client import CameraClient

with CameraClient("目标相机SN") as camera:
    with camera.acquire() as shot:
        # 在此处完成只读处理。需要长期保存时在块内复制。
        image_mean = shot.color.mean()
        depth_scale = shot.depth_scale

    with camera.subscribe() as stream:
        image_arr, depth_arr = stream.receive(timeout_ms=2000)
        with stream.acquire(timeout_ms=2000) as frame:
            valid_count = int((frame.depth > 0).sum())
```

- `capture()` 和 `receive()` 在客户端各复制一次所需数组。两种 `acquire()` 都直接映射只读图像，**仅在对应的 with 块内使用**。不要将视图、切片或裸指针交给晚于该块执行的任务。
- 订阅默认每次返回一组对齐图像。单流可用 `camera.subscribe(streams=("color",))`。通知只负责唤醒，实际读取最新有效数据，慢客户端可能跳帧。
- 每个线程使用独立的 `CameraClient`。跨设备查询可使用 `CameraClient()`，在调用时传入 `sn`。默认控制端口为 5560，可通过 `control_port` 修改。
- 需要落盘时，客户端可显式调用 `snapshot_store.save_snapshot(shot, Path("data/snapshots"))`。每次生成独立目录，保存各路 PNG 和包含深度比例、帧组号、时间戳的 JSON。此工具不参与正常取图。

## 服务端配置

[配置文件](configs/config.yaml) 定义每台相机的采集规格、共享内存和通信参数。[Python 依赖版本](requirements.txt) 单独维护。

| 配置位置 | 含义与约束 |
| --- | --- |
| `cameras[].device_sn`、`driver` | 每台相机一个条目，填写唯一的物理 SN（带引号）和驱动名。当前使用 `orbbec`。|
| `cameras[].streams` | 写入 `color` 就启用彩色流，写入 `depth` 就启用深度流，至少填写一路。|
| 每路的 `profile` | `width` 和 `height` 分别填写像素宽度和高度，均为正整数。两者与 `format`、`fps` 须为相机支持的同一采集规格。深度填写对齐前的原生分辨率。|
| `color.exposure` | `auto` 控制自动曝光。设为 `false` 后可填 `time_us`（微秒）和 `gain`。Gemini 2 和 336L 的 10 ms 均填 `10000`，336L 只接受 100 µs 的整数倍。组内还可设置 `brightness`、`power_line_frequency`。|
| `color.white_balance`、`color.image` | `white_balance.auto` 设为 `false` 后可填 `temperature_k`（K）。`image` 组控制锐化、饱和度和对比度。可选组可省略，控制项省略或填 `null` 均跳过写入。|
| `streams.depth.align_mode` | 默认 `DISABLE`，输出原始深度坐标。同时启用彩色流时，可用 `SW_D2C` 在主机上将深度投影到彩色坐标，或用 `HW_D2C` 在设备上执行对齐。硬件对齐需要两路 Profile 兼容。|
| `shared_memory.slots` | 每台相机每路共享内存槽数，至少 3。默认三槽按实际输出大小逐步分配并循环复用。|
| `shared_memory.lease_timeout_ms` | 读取权的回收时限，默认 10000 ms。超过时限后，旧映射在下次写入前被替换，仍在读取的客户端不会看到新帧覆盖旧数据。|
| `zmq` | `snapshot_max_frame_age_ms` 限制帧龄，`send_hwm` 限制通知队列。两个端点均须绑定到 `127.0.0.1`。|
| 日志 | 级别及保留数量由 `logging.level`、`logging.backup_count` 控制。日志写入 `project.directory` 下的 `logs/<项目名>.log`。|

Gemini 2 的彩色采集为 1920×1080 MJPG，深度采集为 1280×800 Y16，两路均配置为 30 FPS。`SW_D2C` 将深度投影到彩色像素网格，输出 1080 行、1920 列。对同组图像，彩色像素 `color[v, u]` 对应的毫米深度为 `depth[v, u] * depth_scale`，深度值为 0 表示该位置没有有效测量。Gemini 336L 的双流配置为 1280×720、30 FPS，也使用 `SW_D2C`。`active_profiles` 显示采集规格，实际输出尺寸见帧元数据。

当前配置包含两台 Gemini 2 和一台 Gemini 336L，三台均使用 `SW_D2C`。只连接其中一台时，该设备可以采集，未接入的 SN 仍列在设备清单中。全部离线时也可查询设备和状态，向离线 SN 拍照返回 `DEVICE_OFFLINE`。服务按 SN 在后台重试，间隔最长 15 秒，接入已配置的设备后自动使用该条目的参数。

以下配置片段分别表示对齐的 RGB-D 双流和纯彩色单流。仅采集原始深度时，`streams` 中只包含 `depth`，对齐模式默认为 `DISABLE`。

```yaml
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
