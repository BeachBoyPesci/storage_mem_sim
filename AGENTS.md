# MemEngine 项目指南

本文件是本仓库面向 AI 编程代理和开发者的项目级知识入口。开始工作前先读本文件；涉及具体后端时，再读“相关文档”中对应的专题文档。代码与测试是最终事实来源，文档和实现冲突时以当前实现为准，并在同一变更中修正文档。

## 项目目标与设计哲学

MemEngine 是面向 LLM 推理服务的内存/存储介质仿真框架。它把 tensor、权重和 KV cache 等高层访问抽象成统一请求，再交给不同精度和成本的介质后端执行，输出可比较的时间、周期、带宽和 IOPS 指标。

核心设计原则：

1. **上层语义与后端细节解耦**：调用者只使用 `MemoryEngine`、字节地址、字节大小和读写类型；DRAM transaction、SSD trace、XML/YAML 等细节留在 `media/`。
2. **一套请求模型，多种精度**：优先用 Analytic 建立 roofline/数量级基线，再用 Ramulator2 或 MQSim 解释微架构效应。不同后端回答的问题不同，不能把低精度结果解释成周期级结论。
3. **配置驱动而非硬编码**：容量、带宽、实例数和器件组织来自配置。Ramulator transaction 大小和时钟由 DRAM spec 推导；MQSim NAND 几何从 SSD XML 加载。
4. **单位必须显式**：公共地址和大小为 byte，容量配置为 GiB（实现使用 `1024**3`），Analytic 带宽配置为 GiB/s，内部带宽指标为 B/s，时间为 s，Ramulator 频率为 MHz，MQSim 延迟通常为 ns。
5. **仿真假设必须可追溯**：性能结论必须同时记录 workload、后端、硬件配置、请求变换、合并/切片策略和指标口径，不能只报告一个最终数字。
6. **后端适配层保持薄而可测**：公共生命周期在 engine；格式转换、运行和输出解析在后端 wrapper。扩展新后端时实现接口并注册工厂，不把后端分支散落进 engine。

## 仓库边界

项目自研代码主要是：

- 根目录 Python 文件：engine、请求、配置、指标和 CLI。
- `workload/`：位于 engine 之上的高层负载生成器；当前包含 KV cache load。
- `media/*.py`：公共介质层与三个后端适配器。
- `media/mqsim_wrapper/pymqsim/`、`mqsim_pybind.cpp` 和相关 CMake/setup：MQSim 自研桥接层。
- `configs/`、`docs/`、`tests/`。

以下目录是外部代码或生成物，除非任务明确要求，不要修改，也不要把它们当成本项目编码风格样例：

- `media/ramulator_wrapper/ramulator2/`：Git submodule，Ramulator2 上游/定制仓库。
- `media/mqsim_wrapper/MQSim/`：Git submodule，MQSim 上游/定制仓库。
- `media/mqsim_wrapper/ext/pybind11/`：第三方依赖。
- `build/`、`*.egg-info/`、`.pytest_cache/`、`.cache/`、动态库和运行生成的 trace/XML：构建或运行产物。

工作区可能已有用户未提交变更。修改前运行 `git status --short`，不要覆盖、清理或顺手格式化无关文件；尤其不要重置 submodule 状态。

## 架构与数据流

```text
service/model
        |
        v
KV-cache workload (optional)
  token selector -> page layout -> request generator
        |
        | get_tensor_addr / issue_request（同步）
        | submit / finish / progress（事件，仅 Analytic）
        v
MemoryPool (global address space, routing, placement)
        |
        v
MemoryEngine (single physical media instance)
  local address allocation -> backend call
        |
        v
MemoryRequest
        |
        v
MediaSystemFactory -> BaseMediaSystem
        |                 |                 |
     Analytic         Ramulator2          MQSim
  batch: bytes/bw   tx decomposition   merge/slice -> trace
                    -> DRAM cycles     -> workload XML -> SSD sim
        |                 |                 |
        +---------- MediaMetrics -----------+
                          |
                          v
             MemoryMetrics / cumulative metrics
                          |
                          v
        pool-level aggregation (time = max, bandwidth = Σbytes/max_time)
```

一次 `issue_request(addr, size, req_type)` 的准确流程：

1. 校验三个列表等长、地址非负、大小严格大于 0。
2. 逐个构造 `MemoryRequest`，统一交给 backend（多实例分发由 `MemoryPool` 负责）。
3. 后端返回 `MediaMetrics`，engine 映射为单次 `MemoryMetrics` 并累积到 `MemoryEngineMetrics`。
4. 多实例场景由 `MemoryPool` 管理：逐请求按窗口边界切分后路由到对应 instance，各 instance 并行执行，池级 `time = max`，`bandwidth = Σbytes / max_time`。

地址分配也是模型状态：`get_tensor_addr()` 按 backend granularity 向上对齐，单调推进 `global_addr`，并以 `capacity_bytes` 检查溢出；只有显式调用 `reset_addr()` 才归零。Engine 初始化后 granularity 对 Analytic/MQSim 通常为 64 B，对 Ramulator 为器件推导出的 `_tx_bytes`。

一次事件路径调用 `MemoryPool.submit(addr, size, req_type, *, now, transfer_id)` 的准确流程（只有 Analytic 后端提供）：

1. 校验与 `issue_request` 相同；`transfer_id` 已登记、或 `now` 早于池最近一次事件调用时抛 `ValueError`。全部校验通过后才改变状态，被拒绝的提交不登记传输，也不推进时钟。
2. 把全部实例的时钟推进到 `now`（秒）。推进时在每个转折点停下：同一实例上剩余字节最少的在途传输交付完，它的份额立即释放，其余传输重新均分。转折点不晚于 `now` 的传输才交付完，所以同一时刻陆续提交的传输全部登记之后才开始交付。各实例的时钟取最大值后同步，池的时钟只增不减。
3. 按地址窗口把字节分给各实例，在每个实例的 `EqualShareBandwidth` 上登记这条传输，到达时刻取推进后的池时钟，全部在途传输重新均分该实例的带宽。
4. 返回池上全部在途传输的 `TransferPrediction`，按到达顺序排列。预测完成时刻按“这些传输完成之前没有新提交”计算，包含同一实例上其他在途传输的完成顺序；一条传输在各实例上的部分按实例序号排列，与请求在列表里的先后无关，每个部分带有预测完成时刻。
5. 调用方按预测完成时刻安排事件，在事件时刻调用 `finish(transfer_id, now=...)`：把时钟推进到 `now`，取走 `TransferResult` 并删除记录。还有字节没有交付时抛 `ValueError`；`now` 晚于介质完成时刻是正常的调用，比它早、相差不超过 `now` 的 1e-12 时按浮点舍入处理，时钟推进到完成时刻。`progress(transfer_id)` 在传输在途或已交付完尚未取走时返回各实例部分的进度表：已经过去的分段取实际记录，之后的分段预测到完成。

`issue_request` 和 `submit` 的三个参数可以是列表，也可以是同一个请求列的三个列视图（`RequestColumns` 或 `MergedRequestColumns` 的 `addr`、`size`、`req_type`）。请求列只经 `summarize` 按窗口汇总字节和请求数，引擎不展开逐个请求。池只有一个实例、用地址列表提交且全部请求合法时，`MemoryPool._transfer_parts` 直接由聚合值（非空、最小地址、最小大小、最大结束地址）给出唯一的一个部分；空列表和没有通过校验的输入仍逐个请求拆分，由它报错。

## 模块职责

| 模块 | 责任与关键约束 |
| --- | --- |
| `memory_engine.py` | `MemoryEngineConfig`（容量派生：单实例口径，`capacity` 单位为字节，`media_config` 应在构造时提供）与 `MemoryEngine`（单一物理介质实例：local 地址分配、参数校验、backend 调用、同步累计指标）。不要在此解析 YAML/XML 或实现多实例路由。事件路径按落在本实例上的字节数工作，委托给 backend 提供的带宽资源；backend 没有提供时报 `RuntimeError`。 |
| `transfer_metrics.py` | 事件路径的数据类：`TransferPrediction`、`TransferPartPrediction`、`ProgressSegment`、`TransferPart`、`TransferResult`，在 `memory_pool/__init__.py` 导出。文件放在仓库根目录：`media/bandwidth.py` 和 `memory_engine.py` 都要构造这些类，而它们位于 `memory_pool` 的导入链上。 |
| `memory_type.py` | `MemoryType` 和 `MemoryRequestType`；介质读写编码固定为 read=0、write=1。注意 MQSim trace 自身使用 read=1、write=0，由 trace 层转换。 |
| `request_columns.py` | 紧凑请求列，只保存区间元数据、不持有数据：`RequestRun` 描述一组等步长请求及交错组件；`RequestColumns` 是一次搬运独占的只读请求区间，三个列视图沿用 `issue_request` 的参数，`shifted(offset)` 生成平移后的视图，`summarize(windows, capacity, offset=...)` 按窗口汇总 (bytes, reads, writes, requests)，`offset` 是在本请求列偏移之上再平移的地址；`MergedRequestColumns(segments)` 把多条请求列各带一个偏移首尾相接，`summarize` 取各段汇总之和，列视图按请求顺序展开各段并给地址加上偏移。合并请求列不保存列视图：视图在访问时创建、只引用合并请求列，两者没有互相的强引用，由引用计数回收。合并请求列的 `offset` 固定为 0，`runs` 在访问时按请求顺序给出平移后的区间（`bases` 加上所在请求列的 `offset` 和这一段的偏移，其余字段不变），供单个 `MemoryEngine` 的 Analytic 同步分支计算地址上界。`compact_columns` 识别属于同一搬运的三个列视图。 |
| `memory_request.py` | 一个逻辑访问的轻量容器：记录 addr/size/type，并按 engine granularity 估算 `media_req_num`（实际介质请求数以 backend 返回值为准）；可保存拆分后的 `MediaRequest`。 |
| `memory_metrics.py` | Engine 单次/累计指标。同步累计带宽为”模拟实例传输字节数 / 累计时间”；IOPS 只透传并按时间聚合 MQSim 的端到端 device IOPS。 |
| `memory_pool/` | 多实例管理系统：`MemoryPoolConfig` 为统一配置入口（instance_count、memory_type；media_config 的 capacity 按总容量由 pool 整 GiB 整除、余数归最后实例，bandwidth 按总量在初始化时均分），pool 内部派生各 engine 配置；global 地址窗口、顺序全局打包分配（allocation 可跨界延伸）、global↔local 地址转换、池级同步 `issue_request`（跨界请求按窗口边界切分后路由，各实例并行取 max 时间，`bandwidth = Σbytes / max_time` 精确重算）；事件路径 `submit`、`finish`、`progress`（按窗口把一条传输分给各实例并保存归属，完成时刻取各实例部分的较大者）。 |
| `media/base_media.py` | 后端抽象接口 `handler_mem_request(List[MemoryRequest]) -> MediaMetrics` 与后端累计指标；`create_bandwidth_resource()` 默认返回 `None`，表示该后端不支持事件路径。 |
| `media/media_config.py` | 公共及 backend-specific 配置。保持公共字段的单位兼容性。 |
| `media/media_system_factory.py` | 后端注册和惰性创建。新增后端应扩展 enum、实现类、注册逻辑和测试。 |
| `media/analytic_media_system.py` | `sum(bytes) / bandwidth`（bandwidth 配置按 GiB/s 转 B/s）；`create_bandwidth_resource()` 返回以该带宽构造的 `EqualShareBandwidth`。 |
| `media/bandwidth.py` | `EqualShareBandwidth`：单个 Analytic 介质实例上的均分状态。在途传输立即开始并平分该实例的带宽，一条传输交付完就释放份额，与调用方何时结清无关；时钟只由 `submit`、`finish` 和 `advance` 推进，只增不减。均分状态只保存在这里，engine 和 pool 通过 `create_bandwidth_resource()` 取得它，不判断后端类型。 |
| `media/ramulator_media_system.py` | 读取 Ramulator YAML，推导 transaction bytes/频率，按覆盖的 transaction 边界拆请求，生成临时 LD/ST trace，组装并运行 Ramulator2。多 controller 周期取最大值。 |
| `media/mqsim_media_system.py` | 协调 SSD XML 几何加载、trace 生成、workload XML 生成、native MQSim 执行与结果映射。 |
| `media/mqsim_wrapper/pymqsim/trace.py` | byte address 到 LBA、相邻同类型请求合并、request-size 切片、CWDP 地址布局及理论上界公式。几何函数调用前必须加载 SSD XML。 |
| `media/mqsim_wrapper/pymqsim/workload.py` | 用模板生成 workload XML，只负责替换 trace 路径。 |
| `media/mqsim_wrapper/pymqsim/simulator.py` / `output.py` | native binding 调用、输出文件定位与指标解析。 |
| `run.py` | JSON 驱动的示例/CLI；`instances>1` 时创建 MemoryPool（capacity 按总容量解释，pool 按整 GiB 整除、余数归最后实例）；`--workload/-w` 加载 KV workload JSON。相对配置路径按当前工作目录解析。 |

## KV cache load workload

`workload/kv_cache_load/` 是当前唯一的正式高层 workload。它位于
`MemoryEngine` 之上，只生成 byte address、byte size 和
`MemoryRequestType`，不能直接调用 Ramulator/MQSim wrapper，也不能为了
workload 修改 `media/` 默认行为。

### 数据和 page 语义

- 一个 token 是不可拆分的逻辑对象；`token_size_bytes` 是当前仿真对象范围内
  一个完整 token 的字节数，常见示例为 576 B 或 640 B。当前不建模 token
  内部 component。
- `page_size_tokens` 是一个软件 KV page（例如 vLLM block/SGLang page）中的
  token 数，不是 OS page、DRAM row 或 NAND page。
- 单个完整软件 page 的有效数据量为
  `page_data_bytes = page_size_tokens * token_size_bytes`。
- 相邻软件 page 的地址距离为
  `page_stride_bytes = align_up(page_data_bytes, page_alignment_bytes)`；
  对齐 padding 只影响地址间距，page 粒度请求大小仍为 `page_data_bytes`。
- `KVPageLayout.required_region_size()` 按完整软件 page 分配 context region；
  CLI workload JSON 中 `base_addr` 必须省略或为 0，由 `run.py` 调用
  `get_tensor_addr()` 分配（多实例为 `MemoryPool`，单实例为 `MemoryEngine`）。

### Pattern 与加载粒度

| 配置 | 精确语义 |
| --- | --- |
| `CONTIGUOUS` | 从 `start_token` 开始选择连续 `access_tokens` 个 token；`start_token` 只允许用于该 pattern。 |
| `SPARSE_UNIFORM` | 使用 `seed` 从 `[0, context_tokens)` 无放回均匀采样 `access_tokens` 个 token；采样顺序就是 workload 顺序。 |
| `SPARSE_PAGE_LOCAL` | 随机打乱软件 page，再从每个 page 随机选最多 `selected_tokens_per_page` 个 token，直到得到 `access_tokens` 个 token。 |
| `TOKEN` granularity | 每个被选 token 生成一条大小为 `token_size_bytes` 的请求，并保留 selector 顺序。 |
| `PAGE` granularity | 将被选 token 映射到 page，按首次触达顺序对 page ID 去重；每个唯一 page 生成一条大小为 `page_data_bytes` 的请求。 |

workload 层不排序、不合并相邻请求。Page 粒度的首次触达去重是“一个软件
page 只加载一次”的语义，不属于请求合并。请求进入 engine 后，backend 仍可
按自身配置执行转换：Ramulator 拆分 DRAM transaction；MQSim 根据
`mqsim.json` 的 `merge_contiguous` 和 `request_size` 执行 trace 合并与切片。

`GeneratedKVCacheLoad.stats` 的口径：

- `selected_tokens`：selector 产生的 token 数；
- `unique_pages`：这些 token 命中的唯一软件 page 数；
- `logical_requests`：提交到 `MemoryEngine` 的请求数；
- `demand_bytes = selected_tokens * token_size_bytes`；
- `issued_bytes = sum(request sizes)`；
- `page_utilization = selected_tokens / (unique_pages * page_size_tokens)`；
- `read_amplification = issued_bytes / demand_bytes`。

以上都是 workload/engine 入口口径，不等于 Ramulator transaction 数或 MQSim
trace line/sector 数。

### JSON 与 CLI

KV JSON 的必填字段是 `access_tokens`、`context_tokens`、
`token_size_bytes`、`pattern` 和 `granularity`；可选
`workload_type` 固定为 `kv_cache_load`。样例位于
`configs/workloads/`，覆盖三种 pattern 和两种粒度的全部六种组合。

```bash
cd ..
python -m storage_mem_sim.run \
  -c storage_mem_sim/configs/analytic.json \
  -w storage_mem_sim/configs/workloads/kv_sparse_page.json
```

`--workload` 不能与通用负载参数 `--num-requests`、`--size` 同时使用。
CLI 默认为单实例；`instances>1` 时自动创建 `MemoryPool`，
KV workload 通过 Pool 的 global 地址空间分配并提交。程序化使用中
单实例直接使用 `MemoryEngine`，多实例使用 `MemoryPool`。

## 后端选择与分析方法

### 1. 先定义问题和 workload

记录内存类型、读写比例、请求数量、单请求大小、地址连续性/步长、总字节数、实例数、容量和预期并行度。任何对比都应固定这些条件，除非它们本身是实验变量。

### 2. 用 Analytic 建立基线

使用 `T_roof = bytes / peak_bandwidth` 检查单位和数量级。Analytic 把请求串行求和，不表达 bank/channel 并行、排队、row locality、NAND 固有延迟或 host overhead。真实后端明显快于该“峰值带宽”基线，通常意味着字节统计、并行口径或单位有误。

### 3. 选择高精度后端解释差距

- DRAM/HBM 用 Ramulator：关注 transaction 对齐与放大、地址映射、channel/bank 并行、row hit、调度、刷新、控制器最大周期及 YAML 器件 preset。
- SSD/NVMe 用 MQSim：关注 512 B sector/LBA、相邻请求是否合并、trace `request_size` 切片、CWDP 分布、channel/chip/die/plane 几何、读写比例、延迟、IOPS 和带宽 bound 的转换。

### 4. 做不变量和敏感性检查

- `requested_bytes`、backend 实际处理字节和指标分母应一致。
- Ramulator 的 `num_media_reqs` 应反映 transaction 覆盖数；未对齐访问可能多一个 transaction。
- MQSim 的 engine 请求数、合并后 chunk 数和 trace 行数是不同层级，不应混用。
- 请求大小变化时：固定总字节看 IOPS/带宽转换；固定请求数看总负载变化。
- 地址模式变化时：连续、固定 stride、随机、热点分别测试。
- 实例数变化时同时报告池级聚合结果与各实例请求数，并牢记池级并行是“各实例独立、池级时间取 max”的建模假设。
- 对高精度结果至少做一次极小 trace 的手算或 direct-backend 对照；Ramulator 已有 wrapper-vs-direct integration tests。

### 5. 报告结论

至少给出配置文件、命令、代码版本、是否构建 native backend、workload 定义、预热/重复方式（如有）、时间/周期/带宽/IOPS、请求计数层级、相对 Analytic 基线的差距，以及该后端没有覆盖的系统成本。不要跨后端直接比较 `cycles`；优先统一到秒和 B/s，并说明时钟来源。

## 开发规范

- Python 目标版本为 3.10+。保持现有 dataclass、类型标注、模块 docstring 和 `logging` 风格；库代码不要新增无条件 `print`，CLI/明确的仿真进度输出除外。
- 公共 API 使用绝对含义清楚的名称，并在 docstring 标注单位。新增配置字段必须同时更新 dataclass、CLI/config 示例、校验和文档。
- 尽早校验无效输入，异常信息包含字段和值。不要静默修正会改变实验语义的配置。
- 不要在 `MemoryEngine` 中用 backend 类型分支实现介质行为。后端差异封装在 `BaseMediaSystem` 子类或 wrapper 内。
- 临时文件使用唯一名称并在 `finally` 中清理；如果产物有意保留用于诊断，路径必须可发现且避免覆盖并发任务。
- 保持指标层级清晰：logical engine request、backend/media request、MQSim trace line 不可混称。新增累计指标时说明应求和、取最大值、加权平均还是重算。
- 修改公式、地址变换、单位或并行语义时必须增加边界测试，并在注释中写出公式与假设，而非只写实现步骤。
- 配置样例应可复现；不要提交机器专属绝对路径。JSON 用于 CLI 包装配置，Ramulator 原生器件配置使用 YAML，MQSim 使用 XML。
- 不手改构建产物或上游 submodule 来绕过适配层问题。确需修改 submodule 时，把它视为独立变更并说明对应上游 commit。

## 测试与验证

在仓库父目录运行包级命令最稳妥：

```bash
python -m pytest storage_mem_sim/tests
python -m pytest storage_mem_sim/tests/workload/kv_cache_load
python -m pytest storage_mem_sim/tests/test_memory_pool.py              # 池路由与聚合
python -m pytest storage_mem_sim/tests/test_event_transfer.py          # 事件路径的均分带宽与进度表
python -m storage_mem_sim.run -c storage_mem_sim/configs/analytic.json
python -m storage_mem_sim.run -c storage_mem_sim/configs/analytic_pool.json     # 池同步路径
```

也可在仓库根目录执行 `python -m pytest`；测试使用相对导入，环境需能把仓库作为 package 解析。开发依赖：

```bash
python -m pip install -e '.[dev]'
```

验证策略：

- 纯 engine、配置、metrics、Analytic 或 MQSim trace/XML 逻辑：运行相应单测，最后运行完整 `pytest`。
- KV workload 变更：运行 `python -m pytest tests/workload/kv_cache_load`；修改 selector、layout、单位、page 去重或统计公式时，必须补充对应边界测试。
- KV workload 的 Ramulator/MQSim 看护分别使用 `ramulator_native` 和 `mqsim_native` marker；交付时明确 native 测试是实际运行还是跳过。
- Ramulator 变更：除单元测试外运行 `tests/test_ramulator_integration.py`；未安装 native binding 时相关测试会跳过，交付说明必须明确“跳过”而非“通过”。
- MQSim native/C++ 变更：运行 trace/XML 单测和 native integration tests，确认输出解析，并用小 workload 做一次端到端仿真。
- 文档/配置变更：至少运行 Analytic CLI，并检查文档中的路径、单位和命令与当前代码一致。

Native 后端按需构建，不要为了无关任务重编译：

```bash
git submodule update --init media/ramulator_wrapper/ramulator2
python -m pip install -e media/ramulator_wrapper/ramulator2

git submodule update --init media/mqsim_wrapper/MQSim
python -m pip install -e media/mqsim_wrapper
```

显式运行 KV workload native tests：

```bash
python -m pytest tests/workload/kv_cache_load -m ramulator_native
python -m pytest tests/workload/kv_cache_load -m mqsim_native
```

## 常见陷阱

- 仓库目录名是 `storage_mem_sim`，但发行包名是 `memengine`；源码使用相对导入，示例通常通过 `python -m storage_mem_sim.run` 从父目录运行。
- `MemoryEngineConfig` 的容量字段在 `__post_init__` 派生。构造后再赋 `media_config` 不会自动重算容量。
- 多实例池假设各实例同构、独立、并行：池级 `time` 取各实例最大值，适用于均衡负载的代表性估计；不适用于异构实例或跨实例带宽共享的精确关键路径。
- `MemoryRequest.media_req_num` 是按 engine granularity 的估计；Ramulator 的实际覆盖数由对齐后的 transaction 分解决定，MQSim 还会合并和切片。
- Analytic 的 `bandwidth` 按 GiB/s（`1024**3`）解释；报告时须注明口径（CLI 结果行按十进制 GB/s 打印，与配置口径不同）。
- MQSim XML 的 IOPS 是 trace 请求经过 NVMe/PCIe/SSD 路径后的端到端 device IOPS，不是 NAND 内部 page read/program transaction rate；Analytic 和 Ramulator 不提供 IOPS。
- MQSim `handler_mem_request()` 会在 wrapper 的 `trace/` 下保留生成 trace/workload/output；不要把运行产物误当源码提交。
- `configs/mqsim.json` 中的字段不一定都被 CLI 使用；新增或依赖字段前沿 `run.py -> MediaConfig -> backend` 路径确认实际生效。
- `access_tokens` 始终表示 selector 选择的 token 数，不直接表示 page 数。对 `SPARSE_PAGE_LOCAL`，完整 page 条件下预计触达 page 数为 `ceil(access_tokens / selected_tokens_per_page)`。
- `SPARSE_UNIFORM + PAGE` 是“随机 token 后映射到唯一 page”，最终 page 数不是固定配置值；若要可控的随机 page 数，使用 `SPARSE_PAGE_LOCAL + PAGE`。
- `page_data_bytes` 是单个软件 page 的有效数据量；本次 page 请求总字节数是 `unique_pages * page_data_bytes`，不要把它误写成整个 workload 的 page 大小。
- workload 的“不合并”只约束 generator 输出。MQSim 是否继续合并由 `configs/mqsim.json` 的 `merge_contiguous` 决定，trace slice size 由同一配置的 `request_size` 决定。
- KV CLI 状态栏中的 `Trace slice` 是 MQSim backend 参数；实际 KV 请求数以结果区的 `Requests`/`GeneratedKVCacheLoad.stats.logical_requests` 为准。
- `MemoryEngineConfig` 的容量为**单实例口径**（`capacity`，字节）。`MemoryPoolConfig.media_config` 的 `capacity` 与 `bandwidth` 均为**总量**口径：capacity 由 pool 构建时按整 GiB 整除（余数归最后一个实例，第一个实例容量小于地址对齐粒度——即份额不足 1 GiB——时抛中文 `ValueError`）；bandwidth 在 config 初始化时 ÷instances 均分（只影响 Analytic；Ramulator/MQSim 的带宽由器件/仿真决定），N 实例各得 bandwidth/N 并行执行，聚合峰值 = 配置带宽。
- 池级 `issue_request` 的 `time` 取各实例最大值，`bandwidth = Σbytes / max_time`（精确重算），`iops` = 各实例非 None 值的平均（IOPS 是单实例设备属性，不求和；全 None 则 None）。
- 池成员 engine 不得单独调用 `reset_addr()` 或 `get_tensor_addr()`：池的全局水位是各 engine 水位之和，绕开 pool 会破坏打包不变量（静默地址复用或 invariant 报错）。池级重置统一用 `MemoryPool.reset_addr()`。
- 事件接口只支持 Analytic 后端：Ramulator、MQSim 后端的池调用 `submit` 抛 `RuntimeError`。
- 事件路径（`MemoryPool.submit`、`finish`、`progress`）不修改同步路径的累计指标（`engine_metrics`、`system_metrics`），两条路径分开记账；事件传输的时长取自 `TransferResult`。
- 一条传输的介质时长是 `standalone_time` 与 `contention_delay` 之和。`contention_delay` 按分段累加（每段交付的字节数乘以这一段速率的倒数与独占带宽倒数的差），与完成时刻的浮点舍入无关：没有与其他传输重叠的传输精确为 0，介质时长与同步路径 `issue_request` 的 `total_time` 逐位相同。不要用 `finish_time - arrival_time` 当介质时长，它带时钟的浮点舍入。
- 实例上还有未交付完的事件传输时调用 `issue_request` 抛 `RuntimeError`：同步路径按独占设备计时，不能与均分中的传输共用同一个实例。已经交付完、尚未结清的传输不占份额，不影响同步路径。
- 事件路径没有取消接口。调用方不再结清的传输在交付完之后释放份额，它的结果记录留在池里直到进程结束；出错收尾和重置时怎样清掉在途传输另行设计。
- 用紧凑请求列（`RequestColumns`、`MergedRequestColumns`）提交的传输只按窗口汇总字节，没有逐片段的字节映射，调用 `progress` 抛 `ValueError`；需要进度表时把地址和大小展开成列表。
- `RequestColumns.summarize` 的 `offset` 按“本请求列的偏移加 `offset`”平移后的地址校验和汇总，与 `shifted(offset)` 的汇总相同；单窗口内各处复用汇总的调用方靠它避免原地修改 `offset`。合并请求列里任一段的请求地址为负或超出容量时整条提交被拒绝，报这一段的 `ValueError`。合并请求列每层新建，不要让它保存列视图或与视图互相强引用：关闭自动 GC 的调用方里，循环引用的对象会随层数积累。
- 单个 `MemoryEngine.issue_request` 的 Analytic 紧凑分支按请求列的 `offset` 和 `runs` 取地址上界，再调用 `summarize`；提交给它的请求列类型都要提供这两个属性。合并请求列的 `runs` 每次访问都重新构造区间，只在这条同步分支上使用，内存池的提交只经 `summarize`，不要在逐层提交的路径上读取。
- 事件路径的预测完成时刻只包含调用时刻之前的提交，新提交只会让它变晚。调用方每次 `submit` 之后要用返回的快照重新安排完成事件。
- 一个实例上的部分交付完就释放份额，只影响同一实例上的其他传输；跨实例的传输在其他实例上的部分不受影响。
- 浮点舍入的余量只在结清时使用：`finish` 的调用时刻比这条传输的完成时刻早、相差不超过调用时刻的 1e-12 时，时钟推进到完成时刻再取走结果；相差更多时抛 `ValueError`。时钟推进和 `submit` 不使用余量，不会提前完成任何传输，同一时刻陆续提交的小传输同样平分带宽。
- 时钟的浮点分辨率表示不了某个转折点之前的时长时报 `RuntimeError`：时钟在 1e6 秒以上、传输只有几十字节时才会出现，KV 传输到不了这个范围。

## 相关文档

- `README.md`：安装和快速运行入口。
- `docs/multi_instance_design.md`：多实例地址空间、分配策略与 pool/engine 职责划分的设计文档。
- `docs/design.md`：较详细的架构背景；可能落后于实现，使用时与本文件和源码核对。
- `docs/kv_cache_load_workload.md`：KV workload 的 pattern、token/page 粒度、JSON 配置、统计口径和 backend 边界。
- `docs/ramulator_config.md`：Ramulator 配置说明。
- `docs/MQSim后端说明.md`：MQSim 后端总览。
- `docs/trace_generation_analysis.md`、`docs/MQSim_xml说明.md`：trace 生成、地址转换和 XML 专题。
- `docs/mqsim_ssd_guide.md`：SSD 配置与分析指南。

## 修改完成前检查

1. 变更是否尊重 engine/media/wrapper 的职责边界？
2. 单位、请求层级、实例数和并行假设是否写清？
3. 是否只改了自研源码，且保留了用户已有变更？
4. 是否覆盖正常、空输入、边界、未对齐和无效配置？
5. 高精度后端测试是真正运行还是因依赖缺失跳过？
6. README、配置示例、设计文档和本文件是否需要同步？
7. 若修改 KV workload，是否仍只通过 `MemoryEngine` 对接 backend，并保持 selector 顺序、page 首次触达去重和统计口径一致？
