"""Analytic 介质实例上的均分带宽资源。

一个介质实例对应一个 EqualShareBandwidth。在途传输立即开始并平分该实例的带宽；
一条传输交付完，它的份额立即释放，其余传输重新均分，这与调用方何时结清无关。
均分状态只保存在本类里，MemoryEngine 和 MemoryPool 通过
BaseMediaSystem.create_bandwidth_resource() 取得它，不判断后端类型。

调用链：MemoryPool.submit / finish / progress → MemoryEngine → 本类。
时间单位为秒，字节为 byte，带宽为 B/s。
"""

import logging

from ..transfer_metrics import ProgressSegment

logger = logging.getLogger(__name__)

# 剩余字节不超过“总字节 × 这个比例”时视为交付完，只用来容纳浮点累计误差。
_COMPLETION_EPS = 1e-12
# 结清时刻与完成时刻的相对余量。调用方按预测完成时刻安排事件，它与实际交付完的
# 时刻只差浮点舍入，所以余量与时刻的浮点精度相称，时刻为 0 时为 0。
_RELATIVE_SLACK = 1e-12


class _Transfer:
    """一条传输在本实例上的交付状态。"""

    __slots__ = ('size_bytes', 'arrival_time', 'remaining_bytes', 'delivered_bytes',
                 'finish_time', 'segments', 'contention_delay')

    def __init__(self, size_bytes: int, arrival_time: float):
        self.size_bytes = size_bytes
        self.arrival_time = arrival_time
        self.remaining_bytes = float(size_bytes)
        self.delivered_bytes = 0.0
        self.finish_time: float | None = None
        # 已经过去的分段，每项是 (起点时刻, 终点时刻, 速率)。
        self.segments: list[tuple[float, float, float]] = []
        # 各分段里按份额计的时长减去独占带宽时的时长，自到达以来累加。
        self.contention_delay = 0.0


def _slack(moment: float) -> float:
    return abs(moment) * _RELATIVE_SLACK


class EqualShareBandwidth:
    """单个 Analytic 介质实例上的均分状态。

    时钟只由 submit、finish 和 advance 推进，并且只增不减。推进时在每个转折点停下：
    剩余字节最少的在途传输交付完，份额立即释放，其余传输重新均分。交付完的传输
    留在这里，直到 finish 取走它的结果。
    """

    def __init__(self, bandwidth_bytes_per_sec: float):
        if bandwidth_bytes_per_sec <= 0:
            raise ValueError(f"bandwidth must be > 0, got {bandwidth_bytes_per_sec}")
        self.bandwidth_bytes_per_sec = float(bandwidth_bytes_per_sec)
        # 独占带宽时每个字节用的秒数。
        self._solo_seconds_per_byte = 1.0 / self.bandwidth_bytes_per_sec
        self._now = 0.0
        self._active: dict[str, _Transfer] = {}
        self._done: dict[str, _Transfer] = {}

    @property
    def active_count(self) -> int:
        """尚未交付完的传输数（按本实例当前时钟）。"""
        return len(self._active)

    def advance(self, now: float) -> float:
        """把时钟推进到 now，途中在每个转折点停下并结清交付完的传输。

        转折点不晚于 now 的传输才交付完，所以同一时刻陆续提交的传输全部登记之后
        才开始交付，它们平分这一时刻的带宽。剩余字节只剩浮点累计误差的传输在
        推进到的时刻交付完。

        Args:
            now: 新的仿真时刻，单位秒。
        Returns:
            推进后的时钟，单位秒。now 早于时钟、相差不超过余量时等于原时钟。
        Raises:
            ValueError: now 早于最近一次调用，相差超过了浮点舍入的余量。
            RuntimeError: 时钟的浮点分辨率表示不了某个转折点之前的时长。
        """
        if now < self._now - _slack(self._now):
            raise ValueError(f"now must not go backwards: last={self._now}, now={now}")
        now = max(now, self._now)
        # 每个转折点至少有一条传输交付完，循环最多执行在途传输数那么多次。
        while self._active:
            least = min(item.remaining_bytes for item in self._active.values())
            count = len(self._active)
            turning = self._now + least * count / self.bandwidth_bytes_per_sec
            if turning > now:
                break
            if turning <= self._now:
                raise RuntimeError(
                    f"clock resolution at {self._now} s cannot order the completion of "
                    f"{least} bytes at {self.bandwidth_bytes_per_sec / count} B/s")
            self._deliver(self.bandwidth_bytes_per_sec / count, turning, least)
            self._complete()
        # 没有到达转折点时交付到 now；交付之后剩余字节只剩浮点累计误差的传输也算交付完。
        if self._active and now > self._now:
            rate = self.bandwidth_bytes_per_sec / len(self._active)
            self._deliver(rate, now, rate * (now - self._now))
            self._complete()
        self._now = now
        return self._now

    def submit(self, transfer_id: str, size_bytes: int, now: float) -> None:
        """登记一条传输落在本实例上的字节，全部在途传输立即重新均分。

        Args:
            transfer_id: 传输的标识，已登记（在途或已完成未取走）的标识不能重复使用。
            size_bytes: 落在本实例上的字节数。
            now: 提交时刻，单位秒。时钟已经越过它时，到达时刻取推进后的时钟。
        Raises:
            ValueError: 标识已登记、字节数不是正数，或 now 早于最近一次调用。
            RuntimeError: 时钟的浮点分辨率表示不了某个转折点之前的时长。
        """
        if size_bytes <= 0:
            raise ValueError(f"size_bytes must be > 0, got {size_bytes}")
        if transfer_id in self._active or transfer_id in self._done:
            raise ValueError(f"transfer_id {transfer_id!r} is already registered")
        self.advance(now)
        self._active[transfer_id] = _Transfer(size_bytes, self._now)
        logger.debug("EqualShare submit %s: %d bytes at %.9f s, %d in flight",
                     transfer_id, size_bytes, self._now, len(self._active))

    def predictions(self) -> dict[str, tuple[float, float, float]]:
        """返回全部已登记传输的剩余字节、交付完的时刻和因共享多出的时长。

        已交付完尚未取走的传输取实际值；在途传输的完成时刻是预测值，按
        “它们完成之前本实例上没有新提交”计算：剩余字节升序逐条完成，每完成一条，
        其余传输的份额增加。预测与 advance 推进使用同一个算式，没有新提交时，
        实际的转折点与预测完成时刻只差浮点舍入。因共享多出的时长按分段累加，
        与完成时刻的浮点舍入无关，从未与其他传输重叠的传输精确为 0。

        Returns:
            传输标识到 (剩余字节数, 交付完的时刻, 因共享多出的时长) 的映射，
            单位 byte 和秒。
        """
        result = {transfer_id: (0.0, transfer.finish_time, transfer.contention_delay)
                  for transfer_id, transfer in self._done.items()}
        cursor, served, excess = self._now, 0.0, 0.0
        count = len(self._active)
        for index, (transfer_id, transfer) in enumerate(self._by_remaining()):
            step = transfer.remaining_bytes - served
            cursor += step * (count - index) / self.bandwidth_bytes_per_sec
            # 这一段里多出的时长计入其后完成的每一条传输。
            excess += step * (1.0 / (self.bandwidth_bytes_per_sec / (count - index))
                              - self._solo_seconds_per_byte)
            served = transfer.remaining_bytes
            result[transfer_id] = (transfer.remaining_bytes, cursor,
                                   transfer.contention_delay + excess)
        return result

    def check_completion(self, transfer_id: str, now: float) -> None:
        """把时钟推进到 now，检查一条传输是否已经交付完。

        这条传输按“没有新提交”算出的完成时刻与 now 相差不超过浮点舍入的余量时，
        时钟推进到那个完成时刻。

        Raises:
            KeyError: 标识没有登记。
            ValueError: 这条传输还有字节没有交付，或 now 早于最近一次调用。
            RuntimeError: 时钟的浮点分辨率表示不了某个转折点之前的时长。
        """
        self._settle(transfer_id, now)

    def finish(
        self, transfer_id: str, now: float
    ) -> tuple[float, int, float, tuple[ProgressSegment, ...], float]:
        """把时钟推进到 now，取走一条已经交付完的传输的结果。

        now 晚于交付完的时刻是正常的调用：请求的就绪时刻可以晚于介质完成时刻。
        now 比交付完的时刻早、相差不超过浮点舍入的余量时，时钟推进到交付完的时刻。

        Args:
            transfer_id: 传输的标识。
            now: 调用时刻，单位秒。
        Returns:
            到达时刻、总字节数、交付完的时刻、自到达以来的完整进度表，以及因共享
            多出的时长（单位秒，从未与其他传输重叠时为 0）。
        Raises:
            KeyError: 标识没有登记，或者它的结果已经被取走。
            ValueError: 这条传输还有字节没有交付，或 now 早于最近一次调用。
            RuntimeError: 时钟的浮点分辨率表示不了某个转折点之前的时长。
        """
        self._settle(transfer_id, now)
        transfer = self._done.pop(transfer_id)
        logger.debug("EqualShare finish %s at %.9f s, %d in flight",
                     transfer_id, self._now, len(self._active))
        return (transfer.arrival_time, transfer.size_bytes, transfer.finish_time,
                _progress_table(transfer.segments, transfer.size_bytes),
                transfer.contention_delay)

    def progress(self, transfer_id: str) -> tuple[ProgressSegment, ...]:
        """返回一条传输自到达以来的进度表。

        已经过去的分段取实际记录。之后的分段预测到完成：假定它完成之前本实例上
        没有新提交，剩余字节少的在途传输先完成，每完成一条，其余传输的份额增加。
        传输在途、或已交付完尚未取走时都可以调用。

        Args:
            transfer_id: 传输的标识。
        Returns:
            到预测完成时刻的分段，最后一段的终点是预测完成时刻，累计字节数等于总字节。
        Raises:
            KeyError: 标识没有登记。
        """
        transfer = self._done.get(transfer_id)
        if transfer is not None:
            return _progress_table(transfer.segments, transfer.size_bytes)
        transfer = self._active.get(transfer_id)
        if transfer is None:
            raise KeyError(f"transfer_id {transfer_id!r} is not registered")
        spans = list(transfer.segments)
        count = len(self._active)
        # 第 index 个完成的传输交付之前，本实例上还有 count - index 条在途。
        cursor, served = self._now, 0.0
        for index, (other_id, other) in enumerate(self._by_remaining()):
            step = other.remaining_bytes - served
            if step > 0:
                end = cursor + step * (count - index) / self.bandwidth_bytes_per_sec
                spans.append((cursor, end, self.bandwidth_bytes_per_sec / (count - index)))
                cursor = end
            served = other.remaining_bytes
            if other_id == transfer_id:
                break
        return _progress_table(spans, transfer.size_bytes)

    def _settle(self, transfer_id: str, now: float) -> None:
        """把时钟推进到 now；这条传输的完成时刻落在浮点舍入的余量内时，再推进到它的完成时刻。

        Raises:
            KeyError: 标识没有登记。
            ValueError: 这条传输还有字节没有交付，或 now 早于最近一次调用。
            RuntimeError: 时钟的浮点分辨率表示不了某个转折点之前的时长。
        """
        self.advance(now)
        # 时钟最多推进到这个界限；每轮推进至少让时钟前进一个浮点末位，循环会结束。
        limit = self._now + _slack(self._now)
        while transfer_id in self._active:
            finish_time = self.predictions()[transfer_id][1]
            if finish_time > limit:
                transfer = self._active[transfer_id]
                raise ValueError(
                    f"transfer {transfer_id!r} still has {transfer.remaining_bytes} of "
                    f"{transfer.size_bytes} bytes to deliver at t={self._now}; "
                    f"it finishes at {finish_time}")
            self.advance(finish_time)
        if transfer_id not in self._done:
            raise KeyError(f"transfer_id {transfer_id!r} is not registered")

    def _deliver(self, rate: float, until: float, amount: float) -> None:
        """全部在途传输以 rate 交付到时刻 until，每条交付 amount 字节。

        每条传输在这段里多出的时长是 amount 除以这段的速率、再减去它独占带宽时
        传送这些字节用的时长；没有与其他传输重叠时分段速率等于带宽，多出的时长为 0。
        """
        for transfer in self._active.values():
            transfer.remaining_bytes -= amount
            transfer.delivered_bytes += amount
            transfer.segments.append((self._now, until, rate))
            transfer.contention_delay += amount * (1.0 / rate - self._solo_seconds_per_byte)
        self._now = until

    def _complete(self) -> None:
        """把剩余字节已经交付完的在途传输移到已完成集合，份额随之释放。"""
        finished = [transfer_id for transfer_id, transfer in self._active.items()
                    if transfer.remaining_bytes <= max(1e-9, transfer.size_bytes * _COMPLETION_EPS)]
        for transfer_id in finished:
            transfer = self._active.pop(transfer_id)
            transfer.remaining_bytes = 0.0
            transfer.delivered_bytes = float(transfer.size_bytes)
            transfer.finish_time = self._now
            self._done[transfer_id] = transfer
            logger.debug("EqualShare complete %s at %.9f s, %d in flight",
                         transfer_id, self._now, len(self._active))

    def _by_remaining(self) -> list[tuple[str, _Transfer]]:
        """在途传输按剩余字节升序排列，剩余字节相同的传输同时完成。"""
        return sorted(self._active.items(), key=lambda item: item[1].remaining_bytes)


def _progress_table(
    spans: list[tuple[float, float, float]], total_bytes: int
) -> tuple[ProgressSegment, ...]:
    """把 (起点, 终点, 速率) 分段合并成进度表。

    相邻且速率相同的分段合并成一段；累计字节数由速率乘时长逐步累加得到，
    最后一段的终值写成总字节，以吸收浮点累计误差。
    """
    merged: list[list[float]] = []
    for start, end, rate in spans:
        if end <= start:
            continue
        if merged and merged[-1][2] == rate and merged[-1][1] == start:
            merged[-1][1] = end
        else:
            merged.append([start, end, rate])
    segments: list[ProgressSegment] = []
    delivered = 0.0
    for start, end, rate in merged:
        segment = ProgressSegment(start, end, rate, delivered, delivered + rate * (end - start))
        segments.append(segment)
        delivered = segment.end_bytes
    if segments:
        last = segments[-1]
        segments[-1] = ProgressSegment(
            last.start_time, last.end_time, last.rate_bytes_per_s,
            last.start_bytes, float(total_bytes))
    return tuple(segments)
