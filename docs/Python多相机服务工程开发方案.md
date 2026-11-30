# Python 多相机服务工程开发方案

**设计目标**是让算法和业务程序只凭相机主机地址，就能查到设备号、了解设备能力、拍一张图或接入实时流。目标设备包括 Hik 2D 彩色面阵相机、Orbbec RGB-D 和 RealSense RGB-D，支持同品牌多台及三品牌混合部署。设备的物理序列号 `device_sn`（下文简称 SN）贯穿全部接口。

**当前基线**是单 Orbbec 服务，已提供视频订阅和缓存快照。本方案定义后续 Python 工程的用户接口与实现边界。旧 `vision-svr` 仅作为多品牌接入与故障恢复的经验参考。下文的 `CameraClient`、远程设备查询及同组拍照均为拟开发能力。

## 1. 调用方能做什么

建议提供一个可复用的 Python 客户端 `CameraClient`。连接的是相机主机，调用时再选设备。查询、拍照、订阅均使用相同的 SN 和流名：`color`、`depth`。

| 用户需要 | Python 接口（拟定） | 返回值及关键行为 |
| --- | --- | --- |
| 找到设备号 | `list_devices()` | 返回设备摘要列表，含 SN、品牌、型号、是否配置及状态。覆盖已配置设备和已启用驱动最近发现的本机设备。无设备时返回空列表。 |
| 查基础信息和能力 | `get_device_info(sn)` | 返回设备身份、连接方式、硬件支持的流、配置启用的流、实际生效的分辨率/格式/帧率，以及当前配置能否提供 RGB-D 帧组、能否校验采集时差。 |
| 判断设备能否取图 | `get_status(sn)` | 返回连接状态、每路最近帧号与帧龄、最近错误、当前连接代次。可区分“已发现但未配置”“已配置但离线”“正在等待首帧”。 |
| 拍一张或一组图 | `capture(sn, streams, *, sample="latest", pairing=None, max_skew_ms=None, timeout_ms=1000)` | 返回一个 `CaptureResult`，按流名取图。支持纯彩色、纯深度和双流；双流默认要求同设备的完整帧组。 |
| 持续接收图像 | `subscribe(sn, streams)` | 返回可关闭的 `Subscription`。调用 `receive(timeout_ms)` 每次得到一张带 SN 和流名的帧。可给不同相机分别建立订阅。 |
| 获取几何标定（扩展） | `get_calibration(sn)` | 返回与实际输出 Profile 对应的内参、畸变模型，以及设备提供的深度到彩色外参、单位和坐标系。仅在能力查询明确支持时开放。 |

### 一次典型调用

下面是目标 SDK 的使用示例。调用方发现设备后，可按业务工位保存选择的 SN。示例选取第一台就绪且能提供 RGB-D 帧组的设备。

```python
from camera_client import CameraClient

with CameraClient("127.0.0.1") as client:
    for device in client.list_devices():
        if device.state != "ready":
            continue
        info = client.get_device_info(device.device_sn)
        if not info.supports_frameset:
            continue

        sn = device.device_sn
        shot = client.capture(sn, ("color", "depth"), sample="next",
                              pairing="frameset", timeout_ms=1200)
        color_bgr = shot.frames["color"].image
        depth = shot.frames["depth"]
        depth_mm = depth.image.astype("float32") * depth.depth_scale

        with client.subscribe(sn, ("color",)) as preview:
            frame = preview.receive(timeout_ms=1000)
        break
```

Hik 彩色单拍只需 `client.capture(sn, ("color",))`。调用方可以一边订阅 Hik，一边请求另一台 RealSense 的深度图；关闭预览只释放此订阅，设备采集由服务端管理。

### 查询结果的边界

- **身份与发现。** 设备清单按 SN 排序。已拔出的已配置设备保留条目并标记离线；仅发现、未配置的设备可查基本信息，申请图像时返回 `NOT_CONFIGURED`。驱动在后台定期枚举，清单带最近发现时间。枚举错误记录在驱动诊断中，不能把一次扫描失败解释为全部设备都已拔出。
- **支持、启用、可用。** `supported_streams` 表示硬件确认支持的流，`enabled_streams` 表示选中的配置，`active_profiles` 表示实际已打开的流。离线时可返回最近确认的信息并注明时间；从未探测到的型号、固件、能力均返回未知。不能根据配置推定硬件在线。
- **稳定寻址。** 网口 IP、USB 枚举下标和列表中的位置均可变化。多机配置要求物理 SN 全局唯一。发现两个驱动报告相同 SN 时返回身份冲突，保留诊断并停止对该 SN 路由，避免取错相机。

例如，一台具备深度能力但当前只开启彩色的 RealSense，其 `get_device_info` 结果可以如下。算法看到 `enabled_streams` 就能决定是否显示深度拍照选项，无需通过一次失败的拍照来探测能力。

```json
{
  "device_sn": "RS-DEMO-01",
  "vendor": "RealSense",
  "model": "示例 RGB-D 型号",
  "transport": "USB",
  "supported_streams": ["color", "depth"],
  "enabled_streams": ["color"],
  "active_profiles": {"color": {"width": 640, "height": 480, "fps": 30, "format": "BGR8"}},
  "supports_frameset": false,
  "supports_skew_check": false
}
```

运行状态单独查询。建议状态值为 `discovered`（仅发现）、`connecting`、`warming_up`（等待首帧）、`ready`、`offline` 和 `error`。短暂无新帧时仍可通过各路 `last_frame_age_ms` 判断新鲜度。设备刚重连时，该值在收到首帧之前为 `null`。

## 2. 拍照时 RGB 与深度怎样对应

一个拍照请求只针对一台设备。用两个参数分别回答“要哪一时刻的数据”和“两路之间有什么关系”。

| 参数 | 取值 | 服务端承诺 |
| --- | --- | --- |
| `sample` | `latest`（默认） | 立即取最近符合条件且未过期的帧或帧组。缺帧、过期或无法满足时差时立即返回原因。 |
| `sample` | `next` | 以服务端受理时已见到的每路序号为界，等待所请求各路均有新样本。完整组若复用了受理前已见过的成员，继续等待。此模式接收连续采集的新数据，不触发硬件曝光。 |
| `pairing` | `independent` | 各路在同一次读取中取得，分别保留时间和帧号。适用于预览或只关心各路最新值的调用。单流默认此模式。 |
| `pairing` | `frameset` | 恰好请求 `color` 和 `depth` 时可用。两帧必须来自同一 SN、同一连接代次和驱动确认的同一个 SDK 帧组。新客户端双流默认此模式。 |
| `max_skew_ms` | 非负数，可省略 | 只用于 `frameset`。两路必须具备同一时钟域、含义可比的设备采集时间，且绝对差值在阈值内。缺少比较依据时返回 `SYNC_UNSUPPORTED`。 |

**同一帧组、采集时差和空间对齐各有自己的证据。** SDK 可能按自身策略组合不同采集时刻的帧。普通 `frameset` 成功只承诺组归属。若算法允许至多 5 ms 的时间差，显式传 `max_skew_ms=5`；服务端返回实际差值及其时钟域。若算法要将深度像素直接索引到彩色图，还应检查返回的 `aligned_to` 和实际图像尺寸。多机请求分别完成，跨相机同时曝光需要另外的硬件触发和时钟验证。

**组的建立发生在采集处。** 驱动在同一次 SDK 交付中取得成员和组归属，保留可用的设备帧号、采集时间及其时钟域。会话原子地提交完整帧组，同时更新各路最新帧。缺一路的交付只更新对应单流缓存；由线程先后读出的两张图不能补成一个完整组。当前 Orbbec 代码逐路写缓存，本项是支持同组拍照所需的实质改动。[当前采集循环](../camera/orbbec_camera.py)

**结果与失败。** `CaptureResult` 含 SN、连接代次 `generation`、实际 `pairing`、可选 `frameset_id`、可测时差及 `frames`。单帧包含流名、帧号、主机 Unix 时间、图像和实际尺寸；深度帧另含正的有限 `depth_scale`，原始值乘它得到毫米。帧组标识只在同设备同代次内比较，每次重新连接都换代次。服务端按单调时钟检查每个成员的帧龄；请求多路时，要么返回全部结果，要么返回一个错误。严格配对失败时不降级。

| 典型情况 | 新客户端可观察结果 |
| --- | --- |
| 查询不存在的 SN；已发现但未配置；已配置但掉线 | 分别返回 `DEVICE_NOT_FOUND`、`NOT_CONFIGURED`、`DEVICE_OFFLINE`。 |
| 向 Hik 请求深度；Orbbec 支持深度但当前只开了彩色 | 分别返回 `STREAM_UNSUPPORTED`、`STREAM_DISABLED`。无效流名、重复流、单流要求配对返回 `INVALID_REQUEST`。 |
| 无可信帧组或无法比较设备采集时钟 | `SYNC_UNSUPPORTED`。调用方可以显式改为独立取帧，或取消时差要求。 |
| `latest` 时没有完整组、组已过期、最近组超出时差 | 分别返回 `NO_FRAME`、`FRAME_STALE`、`SKEW_EXCEEDED`。`latest` 检查最近完整组。 |
| `next` 一直等不到合格样本；等待中设备断开 | 到期返回 `CAPTURE_TIMEOUT`；断开时立即返回 `DEVICE_OFFLINE`。重新连接不能代替原请求完成。 |
| 客户端未在网络期限内收到响应 | 客户端抛出 `TimeoutError`，与服务端已答复的业务错误区分。 |

## 3. 实时流和网络接口

**客户端只需知道主机地址。** 建议新增一个可配置的控制端点，示例端口为 5560。所有新查询与拍照共用此端点；视频与旧拍照分别保留现有地址。实际部署开放哪些端口，由启用的接口决定。

| 端点 | 用途与消息 |
| --- | --- |
| `5558` · 现有视频 v2 | PUB/SUB，每帧三段：SN topic、JSON 元数据、图像。彩色用 JPEG 解码为三通道 BGR `uint8`，深度用无损 PNG16 解码为单通道 `uint16`。 |
| `5559` · 现有拍照 v1 | 兼容现有 REQ 客户端。把请求转换为 `sample=latest, pairing=independent`。保留旧版请求顺序、响应包络和错误码。 |
| `5560` · 拟新增控制 RPC v1 | 客户端 REQ、服务端 ROUTER。请求一段 JSON，包含 `rpc_version`、`request_id`、`op`、`params`。查询成功返回一段 JSON；拍照成功返回 JSON 和按请求流顺序排列的图像分段；错误只返回 JSON。 |

例如，其他语言的客户端可以直接发送以下请求；此处的 SN 为虚构值。

```json
{"rpc_version":1,"request_id":"r17","op":"capture","params":{"device_sn":"RS-DEMO-01","streams":["color","depth"],"sample":"next","pairing":"frameset","max_skew_ms":5,"timeout_ms":1200}}
```

请求的 `op` 与第 1 节同名，`subscribe` 是例外：新版客户端先查询设备能力和启用流，再创建 SUB。清单或设备信息应同时告知客户端视频端口和协议版本；发布器的绑定地址 `0.0.0.0` 不可用作远程连接地址，默认使用调用方连接的相机主机。RPC 响应回显版本和请求 ID，成功带 `status="ok"`、`result`，失败带 `status="error"`、`error.code`、`error.message`。拍照的 `result.frames` 是有序描述符列表，每项带 v2 所需帧元数据；SDK 据此解码对应分段，构建按流名索引的结果。

订阅建立后接收后续数据，每次 `receive` 返回一帧。订阅两路时，两类消息交错到达；需要成组图像的算法调用 `capture`。视频优先低延迟，慢订阅者允许丢帧。v2 共享 SN topic，客户端按元数据筛选流名，并在解码前精确匹配完整 SN；忽略前缀匹配误收的消息时，沿用本次接收的剩余超时。旧客户端会对前缀碰撞报错，因此部署旧客户端时应检查诸如 `A` 与 `A1` 的 SN 组合。[视频客户端](../zmq_client.py) · [旧拍照客户端](../zmq_snapshot_client.py) · [编解码契约](../service/frame_codec.py)

## 4. 从接口反推 Python 结构

工程只对两种真正会变化的边界引入接口：**如何从厂商设备获得样本**，以及**如何把应用结果送到客户端**。查信息、按 SN 取帧、配对和判定超时各写一次，三种驱动与两代客户端共用。帧、帧组、设备信息和错误是普通数据类型，可直接用模拟数据测试。

| 边界及建议位置 | 负责什么 | 依赖约束 |
| --- | --- | --- |
| 数据模型 · `camera/models.py` | 定义 `DeviceInfo`、`Frame`、`FrameSet` 与采集元数据。区分设备采集时刻、主机收到时刻和单调计时。 | 使用 dataclass、枚举和 NumPy。数据中不存 SDK 句柄或 ZMQ socket。 |
| 驱动 · `camera/drivers/` | `CameraDriver` 用于枚举及按 SN 打开；打开后返回 `CaptureSource`，只负责启停、交付样本和报告错误。每个厂商一份实现。 | 用 Python `Protocol` 表达这两个契约。由入口按配置构造驱动映射；按需导入 SDK。 |
| 单设备会话 · `service/camera_session.py` | 持有一个源、状态和连接代次；保存最新单帧与完整组；实现原子读取、等待条件及掉线时唤醒。 | 只消费公共模型；用同一套规则处理三个品牌。 |
| 设备服务 · `service/camera_service.py` | 合并枚举与配置，按 SN 管理会话，实现列举、查询、拍照及可发布帧读取。启动和重连策略集中在此。 | 只依赖驱动契约与会话，可在没有 SDK、网络或真机时验证。 |
| 传输与客户端 · `service/zmq_*.py`、`camera_client.py` | 网络层校验包络、调用设备服务、编码和回复。客户端封装请求、图像解码、订阅关闭与异常映射。 | 旧协议翻译集中在旧入口。公共编解码复用 `service/frame_codec.py`。 |
| 装配 · `zmq_server.py` | 解析业务配置，选择驱动，串起服务、端点和关停流程。 | 继续使用现有 `core/config.py` 与 `core/logger.py`。 |

**驱动交付的是一次采集结果。** `driver.discover()` 提供身份摘要，`driver.open(spec)` 得到指定 SN 的采集源。源的最小行为是 `start(on_sample, on_error)` 和幂等的 `stop()`。一次交付可以是一张独立帧或一个有组归属的帧集。轮询型 SDK 在适配器内运行采集循环；回调型 SDK 在回调有效期内复制或持有缓冲区。业务层拿到的数组只读。单帧和帧组缓存可共享同一数组，编码和网络发送在采集线程外完成。

**跨设备并发只在必要处串行。** 同一会话用锁和条件变量维护样本与代次；检查 `next` 的序号边界和登记等待在同一临界区完成。等待释放锁，且不占用其他会话。控制端点由一个 I/O 线程持有 ROUTER，阻塞拍照交给有界执行队列，每个 SN 限制在途等待数，满时返回 `BUSY`。查询由 I/O 线程读取状态快照，快照等待不应挡住查询。待处理时间计入服务端超时预算，响应依请求标识和原路由回送。PUB 使用独立发送线程，轮流发送各 SN 已就绪的最新结果。

**资源生命周期按设备管理。** 离线时清缓存、取消该代次请求和待发编码结果，再按原 SN 限频重试。新代次收到各路首帧后标记就绪。停止服务先停止接单和重连，再唤醒等待者、停采集、回收执行任务，最后关闭各线程持有的 socket。部分设备启动失败时须能查到原因，其余设备继续提供服务。

## 5. 三种驱动与配置迁移

| 目标驱动 | 首期实现与验收要点 |
| --- | --- |
| Hik 2D · `hik2d` | 通过 MVS 绑定枚举 USB/GigE 设备并按 SN 打开。首期以彩色面阵、连续采集验收；按设备实际 Bayer 排列、RGB/BGR 格式和行跨度转换，以色卡检查。只提供 `color`，无 RGB-D 帧组。仅有 Mono8 的型号报告格式与能力，灰度输出契约另定。 |
| Orbbec · `orbbec` | 从现有适配器迁移，保留单彩色、单深度、双流与现有 D2C 设置。把 SDK 原始组归属带到输出，分别验证完整组、部分帧组与软件对齐后的成员身份。深度保留 Y16 原始值和 SDK 毫米比例。 |
| RealSense · `realsense` | 按 SN 绑定 pipeline，按实际支持的组合启用彩色和 Z16 深度。在 SDK 帧组交付处保留组及成员来源；根据具体 Profile 核实组语义和时间戳域后再报告配对能力。深度比例从米/计数乘 1000 转为毫米/计数，原始数组保持 `uint16`。 |

多机配置按设备列条目，服务级网络和编码参数共享。下列片段演示拟议字段，分辨率、帧率、像素格式、曝光和对齐参数另按每台设备的 Profile 配置。

```yaml
cameras:
  - {driver: hik2d, device_sn: HIK-DEMO-01, streams: [color]}
  - {driver: orbbec, device_sn: OB-DEMO-01, streams: [color, depth]}
  - {driver: realsense, device_sn: RS-DEMO-01, streams: [color, depth]}
zmq:
  publisher_endpoint: "tcp://0.0.0.0:5558"
  snapshot_endpoint: "tcp://0.0.0.0:5559"
  control_endpoint: "tcp://0.0.0.0:5560"
```

原单机 `camera` 与 `stream` 配置可归一化为一个 Orbbec 会话，保留原设备选择与参数。若新旧两种配置同时存在，给出配置冲突。旧快照入口继续把未知 SN 映射为 `DEVICE_MISMATCH`、不可用流映射为 `STREAM_UNAVAILABLE`、缺帧或过期映射为 `NO_FRAME`。旧客户端不需要传入同步参数。项目继续使用指定的 Windows / Python 3.10 环境；新增绑定以目标设备上实际验证的版本为准。[服务端配置](../configs/config.yaml) · [旧快照服务](../service/zmq_snapshot.py)

## 6. 开发顺序与验收

| 阶段 | 可验收的交付 |
| --- | --- |
| 1 · 模型与用户接口 | 用模拟设备通过 `CameraClient` 完成“列设备 → 查能力 → 单拍 → 订阅 → 关闭”。覆盖未知 SN、已发现未配置、已配置离线、同品牌双设备，以及列表为空。 |
| 2 · 单机兼容与同组拍照 | 原 Orbbec 客户端和旧 YAML 正常使用。向模拟源依次投入组 A 的彩色、组 B 的深度，严格拍照必须失败；投入完整组 C 后仅返回 C。覆盖时差阈值边界、时钟不可比、成员重复、帧过期、等待超时和等待中重连。 |
| 3 · 驱动逐台验证 | Hik 核色与缓冲区所有权；两种 RGB-D 各测单彩色、单深度、双流。使用非 1 深度比例的样本验证毫米换算与 PNG16 逐值往返；用移动目标与设备时间戳检查同组图的实际偏差。按型号和 Profile 记录可声明的同步能力。 |
| 4 · 三品牌混合运行 | 一台 Hik 持续订阅，同时请求两台 RGB-D 同组快照。拔掉其中一台时，其余订阅、照片与状态查询继续完成；重连后首张照片来自新代次。记录实际帧率、快照延迟、帧龄、内存、恢复时间及停服后端口和设备可再次打开的结果。 |

建议首先确认现场的两项输入：Hik 的具体型号与像素格式，以及算法对 RGB-D 的要求是“同一 SDK 帧组”还是“同时还要测得时差小于指定毫秒数”。它们分别决定首台 2D 驱动的转换路径和两种深度相机的真机验收条件。
