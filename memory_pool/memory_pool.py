"""MemoryPool — 多实例地址管理、路由与池级指标。"""

import bisect
import dataclasses
import logging
from dataclasses import dataclass
from operator import add
from typing import Dict, List, NamedTuple, Optional, Tuple, TYPE_CHECKING

from ..memory_engine import MemoryEngineConfig
from ..memory_metrics import MemoryMetrics
from ..memory_type import MemoryRequestType, MemoryType
from ..request_columns import compact_columns
from ..media.analytic_media_system import AnalyticMediaSystem
from ..transfer_metrics import (
    TransferPart, TransferPartPrediction, TransferPrediction, TransferResult,
)

if TYPE_CHECKING:
    from ..memory_engine import MemoryEngine

logger = logging.getLogger(__name__)


class _Registered(NamedTuple):
    """池里登记的一条事件传输；字节数和独占时长在提交时算定，之后不变。"""

    arrival_time: float
    parts: List[Tuple["MemoryEngine", int, Optional[tuple]]]
    size_bytes: int
    standalone_time: float


@dataclass
class MemoryPoolConfig:
    """MemoryPool 的配置，多实例场景的统一配置入口。

    Attributes:
        instance_count: 实例数量（>= 1）。
        memory_type: 介质类型元数据（透传给各 engine，不影响仿真行为）。
        media_config: 介质后端配置。``capacity`` 按**总容量**（GiB）
                      解释：``MemoryPool`` 构建时按整 GiB 整除，前
                      n-1 个实例各 ⌊total ÷ n⌋ GiB，余数全部归最后
                      一个实例；第一个实例容量小于地址对齐粒度
                      （整 GiB 整除下即份额不足 1 GiB）时抛
                      ``ValueError``。``bandwidth`` 也按
                      **总量**口径解释：``__post_init__`` 将其均分为
                      每实例值（bandwidth ÷ instance_count）后写回，
                      聚合峰值 = 配置带宽；均分只影响 Analytic 后端
                      （Ramulator/MQSim 的带宽由器件组织/仿真决定，
                      不消费该字段）。
    """

    instance_count: int = 1
    memory_type: MemoryType = MemoryType.HBM
    media_config: Optional[object] = None   # MediaConfig，使用前必须设置

    def __post_init__(self):
        if self.instance_count < 1:
            raise ValueError(
                f"instance_count must be >= 1, got {self.instance_count}"
            )
        if self.media_config is not None:
            # 总带宽口径 → 每实例值：聚合峰值 = 配置带宽（N 实例各得
            # bandwidth/N，并行执行）。capacity 保持总容量口径，窗口
            # 划分（整 GiB 整除、余数归最后实例）在 MemoryPool 构建时
            # 进行。
            total_bw = self.media_config.bandwidth
            per_bw = total_bw / self.instance_count
            self.media_config = dataclasses.replace(
                self.media_config, bandwidth=per_bw
            )
            if self.instance_count > 1:
                logger.info(
                    "MemoryPoolConfig: bandwidth=%.1f GiB/s is TOTAL; "
                    "per-instance = %.1f / %d = %.1f GiB/s",
                    total_bw, total_bw, self.instance_count, per_bw,
                )


class MemoryPool:
    """由多个 MemoryEngine 实例组成、共享全局地址空间的池。

    池拥有全局字节地址空间：每个实例获得一个固定且不重叠的窗口
    ``[global_base, global_base + capacity)``，窗口信息（基址、容量）
    直接保存在 engine 上（``global_base`` / ``capacity_bytes``）。所有
    池级地址均为全局地址；实例本地地址通过减去窗口基址得到。

    分配为**顺序全局打包**：水位单调推进，填满一个窗口后自然延伸到
    下一个窗口，因此一个 allocation 可以跨越多个实例（engine 本地水位
    与全局水位天然同步）。请求同样可以跨界：``issue_request()`` 按窗口
    边界把跨界请求切成片段，分别路由到所属 engine。不支持迁移和复制。

    池按并行语义聚合各 engine 的结果：池级 ``time`` 取各实例时间的
    最大值，池级 ``bandwidth`` 为总字节数除以该最大时间。

    事件路径（``submit``、``finish``、``progress``）把一条传输按窗口拆给各实例，
    在途传输在每个实例上平分该实例的带宽。每个实例上的部分交付完就释放份额，
    与调用方何时调用 ``finish`` 无关；一条传输的完成时刻取各部分的较大者。
    池只有一个事件时钟，每次调用先把全部实例推进到该时刻。
    事件路径不修改同步路径的累计指标。
    """

    def __init__(self, config: MemoryPoolConfig):
        """按 *config* 构建 engine 池。

        每个实例的 ``MemoryEngineConfig`` 由 pool 内部从
        ``config.memory_type`` / ``config.media_config`` 派生。窗口
        容量按整 GiB 划分：前 n-1 个实例各 ⌊总容量 ÷ n⌋ GiB，余数
        全部归最后一个实例；除容量余数外各实例同构。

        TODO(phase-2): 支持可插拔的分配策略（LEAST_ALLOCATED、加权、
        段表条带化等）。当前固定为顺序全局打包。

        TODO(phase-2): 支持异构实例（各 engine 容量/带宽不同）。
        """
        engine_config = MemoryEngineConfig(
            memory_type=config.memory_type,
            media_config=config.media_config,
        )

        n = config.instance_count
        total_gib = (
            config.media_config.capacity if config.media_config else 0.0
        )
        base_gib = int(total_gib / n)
        last_gib = total_gib - base_gib * (n - 1)
        if n > 1 and last_gib != base_gib:
            logger.info(
                "MemoryPool: %.4f GiB over %d instances: base windows "
                "%d GiB, last window takes the remainder (%.4f GiB)",
                total_gib, n, base_gib, last_gib,
            )

        # 构建各 engine，窗口基址直接记录在 engine.global_base 上。
        # 整 GiB 窗口边界必然按地址粒度对齐，打包不变量不受影响。
        self._engines: List["MemoryEngine"] = []
        base = 0
        for idx in range(n):
            cfg = dataclasses.replace(engine_config)
            cfg.capacity = int(
                (last_gib if idx == n - 1 else base_gib) * 1024 ** 3
            )
            from ..memory_engine import MemoryEngine
            engine = MemoryEngine(cfg)
            if idx == 0:
                # 第一个窗口至少要容得下一个粒度单位：整 GiB 整除下即
                # base_gib == 0（份额不足 1 GiB）；单实例池也可能配置
                # 出亚粒度容量。
                gran = engine.mem_config.granularity
                if engine.capacity_bytes < gran:
                    raise ValueError(
                        f"第一个 engine 的容量 {engine.capacity_bytes} B "
                        f"小于地址对齐粒度 {gran} B（总容量 "
                        f"{int(total_gib * 1024 ** 3)} B ÷ {n} 个实例）；"
                        f"请增大 capacity 或减少 instances"
                    )
            engine.instance_id = idx
            engine.global_base = base
            self._engines.append(engine)
            base += engine.capacity_bytes

        self._bases = [e.global_base for e in self._engines]
        self._total_capacity = base
        # 已登记、尚未被 finish 取走的传输；键的插入顺序即到达顺序。
        self._transfers: Dict[str, _Registered] = {}

    # ------------------------------------------------------------------
    # 访问器
    # ------------------------------------------------------------------

    @property
    def instances(self) -> tuple:
        """池中全部 MemoryEngine 实例组成的元组。"""
        return tuple(self._engines)

    @property
    def total_capacity_bytes(self) -> int:
        """池的总容量（字节），即各实例窗口容量之和。"""
        return self._total_capacity

    @property
    def global_addr(self) -> int:
        """下一次分配的起始全局地址（分配水位）。

        顺序全局打包下，水位 = 各 engine 本地水位之和（前面的实例
        填满后才轮到后面的实例），对任意实例数都有确定语义。
        """
        return sum(e.global_addr for e in self._engines)

    def get_engine(self, engine_id: int) -> "MemoryEngine":
        """返回给定实例 id 对应的 engine。"""
        if not 0 <= engine_id < len(self._engines):
            raise IndexError(
                f"engine_id {engine_id} out of range for "
                f"{len(self._engines)} instances"
            )
        return self._engines[engine_id]

    def _split_range(self, addr: int, size_bytes: int):
        """把全局区间按窗口边界切成 ``(engine, local_addr, frag_bytes)``。

        单窗口区间只产生一个片段；跨界区间产生多个片段，按地址顺序。
        """
        if addr < 0:
            raise ValueError(f"addr must be >= 0, got {addr}")
        if size_bytes <= 0:
            raise ValueError(f"size_bytes must be > 0, got {size_bytes}")
        end = addr + size_bytes
        if end > self._total_capacity:
            raise ValueError(
                f"range [0x{addr:x}, 0x{end:x}) exceeds pool capacity "
                f"0x{self._total_capacity:x}"
            )
        idx = bisect.bisect_right(self._bases, addr) - 1
        pos = addr
        while pos < end:
            engine = self._engines[idx]
            window_end = engine.global_base + engine.capacity_bytes
            frag = min(end, window_end) - pos
            yield engine, pos - engine.global_base, frag
            pos += frag
            idx += 1

    # ------------------------------------------------------------------
    # 分配
    # ------------------------------------------------------------------

    def get_tensor_addr(self, size_bytes: int) -> int:
        """分配 *size_bytes* 并返回全局起始地址。

        顺序全局打包：从当前水位 ``global_addr`` 取一段连续全局区间，
        溢出窗口边界的部分自然延伸到后续实例（各 engine 的本地水位
        与全局水位保持同步）。
        """
        if size_bytes <= 0:
            raise ValueError(f"size_bytes must be > 0, got {size_bytes}")

        aligned = self.align_up(size_bytes)
        addr = self.global_addr
        if addr + aligned > self._total_capacity:
            raise ValueError(
                f"pool capacity exhausted: watermark 0x{addr:x} + aligned "
                f"{aligned} B exceeds total 0x{self._total_capacity:x} B"
            )

        # 逐窗口分配片段。打包不变量保证 engine 返回的本地地址与窗口
        # 偏移一致；不一致说明有调用方绕开 pool 直接分配过。
        for engine, local, frag in self._split_range(addr, aligned):
            got = engine.get_tensor_addr(frag)
            if got != local:
                raise RuntimeError(
                    f"allocation invariant broken: engine "
                    f"{engine.instance_id} watermark 0x{got:x} != expected "
                    f"local 0x{local:x}; do not allocate on pool engines "
                    "directly"
                )
        return addr

    def align_up(self, size_bytes: int) -> int:
        """按对齐粒度向上取整。

        各实例同构、粒度一致，直接委托给第一个 engine 的同名方法。
        """
        return self._engines[0].align_up(size_bytes)

    def reset_addr(self):
        """将所有成员 engine 的分配水位清零。

        池的全局水位是各 engine 本地水位之和，没有独立变量，因此池级
        重置必须逐个清零成员 engine。这是唯一合法的池级重置方式：
        单独对某个成员 engine 调 ``reset_addr()`` 会破坏打包不变量，
        导致静默地址复用或下一次分配时 invariant 报错。
        """
        for engine in self._engines:
            engine.reset_addr()

    # ------------------------------------------------------------------
    # 同步批量路径
    # ------------------------------------------------------------------

    def issue_request(
        self,
        addr: List[int],
        size: List[int],
        req_type: List[MemoryRequestType],
    ) -> MemoryMetrics:
        """通过池同步执行一批请求。

        三个列表必须等长，且全部使用**全局**地址。每个请求按窗口边界
        切成一个或多个片段（见 ``_split_range``），跨界请求的各片段
        分别路由到所属 engine；发给各 engine 的子批次使用本地地址。
        假定各实例并行执行，因此池级结果按如下方式
        聚合：``total_time``/``cycles`` 取各实例最大值，
        ``memory_reqs_num`` 求和，``bandwidth`` = 总字节数 / 最大时间
        （精确重算）；IOPS 是单实例设备属性，不求和——``iops`` 为各
        实例非 None 值的平均值（全 None 时为 None，read/write 通道
        同理）。

        Raises:
            ValueError: 三个列表长度不一致，或地址、大小超出池的范围。
            RuntimeError: 池里还有事件路径上未交付完的传输。同步路径按各实例独占
                设备计时，与均分中的传输不能共用同一个池。
        """
        if any(engine.has_active_transfers for engine in self._engines):
            raise RuntimeError(
                "issue_request cannot run while event transfers are in flight")
        n = len(addr)
        if len(size) != n or len(req_type) != n:
            raise ValueError("addr, size, req_type must have the same length")
        if n == 0:
            return MemoryMetrics()

        columns = compact_columns(addr, size, req_type)
        if columns is not None and all(isinstance(engine.media_system, AnalyticMediaSystem)
                                       for engine in self._engines):
            windows = [(engine.global_base, engine.global_base + engine.capacity_bytes)
                       for engine in self._engines]
            summaries = columns.summarize(windows, self._total_capacity)
            # 全部范围通过校验后才登记任一实例，非法批次不能部分提交。
            results = [engine._issue_analytic_summary(summary)
                       for engine, summary in zip(self._engines, summaries) if summary[3]]
            seconds = max((result.total_time for result in results), default=0.0)
            return MemoryMetrics(total_time=seconds,
                                 memory_reqs_num=sum(result.memory_reqs_num for result in results),
                                 bandwidth=columns.total_bytes / seconds if seconds else 0.0)

        per_engine: Dict[
            int, Tuple["MemoryEngine", List[int], List[int], List[MemoryRequestType]]
        ] = {}
        if len(self._engines) == 1:
            # 单实例全局基址为零，保留范围校验后直接复用只读请求列。
            for address, length in zip(addr, size):
                if address < 0:
                    raise ValueError(f"addr must be >= 0, got {address}")
                if length <= 0:
                    raise ValueError(f"size_bytes must be > 0, got {length}")
                if address + length > self._total_capacity:
                    raise ValueError(f"range [{address}, {address + length}) exceeds pool capacity {self._total_capacity}")
            engine = self._engines[0]
            per_engine[engine.instance_id] = (engine, addr, size, req_type)
        else:
            for i in range(n):
                for engine, local, frag in self._split_range(addr[i], size[i]):
                    entry = per_engine.get(engine.instance_id)
                    if entry is None:
                        entry = (engine, [], [], [])
                        per_engine[engine.instance_id] = entry
                    entry[1].append(local)
                    entry[2].append(frag)
                    entry[3].append(req_type[i])

        total_time = 0.0
        total_cycles = 0
        total_reqs = 0
        total_bytes = 0
        iops_values: List[float] = []
        iops_read_values: List[float] = []
        iops_write_values: List[float] = []
        for engine, local_addrs, sizes, types in per_engine.values():
            m = engine.issue_request(local_addrs, sizes, types)
            total_time = max(total_time, m.total_time)
            total_cycles = max(total_cycles, m.cycles)
            total_reqs += m.memory_reqs_num
            total_bytes += sum(sizes)
            if m.iops is not None:
                iops_values.append(m.iops)
            if m.iops_read is not None:
                iops_read_values.append(m.iops_read)
            if m.iops_write is not None:
                iops_write_values.append(m.iops_write)

        def _mean(values: List[float]) -> Optional[float]:
            if not values:
                return None
            return sum(values) / len(values)

        return MemoryMetrics(
            cycles=total_cycles,
            total_time=total_time,
            memory_reqs_num=total_reqs,
            bandwidth=(total_bytes / total_time if total_time > 0 else 0.0),
            iops=_mean(iops_values),
            iops_read=_mean(iops_read_values),
            iops_write=_mean(iops_write_values),
        )

    # ------------------------------------------------------------------
    # 事件路径（均分带宽）
    # ------------------------------------------------------------------

    def submit(
        self,
        addr: List[int],
        size: List[int],
        req_type: List[MemoryRequestType],
        *,
        now: float,
        transfer_id: str,
    ) -> List[TransferPrediction]:
        """在事件路径上提交一条传输，全部在途传输立即平分各实例的带宽。

        调用链：上层仿真器 → 本方法 → MemoryEngine.submit_transfer。
        三个列表必须等长并使用**全局**地址，校验规则与 ``issue_request`` 相同。
        地址跨过实例窗口的传输在每个窗口上各占一份份额，完成时刻取各部分的较大者。
        介质交付完之后，这条传输的份额立即释放，与调用方何时调用 ``finish`` 无关。

        Args:
            addr: 各请求的全局起始地址，单位 bytes。
            size: 各请求的字节数。
            req_type: 各请求的读写类型。
            now: 提交时刻，单位秒，不能早于池最近一次事件调用的时刻。池的时钟已经
                越过它时，到达时刻取池的时钟。
            transfer_id: 传输的标识，已登记的标识不能重复使用。
        Returns:
            池上全部在途传输的预测，按到达顺序排列；一条传输在各实例上的部分按
            实例序号排列。
        Raises:
            ValueError: 列表长度不一致、地址或大小非法、传输没有字节、标识已登记，
                或 now 早于最近一次事件调用。
            RuntimeError: 后端不支持事件路径，或时钟的浮点分辨率表示不了某个转折点
                之前的时长。
        """
        if len(size) != len(addr) or len(req_type) != len(addr):
            raise ValueError("addr, size, req_type must have the same length")
        if transfer_id in self._transfers:
            raise ValueError(f"transfer_id {transfer_id!r} is already registered")
        for engine in self._engines:
            if not engine.supports_event_transfers:
                raise RuntimeError(
                    "the event interface requires the Analytic backend, got "
                    f"{engine.media_system.config.media_type}")
        parts = self._transfer_parts(addr, size, req_type)
        if not parts:
            raise ValueError(f"transfer {transfer_id!r} carries no bytes")
        clock = self._advance_clock(now)
        for engine, part_bytes, _ in parts:
            engine.submit_transfer(transfer_id, part_bytes, clock)
        self._transfers[transfer_id] = _Registered(
            clock, parts, sum(part_bytes for _, part_bytes, _ in parts),
            self._standalone_time(parts))
        return self._predictions()

    def finish(self, transfer_id: str, *, now: float) -> TransferResult:
        """取走一条传输的结果。

        调用链：上层仿真器的就绪事件 → 本方法 → MemoryEngine.finish_transfer。
        now 晚于介质的完成时刻是正常的调用：请求的就绪时刻可以晚于介质完成时刻。
        TODO: 没有取消接口。出错收尾和重置时怎样清掉在途传输另行设计；
        调用方不再结清的传输在交付完之后释放份额，它的结果记录留在池里。

        Args:
            transfer_id: 传输的标识。
            now: 调用时刻，单位秒。
        Returns:
            这条传输的最终时长和各实例上部分的完整进度表，部分按实例序号排列。
        Raises:
            KeyError: 标识没有登记，或者它的结果已经被取走。
            ValueError: 还有实例上的部分没有交付完，或 now 早于最近一次事件调用。
                now 比介质完成时刻早、相差不超过 now 的 1e-12 时，时钟推进到完成时刻。
            RuntimeError: 时钟的浮点分辨率表示不了某个转折点之前的时长。
        """
        if transfer_id not in self._transfers:
            raise KeyError(f"transfer_id {transfer_id!r} is not registered")
        registered = self._transfers[transfer_id]
        self._advance_clock(now)
        for engine, _, _ in registered.parts:
            engine.check_transfer_completion(transfer_id, now)
        transfer_parts, delays = [], []
        for engine, part_bytes, fragments in registered.parts:
            _, _, _, segments, delay = engine.finish_transfer(transfer_id, now)
            transfer_parts.append(TransferPart(
                engine.instance_id, part_bytes, fragments or (), segments))
            delays.append(delay)
        del self._transfers[transfer_id]
        finish_time = max(part.segments[-1].end_time for part in transfer_parts)
        return TransferResult(
            transfer_id=transfer_id,
            arrival_time=registered.arrival_time,
            finish_time=finish_time,
            size_bytes=registered.size_bytes,
            standalone_time=registered.standalone_time,
            contention_delay=self._contention_delay(registered.parts, delays),
            parts=tuple(transfer_parts),
        )

    def progress(self, transfer_id: str) -> Tuple[TransferPart, ...]:
        """返回一条传输在各实例上的进度表。

        调用链：上层仿真器 → 本方法 → MemoryEngine.transfer_progress。
        每个实例上的部分各有一份进度表：已经过去的分段取实际记录，之后的分段
        按“这部分完成之前同一实例上没有新提交”预测到完成。
        传输在途、或已交付完尚未取走时都可以调用。

        Args:
            transfer_id: 传输的标识。
        Returns:
            各实例上的部分，按实例序号排列。
        Raises:
            KeyError: 标识没有登记。
            ValueError: 传输是用紧凑请求列提交的，没有逐片段的字节映射。
        """
        if transfer_id not in self._transfers:
            raise KeyError(f"transfer_id {transfer_id!r} is not registered")
        parts = self._transfers[transfer_id].parts
        if parts[0][2] is None:
            raise ValueError(
                "progress needs expanded addresses; compact request columns "
                "have no per-fragment byte mapping")
        return tuple(
            TransferPart(engine.instance_id, part_bytes, fragments,
                         engine.transfer_progress(transfer_id))
            for engine, part_bytes, fragments in parts)

    def _transfer_parts(
        self,
        addr: List[int],
        size: List[int],
        req_type: List[MemoryRequestType],
    ) -> List[Tuple["MemoryEngine", int, Optional[tuple]]]:
        """校验一条传输的地址，按实例窗口汇总字节并记录片段；不改变任何状态。

        Returns:
            各实例上的 (engine, 字节数, 片段)，按实例序号排列，与请求在列表里的先后
            无关。片段每项是（提交列表里的起点字节数，本部分里的起点字节数，字节数），
            连续落在同一实例上的请求合并成一项；紧凑请求列只汇总字节，片段为 None。
        Raises:
            ValueError: 地址为负、大小不是正数，或范围超出池容量。
        """
        columns = compact_columns(addr, size, req_type)
        if columns is not None:
            windows = [(engine.global_base, engine.global_base + engine.capacity_bytes)
                       for engine in self._engines]
            summaries = columns.summarize(windows, self._total_capacity)
            return [(engine, summary[0], None)
                    for engine, summary in zip(self._engines, summaries) if summary[0]]
        if (len(self._engines) == 1 and len(addr) and min(addr) >= 0 and min(size) > 0
                and max(map(add, addr, size)) <= self._total_capacity):
            # 单实例的池里每个请求只落在一个窗口里，逐个请求得到的片段在提交列表里
            # 首尾相接，合并成一项。这里只算聚合值，不逐个请求进入 Python 层的循环；
            # 空列表和没有通过校验的输入走下面的循环，由它报错。
            total = sum(size)
            return [(self._engines[0], total, ((0, 0, total),))]
        # 实例序号 → [字节数, 片段列表]；片段用可变列表，便于把连续的请求合并进上一项。
        split: Dict[int, list] = {}
        offset = 0
        for address, length in zip(addr, size):
            # 一个请求跨过窗口边界时，后一个片段在提交列表里的起点要加上
            # 这个请求已经落在前面实例上的字节。
            consumed = 0
            for engine, _, fragment in self._split_range(address, length):
                entry = split.setdefault(engine.instance_id, [0, []])
                previous = entry[1][-1] if entry[1] else None
                start = offset + consumed
                if previous is not None and previous[0] + previous[2] == start:
                    previous[2] += fragment
                else:
                    entry[1].append([start, entry[0], fragment])
                entry[0] += fragment
                consumed += fragment
            offset += length
        return [(self.get_engine(instance_id), entry[0], tuple(tuple(item) for item in entry[1]))
                for instance_id, entry in sorted(split.items())]

    def _advance_clock(self, now: float) -> float:
        """把全部实例推进到同一时刻，返回推进后的池时钟。

        调用链：MemoryPool.submit / finish → 本方法 → MemoryEngine.advance_transfer_clock。
        上一次 finish 可以把部分实例的时钟推进到介质的完成时刻，所以先取各实例时钟
        的最大值，再把落后的实例推进到它。推进是严格的，第二遍不会产生新的转折点，
        返回的时钟就是全部实例所在的时刻。

        Args:
            now: 调用时刻，单位秒。
        Returns:
            推进后的池时钟，单位秒，不早于 now。
        """
        clock = now
        for engine in self._engines:
            clock = max(clock, engine.advance_transfer_clock(now))
        for engine in self._engines:
            engine.advance_transfer_clock(clock)
        return clock

    def _predictions(self) -> List[TransferPrediction]:
        """按到达顺序汇总池上全部在途传输的预测。

        完成时刻取各实例上部分的较大者，剩余字节是各部分之和，
        独占时长取各部分的最大值，因共享多出的时长见 _contention_delay。
        """
        result = []
        predictions = {engine.instance_id: engine.transfer_predictions()
                       for engine in self._engines}
        for transfer_id, registered in self._transfers.items():
            part_predictions, delays = [], []
            for engine, _, _ in registered.parts:
                remaining_bytes, finish_time, delay = predictions[engine.instance_id][transfer_id]
                part_predictions.append(TransferPartPrediction(
                    engine.instance_id, remaining_bytes, finish_time))
                delays.append(delay)
            part_predictions = tuple(part_predictions)
            result.append(TransferPrediction(
                transfer_id=transfer_id,
                arrival_time=registered.arrival_time,
                size_bytes=registered.size_bytes,
                remaining_bytes=sum(item.remaining_bytes for item in part_predictions),
                finish_time=max(item.finish_time for item in part_predictions),
                standalone_time=registered.standalone_time,
                contention_delay=self._contention_delay(registered.parts, delays),
                parts=part_predictions,
            ))
        return result

    @staticmethod
    def _standalone_time(parts: List[Tuple["MemoryEngine", int, Optional[tuple]]]) -> float:
        """各实例上的部分各自独占所在实例的带宽时，所需时长的最大值。"""
        return max(part_bytes / engine.bandwidth_resource.bandwidth_bytes_per_sec
                   for engine, part_bytes, _ in parts)

    @staticmethod
    def _contention_delay(
        parts: List[Tuple["MemoryEngine", int, Optional[tuple]]],
        delays: List[float],
    ) -> float:
        """一条传输因与其他在途传输平分带宽多出的时长，单位秒。

        每个实例上的部分的时长是它独占这个实例带宽时的时长加上它在这个实例上
        因共享多出的时长；整条传输的时长取各部分的较大者，再减去整条传输的
        独占时长。按分段累加，与完成时刻的浮点舍入无关：各部分都没有与其他传输
        重叠时，结果精确为 0。

        Args:
            parts: 各实例上的 (engine, 字节数, 片段)。
            delays: 与 parts 顺序对应的各部分因共享多出的时长，已经过去的分段取
                实际值，之后的分段按没有新提交预测。
        """
        served = max(part_bytes / engine.bandwidth_resource.bandwidth_bytes_per_sec + delay
                     for (engine, part_bytes, _), delay in zip(parts, delays))
        return served - MemoryPool._standalone_time(parts)
