"""事件路径的数据结构：在途传输的预测、各实例部分的进度和完成结果。

调用链：MemoryPool.submit / finish / progress → 本模块的数据类 → 调用方。
时间为仿真秒，字节为 byte，速率为 B/s。本模块只依赖标准库，
media 和 memory_pool 都可以直接导入。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class TransferPartPrediction:
    """一条在途传输在一个实例上的部分的预测。

    Attributes:
        instance_index: 这个实例在池里的序号。
        remaining_bytes: 给出预测的时刻这部分尚未交付的字节数，交付完后为 0。
        finish_time: 这部分交付完的时刻，单位秒。已交付完的部分记实际时刻；
            在途的部分是预测值，预测按“它完成之前同一实例上没有新提交”计算，
            新提交只会让它变晚。
    """

    instance_index: int
    remaining_bytes: float
    finish_time: float


@dataclass(frozen=True)
class TransferPrediction:
    """一条在途传输的预测。

    Attributes:
        transfer_id: 提交时由调用方给出的标识。
        arrival_time: 提交时刻，单位秒。
        size_bytes: 总字节数，是各实例上部分之和。
        remaining_bytes: 各部分尚未交付的字节数之和。
        finish_time: 整条传输的预测完成时刻，取各部分的较大者。
        standalone_time: 各部分各自独占所在实例的带宽时所需时长的最大值，单位秒。
        contention_delay: 因与其他在途传输平分带宽多出的时长，单位秒。各实例上的部分
            自到达以来按分段累加，每段是按份额计的时长减去独占带宽时的时长；已经过去
            的分段取实际值，之后的分段按没有新提交预测。没有与其他传输重叠时精确为 0。
            standalone_time 与它之和是这条传输的介质时长，与完成时刻的浮点舍入无关。
        parts: 各实例上部分的预测，按实例序号排列；已经交付完的部分也在其中。
    """

    transfer_id: str
    arrival_time: float
    size_bytes: int
    remaining_bytes: float
    finish_time: float
    standalone_time: float
    contention_delay: float
    parts: tuple[TransferPartPrediction, ...]


@dataclass(frozen=True)
class ProgressSegment:
    """一个实例部分的进度表的一段。

    Attributes:
        start_time: 本段起点的时刻，单位秒。
        end_time: 本段终点的时刻，单位秒。
        rate_bytes_per_s: 本段内的交付速率，单位 B/s。
        start_bytes: 本段起点上自到达以来累计交付的字节数，按本实例部分自己的字节计。
        end_bytes: 本段终点上累计交付的字节数，与 start_bytes 之差等于速率乘以本段时长；
            浮点累计误差记在最后一段，最后一段的 end_bytes 等于这一部分的总字节。
    """

    start_time: float
    end_time: float
    rate_bytes_per_s: float
    start_bytes: float
    end_bytes: float


@dataclass(frozen=True)
class TransferPart:
    """一条传输在一个实例上的部分及其进度表。

    Attributes:
        instance_index: 这个实例在池里的序号。
        size_bytes: 落在这个实例上的字节数。
        fragments: 实际提交的字节流里落在这一部分的片段，每项是
            （提交列表里的起点字节数，本部分里的起点字节数，字节数），按提交顺序排列，
            连续落在同一实例上的请求合并成一项。用紧凑请求列提交的传输没有片段，为空元组。
        segments: 这一部分的 ProgressSegment 序列。
    """

    instance_index: int
    size_bytes: int
    fragments: tuple[tuple[int, int, int], ...]
    segments: tuple[ProgressSegment, ...]


@dataclass(frozen=True)
class TransferResult:
    """finish 的返回值。

    Attributes:
        transfer_id: 已结清的传输标识。
        arrival_time: 提交时刻，单位秒。
        finish_time: 介质的完成时刻，单位秒，取各部分交付完时刻的较大者。
        size_bytes: 总字节数。
        standalone_time: 各部分各自独占所在实例的带宽时所需时长的最大值，单位秒。
        contention_delay: 因与其他在途传输平分带宽多出的时长，单位秒。各实例上的部分
            自到达以来按分段累加，每段是按份额计的时长减去独占带宽时的时长。
            没有与其他传输重叠时精确为 0。standalone_time 与它之和是这条传输的
            介质时长，与完成时刻的浮点舍入无关。
        parts: 各实例上的部分，按实例序号排列，带完整的进度表。
    """

    transfer_id: str
    arrival_time: float
    finish_time: float
    size_bytes: int
    standalone_time: float
    contention_delay: float
    parts: tuple[TransferPart, ...]
