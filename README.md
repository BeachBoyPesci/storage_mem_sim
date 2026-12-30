# MemEngine

MemEngine 是一个面向 LLM 推理服务场景的内存/存储介质仿真框架。它位于上层服务/模型逻辑和底层介质仿真器之间，将 tensor、KV cache 等高层访问转换成后端可执行的请求，并返回 timing、bandwidth，以及 MQSim 端到端 device IOPS 等性能指标。

更详细的设计说明见 [docs/design.md](docs/design.md)。

## 后端说明

| 后端 | 用途 | 当前状态 |
| --- | --- | --- |
| `ANALYTIC` | 快速 roofline 估算，`time = bytes / bandwidth`；唯一支持事件接口（在途传输均分带宽）的后端 | 可直接使用 |
| `RAMULATOR` | 通过 Ramulator2 Python bindings 进行 DRAM 周期级仿真 | 安装/构建 Ramulator2 后可用 |
| `MQSIM` | SSD/NVMe 仿真，通过 pymqsim Python 库对接 MQSim C++ 仿真器 | trace 生成、CWDP 地址分配、XML 输出解析已完成 |

## 快速开始

```bash
# 1. 拉取代码
git clone <repo-url>
cd storage_mem_sim

# 2. 安装 Python 依赖
pip install pyyaml

# 3. 运行 Analytic 示例
cd ..
python -m storage_mem_sim.run -c storage_mem_sim/configs/analytic.json

# 可选：调整请求数量和单请求大小
python -m storage_mem_sim.run -c storage_mem_sim/configs/analytic.json --num-requests 32 --size 128

# 可选：运行随机稀疏 page KV cache workload
python -m storage_mem_sim.run \
  -c storage_mem_sim/configs/analytic.json \
  -w storage_mem_sim/configs/workloads/kv_sparse_page.json

# 4. 如需运行 Ramulator2 后端
cd storage_mem_sim
git submodule update --init media/ramulator_wrapper/ramulator2
pip install -e media/ramulator_wrapper

# 5. 运行 Ramulator2 示例
cd ..
python -m storage_mem_sim.run -c storage_mem_sim/configs/ramulator.json

# 6. 如需运行 MQSim 后端
cd storage_mem_sim
git submodule update --init media/mqsim_wrapper/MQSim
pip install -e media/mqsim_wrapper

# 7. 运行 MQSim 示例（带宽 bound：合并 + 大 I/O）
python -m storage_mem_sim.run -c storage_mem_sim/configs/mqsim.json --num-requests 64 --size 131072

# 8. MQSim IOPS bound（不合并 + 小 I/O）
python -m storage_mem_sim.run -c storage_mem_sim/configs/mqsim.json --num-requests 1024 --size 4096

# 9. 多实例 Analytic 池（4 GiB 流量顺序打包，跨窗口分发到全部 4 个实例）
python -m storage_mem_sim.run -c storage_mem_sim/configs/analytic_pool.json --num-requests 32768 --size 131072
```

## 事件接口：在途传输均分带宽

同步的 `issue_request` 按独占设备计时，每次调用立即返回。需要让多条在途传输竞争同一实例的带宽时，使用 `MemoryPool` 的事件接口，只有 `ANALYTIC` 后端支持。

```python
from storage_mem_sim.media import MediaConfig, MediaSystemBackend
from storage_mem_sim.memory_pool import MemoryPool, MemoryPoolConfig
from storage_mem_sim.memory_type import MemoryRequestType

# 容量 4 GiB，带宽 100 GiB/s：1 GiB 独占带宽时需要 0.01 秒
pool = MemoryPool(MemoryPoolConfig(media_config=MediaConfig(
    media_type=MediaSystemBackend.ANALYTIC, capacity=4, bandwidth=100)))

# 第一条传输在 0 秒提交
pool.submit([0], [1024 ** 3], [MemoryRequestType.KREAD], now=0.0, transfer_id="a")

# 第二条传输在 0.005 秒提交，此后两条各得一半带宽
predictions = pool.submit([1024 ** 3], [1024 ** 3], [MemoryRequestType.KREAD],
                          now=0.005, transfer_id="b")
for item in predictions:
    print(item.transfer_id, item.finish_time)    # a 0.015  b 0.02

# 交付完之后取走结果：完成时刻、独占时长、竞争时延和各实例部分的进度表
result = pool.finish("a", now=0.015)
print(result.finish_time, result.standalone_time, result.contention_delay)    # 约 0.015 0.01 0.005
```

`standalone_time` 与 `contention_delay` 之和是这条传输的介质时长。没有与其他传输重叠的传输，`contention_delay` 精确为 0，介质时长与同步接口 `issue_request` 给出的 `total_time` 相同。

- `submit` 返回池上全部在途传输的预测完成时刻。新提交会让同一实例上其他在途传输的预测变晚，每次提交后按新的快照安排完成事件。
- 一条传输在介质上交付完，它的份额立即释放，与何时调用 `finish` 无关。
- `progress(transfer_id)` 返回各实例部分的进度表：已经过去的分段取实际记录，之后的分段预测到完成。
- 有未交付完的事件传输时调用 `issue_request` 抛 `RuntimeError`；事件路径不修改同步路径的累计指标。
