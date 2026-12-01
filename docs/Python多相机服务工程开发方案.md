# Python 多相机服务工程开发方案

相机主机负责发现设备、持续采集和发布图像。算法程序只持有主机地址、物理序列号（SN）和流名，厂商 SDK 留在相机主机。`vision-svr` 提供多品牌接入和掉线恢复的设计参考。本期面向面阵相机，先打通 Orbbec；客户端用法、配置示例和启动命令见 [README](../README.md)。

## 对外契约

| 业务问题 | 接口 | 约定 |
| --- | --- | --- |
| 现场有哪些设备？ | `list_devices()` | 合并已配置设备与驱动发现的设备。已配置的离线设备仍保留 SN；枚举失败可查驱动诊断。|
| 这台设备支持什么？ | `get_device_info(sn)` | `supported_streams` 表示硬件能力，`enabled_streams` 表示部署配置，`active_profiles` 表示本次实际打开的规格。未知信息可为空。|
| 现在能取图吗？ | `get_status(sn)` | 返回连接状态、代次、最近错误、各路最近帧号与帧龄。会话从连接、等待首帧进入 `ready`。|
| 取一张或一组图 | `capture(sn, streams, ...)` | 一次请求针对一台相机。成功时返回全部所请求的帧，按 `color`、`depth` 取图。|
| 连续接入图像 | `subscribe(sn, streams)` | 可为不同 SN 分别订阅。每次接收一张图，慢客户端可能丢帧。需要配对的算法调用双流拍照。|

彩色图解码为 OpenCV 三通道 BGR `uint8`。深度图保留单通道 `uint16` 和正的 `depth_scale`，原始值乘比例得到毫米。SN 为设备唯一标识，多机配置逐台声明 SN 和启用流。

## RGB-D 拍照的三个条件

| 条件 | 可选项 | 成功的含义 |
| --- | --- | --- |
| 数据新鲜度 | `sample="latest"` 或 `"next"` | `latest` 立即取未过期的缓存。`next` 等待请求受理后各路均有新成员，采集管线持续运行。|
| 时间配对 | `pairing="independent"` 或 `"frameset"` | 单流默认独立取帧。双流默认返回同一 SN、同一连接代次的一次 SDK 完整交付。需要时间容差时传 `max_skew_ms`，以可比较的设备时钟检查绝对差值。|
| 空间对齐 | `DISABLE`、`SW_D2C`、`HW_D2C` | 软件路径在主机用 `AlignFilter` 将深度投影到彩色坐标；硬件路径由设备完成，需按彩色 Profile 查出兼容的深度 Profile。两种对齐都要求开启双流。|

`(device_sn, generation, frameset_id)` 标识当前服务运行期间的一组图。`skew_ms` 和 `clock_domain` 描述可测的时间差；同组本身只证明来自同一次 SDK 交付。`aligned_to="color"` 描述空间坐标。跨设备同时曝光和像素投影精度需要单独的硬件与标定验收。

缺少必须的帧组能力或可比较时钟时返回 `SYNC_UNSUPPORTED`。`latest` 遇到缺帧、过期或时差超限会分别返回 `NO_FRAME`、`FRAME_STALE`、`SKEW_EXCEEDED`。`next` 等不到合格的新数据时返回 `CAPTURE_TIMEOUT`；等待期间连接代次改变时返回 `DEVICE_OFFLINE`。

## 模块职责与数据流

```text
厂商 SDK → CaptureSource → Sample → 每台相机的 CameraSession
                                       ↓
                                  CameraService
                                       ↓
                     CameraTransport / 编解码 → 客户端
```

| 模块 | 职责与边界 |
| --- | --- |
| `camera/models.py`、`camera/drivers.py` | `CameraDriver.discover()` 枚举身份，`open(spec)` 返回采集源。`CaptureSource.run(stop, ready, emit)` 负责启停及交付样本。新增品牌实现同一契约，按需加载 SDK。|
| `camera/orbbec_driver.py`、`camera/orbbec_camera.py` | 按 SN 选择设备和 Profile、配置控制项、转换帧格式。保留原始组成员的帧序号和可用设备时间，软件对齐后仍可追溯组归属。|
| `service/camera_session.py` | 每台相机分别缓存各路最新帧与最近完整组，在同一把锁下更新。部分交付仅更新单流；离线清缓存、唤醒等待者。|
| `service/camera_service.py` | 归一化单机和多机配置，合并发现结果，按 SN 管理采集与重连。单台离线时，其余设备可继续取图。|
| `service/camera_transport.py`、`service/frame_codec.py` | 控制请求经设备服务路由，拍照由有界工作线程处理，视频独立发布。新旧端点复用同一编解码逻辑。|
| `zmq_server.py`、`camera_client.py` | 服务入口装配驱动和传输并负责关停。Python 客户端管理请求、解码和订阅生命周期。|

## 网络兼容

| 默认端口 | 消息契约 |
| --- | --- |
| 5560 · 控制 RPC v1 | 请求含 `rpc_version`、`request_id`、`op`、`params`。响应回显 ID。查询返回 JSON；成功拍照在 JSON 后附图像，顺序与 `result.frames` 一致；错误返回 `error.code` 和 `error.message`。|
| 5558 · 视频 v2 | 每帧三段：UTF-8 SN topic、JSON 元数据、图像。元数据含协议版本、SN、流名、每路帧号、主机 Unix 时间戳（秒）、宽高、通道和编码；深度另含比例。彩色 JPEG，深度无损 PNG16。|
| 5559 · 兼容快照 v1 | 请求含 `protocol_version`、`device_sn`、`stream_types`。服务按路读最新缓存，双流也可独立取样；成功包络的 `frames` 及后续图像按请求顺序返回。|

## 驱动进度与验收

| 驱动 | 当前进度 | 下一步验收 |
| --- | --- | --- |
| Orbbec RGB-D · `orbbec` | 已实现彩色、深度、双流、同组拍照及 D2C 选项。 | 在目标型号和 Profile 上用移动目标检查时差，用深度边缘叠加彩色图检查投影；多机并发时记录帧率、拍照延迟、拔插恢复与其他设备连续性。|
| Hik 2D · `hik2d` | 已预留注册项。 | 接入 MVS，按 SN 打开彩色面阵设备，核对像素格式、颜色与缓冲区生命周期。|
| RealSense RGB-D · `realsense` | 已预留注册项。 | 接入彩色与 Z16，核实帧组、时钟域及对齐能力，把 SDK 深度单位统一换算为毫米/计数。|

现场联调按功能独立进行，先列出设备和状态，再按已启用的流执行单拍、同组拍照或订阅。实际 USB 带宽、设备时间精度、多机长稳与几何精度以现场测量为准。统一几何标定查询和三品牌混合运行属于后续阶段。[逐项测试命令](../README.md#如何逐项测试)
