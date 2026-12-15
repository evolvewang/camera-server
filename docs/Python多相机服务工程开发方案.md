# Python 多相机服务工程开发方案

本版服务面向同一 Windows 会话中的可信进程。算法端按相机物理序列号（SN）取图。厂商 SDK 只在服务端运行。接口和配置说明见 [README](../README.md)，取图时序与性能分析见[相机服务拍照与流式取图技术报告](相机服务拍照与流式取图技术报告.md)。

## 从相机到算法

1. 每台相机按配置持续采集。Orbbec 适配层确认帧组归属，按配置执行 D2C。彩色 MJPG 只解码一次得到 BGR，原生 BGR 直接使用，RGB 或 YUYV 按需转换。深度保留 Y16 计数和毫米比例。
2. 驱动在同步交付期间持有 SDK 缓冲区。会话为所有新成员选出可写槽，将像素各写入共享内存一次，在同一把锁下发布本次更新。会话只保存指向各路最近帧和最近完整帧组的描述信息。
3. 拍照时，服务按 SN、请求模式和对齐要求选帧，为整次请求分配一个读取凭证 `lease_id`。返回映射名、尺寸、帧号和深度比例等元数据。服务不会为每次请求重启采集或重新压缩图像。
4. 客户端按映射名打开共享内存并复用映射。`with camera.acquire() as shot` 提供只读数组视图，退出时释放读取权。`image_arr, depth_arr = camera.capture()` 先各复制一次，释放读取权后返回可写数组。两个数组的格式分别对应 OpenCV 的 `IMREAD_COLOR` 和 16 位单通道深度图的 `IMREAD_UNCHANGED`。
5. 推流时，服务发出新帧通知。客户端被唤醒后按同样流程获取最新符合条件的帧，跳过重复结果。`stream.receive()` 返回独立数组，`with stream.acquire() as shot` 返回只读视图。通知队列有上限，慢客户端允许跳帧。

只读视图及其切片仅在对应的 `with` 内使用。需要跨线程或异步保存图像时，在块内显式复制或直接使用独立数组接口。每个线程使用独立客户端。需要文件时由客户端主动调用 `snapshot_store.save_snapshot()`。

## 如何选帧

| 条件 | 约定 |
| --- | --- |
| 最新缓存 | 默认 `sample="latest"`。立即取未过期的最近完整组，高频重复请求可能命中同一组。帧龄上限由 `zmq.snapshot_max_frame_age_ms` 管理。 |
| 等待新帧 | `sample="next"` 记录服务受理时各路帧号，要求每个所请求成员都推进。采集连续运行，无法据此判断曝光是否开始于请求之后。 |
| 帧组 | 省略 `streams` 或显式请求双流时，Python 客户端只接受同一 SN、同一连接代次、来自一次完整 SDK 交付的图像。部分更新仅用于单路取图。 |
| 空间对齐 | 省略 `streams` 还要求 `aligned_to="color"` 且两路输出网格一致。显式传 `streams=("color", "depth")` 可接收未对齐的同组数据。硬件对齐 `HW_D2C` 需要兼容规格，软件对齐 `SW_D2C` 使用 SDK 的 AlignFilter。 |
| 时间差 | `max_skew_ms` 仅适用于有可比较设备时间戳的双流帧组。返回的 `skew_ms` 和 `clock_domain` 可为空。同组和 D2C 均不能证明同步曝光。 |
| 像素 | 彩色为形状 `(H,W,3)` 的 BGR `uint8`。深度为 `(H,W)` 的 `uint16`，零为无效值。非零计数乘 `depth_scale` 得到毫米。 |

一次服务运行期间用 `(device_sn, generation, frameset_id)` 区分帧组。断线后切换连接代次，清空缓存并唤醒等待者。设备重连不沿用旧映射。单机掉线时其余会话仍可工作。

## 缓冲区与故障处理

- `shared_memory.slots` 默认每台每路 3 个槽，按实际输出尺寸逐步分配。1920×1080 的 BGR 和对齐深度合计每组 10,368,000 字节，三组约 29.7 MiB，不含 SDK 和客户端持有的副本。
- 最新单帧、最近完整组以及客户端仍持有读取权的槽都受保护。任一路找不到可写槽时整次样本丢弃，`dropped_samples` 增加。读者越慢，越应缩短占用时间或改用独立数组。
- 客户端在退出上下文时执行 `release`。未释放的读取权默认 10 秒后过期，原映射退役，再次写入该槽前创建新映射。失联进程仍持有的旧映射由操作系统在最后一个句柄关闭后回收。状态中的 `active_leases` 可用于检查是否有未释放的读取权。
- 取图可能返回 `NO_FRAME`、`FRAME_STALE`、`ALIGNMENT_UNAVAILABLE`、`SYNC_UNSUPPORTED` 或 `SKEW_EXCEEDED`。等待新帧超时返回 `CAPTURE_TIMEOUT`，连接变化返回 `DEVICE_OFFLINE`。客户端映射前读取权已过期时报告 `FRAME_EXPIRED`。

## 本机协议与迁移

服务和客户端需要同步升级。保留原有相机条目，加入 [当前配置](../configs/config.yaml) 中的 `shared_memory` 段和回环端点。删除 `encoding.jpeg_quality`、`zmq.snapshot_endpoint`。旧快照端口 5559 已停用。旧 `get_rgbd_frame()` 调用迁移到 `capture()` 后应按 BGR 解释彩色数组。旧版备份在本地 Git 分支 `codex/backup-before-shm`，提交 `88aba4b`。

相机条目仍兼容平铺的 `width`、`height`、旧版多机流名列表和旧单机 `camera`、`stream` 配置。旧单机配置留空 SN 时需恰好发现一台 Orbbec。迁移到分组格式时，同一路的采集规格与彩色控制需一起迁移。旧彩色 `exposure` 使用 SDK 原始单位，换算为 `exposure.time_us` 时，Gemini 2 保留原值，Gemini 336L 将原值乘以 100。

**控制 RPC v2** 使用 `tcp://127.0.0.1:5560`。REQ 客户端收发单段 JSON。服务端 ROUTER 可并行等待不同客户端的新帧请求。以下请求读取一组对齐图像。

```json
{
  "rpc_version": 2,
  "request_id": "example-1",
  "op": "capture",
  "params": {
    "device_sn": "<SN>",
    "streams": ["color", "depth"],
    "sample": "latest",
    "require_color_alignment": true,
    "timeout_ms": 1000
  }
}
```

响应回显 `rpc_version` 和 `request_id`。成功时 `status` 为 `ok`，数据位于 `result`。错误时 `status` 为 `error`，见 `error.code` 和 `error.message`。

| 操作 | 关键字段 |
| --- | --- |
| `list_devices` | 参数为空对象，返回已配置和已发现设备以及 `driver_errors`。 |
| `get_device_info` | 按 `device_sn` 查询。区分硬件能力、配置启用流、实际打开的 `active_profiles`，并返回 `video_port` 和 `video_protocol_version`。 |
| `get_status` | 按 `device_sn` 查询状态、连接代次、最近错误、帧龄、丢弃样本和读取权计数。 |
| `capture` | 结果包含 `device_sn`、`generation`、`pairing`、`frameset_id`、`aligned_to`、`skew_ms`、`clock_domain`、`lease_id`、`expires` 和按请求顺序排列的 `frames`。双流默认 `frameset`，单流默认 `independent`。 |
| `release` | 参数为 `device_sn`、`lease_id`。同一凭证重复释放无副作用。 |

每个帧描述含 `protocol_version`、`device_sn`、`stream_type`、`frame_id`、`timestamp`、`received_perf_s`、`width`、`height`、`format`、`depth_scale` 和映射名 `shm`。格式为 `BGR8` 或 `Y16`，从偏移 0 按 C 顺序紧密排列。主机接收时刻 `timestamp` 使用 Unix 秒，`received_perf_s` 和读取截止时间 `expires` 使用同机 `time.perf_counter()` 秒。

**通知 v3** 使用 `tcp://127.0.0.1:5558`。PUB 的第一段为 UTF-8 SN，第二段为含 `protocol_version`、`generation`、`frameset_id` 和各路最新帧号映射 `frames` 的 JSON。订阅者精确匹配 SN，随后请求读取权。两个端口均不传图像字节。

## 2026-12-14 真机性能对比

测试使用同一台 Orbbec Gemini 2，固件 1.4.92，USB 3.0，Python 3.10.22。彩色为 1920×1080 MJPG，深度为 1280×800 Y16，均为 30 FPS。SW_D2C 输出 1920×1080，深度比例为 1.0 mm/计数。基线为重连后原先在运行的 v1 服务，客户端从备份提交载入。随后在同一主机运行新版服务和客户端。基线没有从备份重新启动服务进程。

### 拍照

每种模式预热 5 次，连续计时 80 次。按客户端调用开始到返回可直接使用的两路独立数组计时，含新版复制与释放，不含打开相机、预览、算法或写盘。下表单位为 ms。

| 模式 | 旧 P50 | 新 P50 | 旧 P95 | 新 P95 | P50 降幅 | 不同帧组数（旧 → 新） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 最近缓存 | 66.297 | 4.048 | 82.667 | 15.535 | 93.9% | 80 → 16 |
| 等两路新帧 | 68.481 | 32.684 | 99.147 | 36.721 | 52.3% | 80 → 80 |

新版另测只读 `camera.acquire()`，读取最新缓存并退出上下文释放，P50 为 1.012 ms，P95 为 13.710 ms。快速读取缓存可能反复得到同一组。需要每次都有新图时，以第二行结果为准。

### 实时流

预热 10 次接收后各测约 12 秒。旧版分路接收，无法从两个计数推断完整帧组数。新版 `receive()` 每次返回一组独立数组。帧龄从服务会话收到 SDK 处理后的图像算到客户端取得数组，前后均按主机 Unix 时间戳计算。该指标不包含此前的曝光、USB 传输、SDK 对齐或 MJPG 解码时间。

| 模式 | 收到数量 | 每秒帧或组 | 帧龄 P50 / P95（ms） | 服务帧号跳跃 |
| --- | ---: | ---: | ---: | ---: |
| 旧版彩色 | 359 帧 | 29.89 | 24.508 / 34.562 | 0 |
| 旧版深度 | 360 帧 | 29.97 | 50.335 / 59.715 | 0 |
| 新版对齐双流 | 359 组 | 29.91 | 9.444 / 12.202 | 两路均为 0 |

客户端进程 CPU 时间从 12.012 秒内的 7.859 秒降到 12.003 秒内的 2.422 秒，约减少 69%。新版测试结束时未释放的读取权和缓冲区丢弃数均为 0。帧号连续只能说明服务发布到接收之间未发现跳号。

另用 [性能脚本](../tests/check_performance.py) 复测新版，按高精度单调时钟计帧龄。复制方式收到 359 组，29.86 组/秒，帧龄 P50 / P95 为 9.530 / 12.122 ms。只读 `stream.acquire()` 收到 360 组，29.93 组/秒，到取得视图的帧龄为 3.297 / 4.159 ms，12.026 秒内客户端 CPU 时间 0.359 秒。两种方式都未观察到帧号跳跃。

### 验证范围

本次只连接一台 Gemini 2。两个客户端并发读取时各收到 340 个连续帧组，第三个客户端长时间持有的映射内容保持不变。该设备本次没有可比较的两路设备时间戳，无法确认同步曝光精度。Gemini 336L 和第二台 Gemini 2 离线，未验证其实际吞吐、多机并发、物理拔插恢复、硬件 D2C 或投影标定精度。

新版的采样条件、计时口径和验证边界见[技术报告第 6 节](相机服务拍照与流式取图技术报告.md#6-真机测试与指标解读)。
