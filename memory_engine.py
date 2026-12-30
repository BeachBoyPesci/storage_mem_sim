"""Memory Engine —— 内存请求生命周期管理的核心模块。

MemoryEngine 对一个物理介质实例建模。它负责地址分配、请求构造，
并通过同步的 ``issue_request()`` 批量路径，把性能仿真委托给配置的
MediaSystem 后端。事件路径（``submit_transfer``、``finish_transfer``）
把在途传输交给后端提供的带宽资源做均分竞争。
"""

import math
import logging
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from .memory_type import MemoryRequestType, MemoryType
from .memory_request import MemoryRequest
from .memory_metrics import MemoryMetrics, MemoryEngineMetrics
from .media.analytic_media_system import AnalyticMediaSystem
from .media.bandwidth import EqualShareBandwidth
from .request_columns import compact_columns
from .transfer_metrics import ProgressSegment

logger = logging.getLogger(__name__)


@dataclass
class MemoryEngineConfig:
    """MemoryEngine 的配置。

    Attributes:
        memory_type: 内存/存储介质类型（HBM、DDR、SSD、HBF）。仅作元数据
                     记录（日志、报告），不影响仿真行为。
        media_config: 介质后端配置。MemoryEngine 内部通过
                      MediaSystemFactory.create(media_config) 使用它。
                      必须设置 media_config.capacity（GiB）。
        granularity: 地址对齐粒度，单位为字节。对 Ramulator 从 DRAM spec
                     自动派生；其他后端以此作为回退值。

    自动计算（从 media_config.capacity 派生，单实例口径）：
        capacity: 实例容量，单位为字节（= capacity_GiB * 1024**3）。
    """
    # TODO: memory_type 是调用方自声明的标签，与后端实际仿真的器件没有
    # 一致性校验——ramulator 的器件由 YAML preset 决定、mqsim 固定为 SSD，
    # 声明值可能与二者矛盾（如 memory_type=SSD 配 ramulator 后端）。
    # 出报告时应同时记录后端类型，或改为由后端自报介质信息。
    memory_type: MemoryType = MemoryType.HBM
    media_config: Optional[object] = None   # MediaConfig，使用前必须设置
    granularity: int = field(default=0, init=False)  # 由 MemoryEngine 根据后端设置

    # 在 __post_init__ 中根据 media_config.capacity 自动计算
    capacity: int = field(default=0, init=False)

    def __post_init__(self):
        if self.media_config is not None:
            self.capacity = int(self.media_config.capacity * 1024 ** 3)


class MemoryEngine:
    """单个物理介质实例。

    ``issue_request()`` 把一批请求委托给配置的 MediaSystem 后端做
    吞吐量仿真。多实例寻址和路由位于 ``memory_pool.MemoryPool``。
    事件路径只处理落在本实例上的字节数，地址校验和跨实例拆分由池完成。
    """

    def __init__(self, mem_config: MemoryEngineConfig):
        """创建 engine 及其 MediaSystem 后端。

        使用 MediaSystemFactory 从 *mem_config.media_config* 实例化
        后端，并从后端推导地址粒度（例如 Ramulator 的 ``_tx_bytes``，
        否则为 64 B）。
        """
        self.mem_config = mem_config
        self.global_addr: int = 0
        self.engine_metrics = MemoryEngineMetrics()

        self.instance_id: int = 0
        self.global_base: int = 0

        if mem_config.media_config is None:
            raise ValueError("MemoryEngineConfig.media_config is required")
        from .media.media_system_factory import MediaSystemFactory
        self.media_system = MediaSystemFactory.create(mem_config.media_config)
        # 事件路径使用的带宽资源；后端不支持时为 None，事件接口被调用时报错。
        self.bandwidth_resource = self.media_system.create_bandwidth_resource()

        tx = getattr(self.media_system, '_tx_bytes', None)
        self.mem_config.granularity = tx if tx else 64

        logger.info(
            "MemoryEngine init: mem_type=%s granularity=%d capacity=%dGiB",
            mem_config.memory_type.value, self.mem_config.granularity,
            mem_config.capacity // (1024 ** 3))

    # ------------------------------------------------------------------
    # 实例元数据
    # ------------------------------------------------------------------

    @property
    def capacity_bytes(self) -> int:
        return self.mem_config.capacity

    # ------------------------------------------------------------------
    # 地址分配
    # ------------------------------------------------------------------

    def align_up(self, size: int) -> int:
        """将 *size* 向上对齐到 engine 的地址粒度。

        Returns:
            对齐后的大小（向上取整到粒度边界）。
        """
        step = self.mem_config.granularity
        return math.ceil(size / step) * step

    def get_tensor_addr(self, size: int) -> int:
        """为一个 tensor 分配对齐后的地址。

        本地地址计数器按对齐后的大小推进。
        如果分配会超出容量，抛出 OverflowError。

        Returns:
            该 tensor 的起始本地地址。
        """
        aligned_size = self.align_up(size)
        tensor_addr = self.global_addr
        self.global_addr += aligned_size
        if self.mem_config.capacity > 0 and self.global_addr > self.mem_config.capacity:
            raise OverflowError(
                f"Address overflow: global_addr {self.global_addr} exceeds "
                f"capacity {self.mem_config.capacity}"
            )
        return tensor_addr

    def reset_addr(self):
        """将本地地址计数器重置为零。"""
        self.global_addr = 0

    # ------------------------------------------------------------------
    # 同步批量路径
    # ------------------------------------------------------------------

    def issue_request(
        self,
        addr: List[int],
        size: List[int],
        req_type: List[MemoryRequestType],
    ) -> MemoryMetrics:
        """同步执行一批请求。

        三个列表必须等长。每个请求都以本实例为目标（无 DP 复制、
        无跨实例路由）。返回单次请求与累计指标。

        Raises:
            RuntimeError: 本实例上还有事件路径的在途传输。同步路径按独占设备
                计时，与均分中的传输不能共用同一个实例。
        """
        if self.has_active_transfers:
            raise RuntimeError(
                "issue_request cannot run while event transfers are in flight")
        if self.media_system is None:
            raise RuntimeError("No media_system configured.")
        n = len(addr)
        if len(size) != n or len(req_type) != n:
            raise ValueError("addr, size, req_type must have the same length")
        columns = compact_columns(addr, size, req_type)
        if columns is not None and isinstance(self.media_system, AnalyticMediaSystem):
            upper = max((max(run.bases) + columns.offset
                         + (run.count - 1) * run.stride + run.size for run in columns.runs), default=0)
            summary = columns.summarize([(0, upper)])[0]
            return self._issue_analytic_summary(summary)
        for i in range(n):
            if addr[i] < 0:
                raise ValueError(f"addr[{i}] must be >= 0")
            if size[i] <= 0:
                raise ValueError(f"size[{i}] must be > 0")
        if n == 0:
            return MemoryMetrics()
        if isinstance(self.media_system, AnalyticMediaSystem):
            total_media_metrics = self.media_system.handler_request_batch(size, req_type)
        else:
            mem_reqs = [
                MemoryRequest(addr[i], size[i], req_type[i], config=self.mem_config)
                for i in range(n)
            ]
            total_media_metrics = self.media_system.handler_mem_request(mem_reqs)
        simulated_bytes = sum(size)
        mem_metrics = MemoryMetrics(
            cycles=total_media_metrics.cycles,
            total_time=total_media_metrics.time,
            memory_reqs_num=n,
            bandwidth=total_media_metrics.bandwidth,
            iops=total_media_metrics.iops,
            iops_read=total_media_metrics.iops_read,
            iops_write=total_media_metrics.iops_write,
        )
        self.engine_metrics.update(mem_metrics, simulated_bytes)
        return mem_metrics

    def _issue_analytic_summary(self, summary: tuple[int, int, int, int]) -> MemoryMetrics:
        """消费池或本实例已完整校验的汇总，保留原始请求计数和累计字节。

        调用链：issue_request / MemoryPool → 本方法 → Analytic._record_batch。
        Args:
            summary: 字节数、读请求数、写请求数、总请求数。
        Returns:
            本实例此次调用的内存指标。
        """
        size, reads, writes, count = summary
        if not count:
            return MemoryMetrics()
        media = self.media_system._record_batch(size, reads, writes, count)
        metrics = MemoryMetrics(cycles=media.cycles, total_time=media.time,
                                memory_reqs_num=count, bandwidth=media.bandwidth,
                                iops=media.iops, iops_read=media.iops_read,
                                iops_write=media.iops_write)
        self.engine_metrics.update(metrics, size)
        return metrics

    def get_engine_metrics(self) -> MemoryEngineMetrics:
        """返回同步路径的累计指标。"""
        return self.engine_metrics

    def reset_engine_metrics(self):
        """重置同步路径的累计指标。"""
        self.engine_metrics = MemoryEngineMetrics()

    # ------------------------------------------------------------------
    # 事件路径（均分带宽）
    # ------------------------------------------------------------------

    @property
    def supports_event_transfers(self) -> bool:
        """后端是否提供事件路径的带宽资源；只有 Analytic 后端提供。"""
        return self.bandwidth_resource is not None

    @property
    def has_active_transfers(self) -> bool:
        """事件路径上是否还有未交付完的传输，按本实例当前的事件时钟计。"""
        return self.supports_event_transfers and self.bandwidth_resource.active_count > 0

    def _bandwidth(self) -> EqualShareBandwidth:
        """返回事件路径的带宽资源；后端不支持时明确报错。"""
        if self.bandwidth_resource is None:
            raise RuntimeError(
                "the event interface requires the Analytic backend, got "
                f"{self.media_system.config.media_type}")
        return self.bandwidth_resource

    def advance_transfer_clock(self, now: float) -> float:
        """把事件时钟推进到 now，途中介质交付完的传输在这里释放份额。

        调用链：MemoryPool._advance_clock → 本方法 → EqualShareBandwidth.advance。
        Args:
            now: 新的仿真时刻，单位秒。
        Returns:
            推进后的时钟，单位秒。
        Raises:
            ValueError: now 早于最近一次调用。
            RuntimeError: 时钟的浮点分辨率表示不了某个转折点之前的时长。
        """
        if self.bandwidth_resource is None:
            return now
        return self.bandwidth_resource.advance(now)

    def submit_transfer(self, transfer_id: str, size_bytes: int, now: float) -> None:
        """在事件路径上登记一条传输落在本实例上的字节，立即参与均分。

        调用链：MemoryPool.submit → 本方法 → EqualShareBandwidth.submit。
        Args:
            transfer_id: 传输的标识。
            size_bytes: 落在本实例上的字节数。
            now: 提交时刻，单位秒；时钟已经越过它时，到达时刻取推进后的时钟。
        Raises:
            RuntimeError: 后端不支持事件路径，或时钟的浮点分辨率表示不了某个转折点
                之前的时长。
            ValueError: 标识已登记或 now 早于最近一次调用。
        """
        self._bandwidth().submit(transfer_id, size_bytes, now)

    def check_transfer_completion(self, transfer_id: str, now: float) -> None:
        """把事件时钟推进到 now，检查一条传输是否已经交付完。

        调用链：MemoryPool.finish → 本方法 → EqualShareBandwidth.check_completion。
        这条传输的完成时刻与 now 相差不超过浮点舍入的余量时，时钟推进到那个完成时刻。
        Args:
            transfer_id: 传输的标识。
            now: 调用时刻，单位秒。
        Raises:
            KeyError: 标识没有登记。
            ValueError: 这条传输还有字节没有交付，或 now 早于最近一次调用。
            RuntimeError: 时钟的浮点分辨率表示不了某个转折点之前的时长。
        """
        self._bandwidth().check_completion(transfer_id, now)

    def finish_transfer(
        self, transfer_id: str, now: float
    ) -> Tuple[float, int, float, Tuple[ProgressSegment, ...], float]:
        """取走一条已经交付完的传输的结果。

        调用链：MemoryPool.finish → 本方法 → EqualShareBandwidth.finish。
        Args:
            transfer_id: 传输的标识。
            now: 调用时刻，单位秒，可以晚于介质的完成时刻；比它早时，相差不能超过
                浮点舍入的余量。
        Returns:
            到达时刻、总字节数、介质的完成时刻、自到达以来的完整进度表，以及因与
            其他在途传输平分带宽多出的时长（单位秒）。
        Raises:
            KeyError: 标识没有登记，或者结果已经被取走。
            ValueError: 这条传输还有字节没有交付，或 now 早于最近一次调用。
            RuntimeError: 时钟的浮点分辨率表示不了某个转折点之前的时长。
        """
        return self._bandwidth().finish(transfer_id, now)

    def transfer_progress(self, transfer_id: str) -> Tuple[ProgressSegment, ...]:
        """返回一条传输自到达以来的进度表，在途时包含到预测完成时刻的分段。

        调用链：MemoryPool.progress → 本方法 → EqualShareBandwidth.progress。
        Raises:
            KeyError: 标识没有登记。
        """
        return self._bandwidth().progress(transfer_id)

    def transfer_predictions(self) -> dict[str, Tuple[float, float, float]]:
        """返回本实例上全部已登记传输的剩余字节、交付完的时刻和因共享多出的时长。

        调用链：MemoryPool._predictions → 本方法 → EqualShareBandwidth.predictions。
        在途传输的完成时刻和多出的时长是按“它完成之前本实例上没有新提交”算出的预测值。
        Returns:
            传输标识到 (剩余字节数, 交付完的时刻, 因共享多出的时长) 的映射，
            单位 byte 和秒。
        Raises:
            RuntimeError: 后端不支持事件路径。
        """
        return self._bandwidth().predictions()
