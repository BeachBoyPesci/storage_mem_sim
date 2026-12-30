from dataclasses import asdict
import random

import pytest

from ..media.media_backend import MediaSystemBackend
from ..media.media_config import MediaConfig
from ..memory_engine import MemoryEngine, MemoryEngineConfig
from ..memory_pool.memory_pool import MemoryPool, MemoryPoolConfig
from ..memory_type import MemoryRequestType
from ..request_columns import MergedRequestColumns, RequestColumns, RequestRun


@pytest.mark.parametrize('instances', [1, 2, 3])
def test_compact_analytic_preserves_all_metrics_and_cross_window_fragments(instances):
    pools = [MemoryPool(MemoryPoolConfig(instance_count=instances,
             media_config=MediaConfig(capacity=3, bandwidth=75))) for _ in range(2)]
    randomizer = random.Random(29)
    boundary = 2**30
    for iteration in range(30):
        runs = []
        for component in range(4):
            size = randomizer.randrange(1, 2 * boundary)
            stride = randomizer.randrange(0, 200)
            count = randomizer.randrange(1, 20)
            base = randomizer.randrange(0, 3 * boundary - size - count * stride)
            runs.append(RequestRun((base, base + 1), stride, count, size,
                        MemoryRequestType.KREAD if component % 2 else MemoryRequestType.KWRITE))
        columns = RequestColumns(tuple(runs))
        compact = pools[0].issue_request(columns.addr, columns.size, columns.req_type)
        reference = pools[1].issue_request(list(columns.addr), list(columns.size), list(columns.req_type))
        assert asdict(compact) == asdict(reference), iteration
        for actual, expected in zip(pools[0].instances, pools[1].instances):
            assert asdict(actual.engine_metrics) == asdict(expected.engine_metrics)
            assert asdict(actual.media_system.system_metrics) == asdict(expected.media_system.system_metrics)


@pytest.mark.parametrize('offset', [-1, 2**31])
def test_invalid_compact_batch_is_rejected_before_any_instance_submission(offset):
    pool = MemoryPool(MemoryPoolConfig(instance_count=2,
         media_config=MediaConfig(capacity=2, bandwidth=50)))
    columns = RequestColumns((RequestRun((0,), 64, 4, 64),
                              RequestRun((offset,), 64, 1, 64)))
    with pytest.raises(ValueError):
        pool.issue_request(columns.addr, columns.size, columns.req_type)
    assert all(engine.engine_metrics.total_bytes == 0 for engine in pool.instances)


@pytest.mark.parametrize('backend', [MediaSystemBackend.ANALYTIC, MediaSystemBackend.RAMULATOR,
                                    MediaSystemBackend.MQSIM])
def test_real_backends_consume_original_order_boundaries_and_statistics(backend):
    def create():
        return MemoryEngine(MemoryEngineConfig(media_config=MediaConfig(
            media_type=backend, capacity=2, bandwidth=25, merge_contiguous=False)))
    engines = [create(), create()]
    columns = RequestColumns((RequestRun((3, 65539), 96, 16, 65),
                              RequestRun((4097,), 129, 4, 127, MemoryRequestType.KWRITE)))
    first = engines[0].issue_request(columns.addr, columns.size, columns.req_type)
    second = engines[1].issue_request(list(columns.addr), list(columns.size), list(columns.req_type))
    assert asdict(first) == asdict(second)
    assert first.memory_reqs_num == 36
    assert asdict(engines[0].engine_metrics) == asdict(engines[1].engine_metrics)
    assert asdict(engines[0].media_system.system_metrics) == asdict(engines[1].media_system.system_metrics)


@pytest.mark.parametrize('backend', [MediaSystemBackend.RAMULATOR, MediaSystemBackend.MQSIM])
def test_native_pool_keeps_fragment_order_across_instance_windows(backend):
    pools = [MemoryPool(MemoryPoolConfig(instance_count=2, media_config=MediaConfig(
        media_type=backend, capacity=2, merge_contiguous=False))) for _ in range(2)]
    boundary = 2**30
    columns = RequestColumns((RequestRun((boundary - 80, boundary + 256), 32, 6, 128),))
    compact = pools[0].issue_request(columns.addr, columns.size, columns.req_type)
    reference = pools[1].issue_request(list(columns.addr), list(columns.size), list(columns.req_type))
    assert asdict(compact) == asdict(reference)
    assert compact.memory_reqs_num == 15
    for actual, expected in zip(pools[0].instances, pools[1].instances):
        assert asdict(actual.engine_metrics) == asdict(expected.engine_metrics)
        assert asdict(actual.media_system.system_metrics) == asdict(expected.media_system.system_metrics)


_BOUNDARY = 2**30


def _windows(pool):
    return [(engine.global_base, engine.global_base + engine.capacity_bytes)
            for engine in pool.instances]


def _random_segments(randomizer, space):
    """生成一到四段，每段是一到两个区间；偏移在让全部请求落在 [0, space) 的范围内随机取。"""
    segments = []
    for _ in range(randomizer.randrange(1, 5)):
        runs = [RequestRun(tuple(randomizer.randrange(0, _BOUNDARY) for _ in range(2)),
                           randomizer.randrange(0, 200), randomizer.randrange(1, 20),
                           randomizer.randrange(1, 2 * _BOUNDARY),
                           randomizer.choice((MemoryRequestType.KREAD, MemoryRequestType.KWRITE)))
                for _ in range(randomizer.randrange(1, 3))]
        lowest = -min(min(run.bases) for run in runs)
        highest = min(space - max(run.bases) - (run.count - 1) * run.stride - run.size for run in runs)
        segments.append((RequestColumns(tuple(runs)), randomizer.randrange(lowest, highest)))
    return segments


@pytest.mark.parametrize('offset, expected', [
    (0, [64, 64]), (32, [32, 96]), (64, [0, 128]), (-96, [128, 0]),
    # 最后一个请求的结束地址恰好是容量，再多一个字节就越界
    (2**30 - 64, [0, 128]), (2**30 - 63, None), (-2**30 + 60, None)])
def test_summarize_with_offset_matches_shifted_requests(offset, expected):
    """offset 平移后的汇总等于平移后的请求列逐请求提交时各实例交付的字节。"""
    pool = MemoryPool(MemoryPoolConfig(instance_count=2, media_config=MediaConfig(capacity=2, bandwidth=50)))
    # 两个 64 字节的请求：[基准, 基准 + 64)、[基准 + 64, 基准 + 128)，基准在 1 GiB 边界前 96 字节。
    columns = RequestColumns((RequestRun((_BOUNDARY - 96,), 64, 2, 64),), offset=32)
    windows, capacity = _windows(pool), pool.total_capacity_bytes
    shifted = columns.shifted(offset)
    if expected is None:
        with pytest.raises(ValueError):
            columns.summarize(windows, capacity, offset=offset)
        with pytest.raises(ValueError):
            pool.issue_request(list(shifted.addr), list(shifted.size), list(shifted.req_type))
        assert [engine.engine_metrics.total_bytes for engine in pool.instances] == [0, 0]
        return
    summary = columns.summarize(windows, capacity, offset=offset)
    assert [part[0] for part in summary] == expected
    assert summary == shifted.summarize(windows, capacity)
    pool.issue_request(list(shifted.addr), list(shifted.size), list(shifted.req_type))
    assert [engine.engine_metrics.total_bytes for engine in pool.instances] == expected
    assert columns.offset == 32


def test_merged_columns_expand_segments_in_request_order():
    first = RequestColumns((RequestRun((0, 8), 16, 2, 4),), offset=3)
    second = RequestColumns((RequestRun((5,), 0, 1, 7, MemoryRequestType.KWRITE),))
    merged = MergedRequestColumns(((first, 10), (second, 1000), (first, 0)))
    assert (merged.length, merged.total_bytes) == (9, 39)
    assert list(merged.addr) == [13, 21, 29, 37, 1005, 3, 11, 19, 27]
    assert list(merged.size) == [4, 4, 4, 4, 7, 4, 4, 4, 4]
    assert list(merged.req_type) == ([MemoryRequestType.KREAD] * 4 + [MemoryRequestType.KWRITE]
                                     + [MemoryRequestType.KREAD] * 4)
    assert (merged.addr[-1], merged.size[-5], merged.req_type[4]) == (27, 7, MemoryRequestType.KWRITE)
    for column in (merged.addr, merged.size, merged.req_type):
        with pytest.raises(IndexError):
            column[9]
        with pytest.raises(IndexError):
            column[-10]


@pytest.mark.parametrize('instances', [1, 2, 3])
def test_merged_columns_match_per_request_submissions(instances):
    """合并请求列的汇总等于各段汇总之和，同步路径上与展开后的逐请求提交结果相同。"""
    config = MemoryPoolConfig(instance_count=instances, media_config=MediaConfig(capacity=4, bandwidth=75))
    compact, reference = (MemoryPool(config) for _ in range(2))
    randomizer = random.Random(41)
    windows, space = _windows(compact), compact.total_capacity_bytes
    for _ in range(30):
        segments = _random_segments(randomizer, space)
        merged = MergedRequestColumns(tuple(segments))
        summary = merged.summarize(windows, space)
        per_segment = [columns.summarize(windows, space, offset=offset) for columns, offset in segments]
        assert [tuple(sum(field) for field in zip(*parts)) for parts in zip(*per_segment)] == summary
        before = [engine.engine_metrics.total_bytes for engine in compact.instances]
        result = compact.issue_request(merged.addr, merged.size, merged.req_type)
        expanded = reference.issue_request(list(merged.addr), list(merged.size), list(merged.req_type))
        assert asdict(result) == asdict(expanded)
        # 各实例这一轮交付的字节等于汇总里这个窗口的字节
        assert [engine.engine_metrics.total_bytes - count for engine, count in zip(compact.instances, before)] == [
            part[0] for part in summary]
        for actual, expected in zip(compact.instances, reference.instances):
            assert asdict(actual.engine_metrics) == asdict(expected.engine_metrics)


def test_merged_columns_match_per_request_submissions_on_a_single_engine():
    """合并请求列提交给单个 MemoryEngine 时走 Analytic 紧凑分支：区间按请求顺序平移，指标与展开后逐请求提交相同。"""
    def create():
        return MemoryEngine(MemoryEngineConfig(media_config=MediaConfig(capacity=2, bandwidth=25)))
    compact, reference = create(), create()
    first = RequestColumns((RequestRun((0, 8), 16, 2, 4),
                            RequestRun((5,), 0, 1, 7, MemoryRequestType.KWRITE)), offset=3)
    second = RequestColumns((RequestRun((64, 100), 8, 3, 12),), offset=1024)
    merged = MergedRequestColumns(((first, 10), (second, 512), (first, 0)))
    assert merged.offset == 0
    assert [(run.bases, run.stride, run.count, run.size, run.req_type) for run in merged.runs] == [
        ((13, 21), 16, 2, 4, MemoryRequestType.KREAD),
        ((18,), 0, 1, 7, MemoryRequestType.KWRITE),
        ((1600, 1636), 8, 3, 12, MemoryRequestType.KREAD),
        ((3, 11), 16, 2, 4, MemoryRequestType.KREAD),
        ((8,), 0, 1, 7, MemoryRequestType.KWRITE)]
    result = compact.issue_request(merged.addr, merged.size, merged.req_type)
    expanded = reference.issue_request(list(merged.addr), list(merged.size), list(merged.req_type))
    assert asdict(result) == asdict(expanded)
    assert (result.memory_reqs_num, result.total_time) == (16, 118 / (25 * 1024 ** 3))
    assert asdict(compact.engine_metrics) == asdict(reference.engine_metrics)
    assert asdict(compact.media_system.system_metrics) == asdict(reference.media_system.system_metrics)
    randomizer = random.Random(43)
    for _ in range(30):
        merged = MergedRequestColumns(tuple(_random_segments(randomizer, 4 * 2**30)))
        before = compact.engine_metrics.total_bytes
        result = compact.issue_request(merged.addr, merged.size, merged.req_type)
        expanded = reference.issue_request(list(merged.addr), list(merged.size), list(merged.req_type))
        assert asdict(result) == asdict(expanded)
        assert compact.engine_metrics.total_bytes - before == merged.total_bytes
        assert asdict(compact.engine_metrics) == asdict(reference.engine_metrics)
        assert asdict(compact.media_system.system_metrics) == asdict(reference.media_system.system_metrics)


def test_invalid_merged_columns_are_rejected_by_a_single_engine():
    """单个 MemoryEngine 不限制地址上界；任一段的地址为负时整次提交被拒绝，Engine 和介质的累计指标都不变。"""
    def create():
        return MemoryEngine(MemoryEngineConfig(media_config=MediaConfig(capacity=1, bandwidth=25)))
    engine, untouched = create(), create()
    columns = RequestColumns((RequestRun((0, 64), 0, 2, 32),))
    for offset in (-64, -32):
        merged = MergedRequestColumns(((columns, 0), (columns, offset)))
        with pytest.raises(ValueError):
            engine.issue_request(merged.addr, merged.size, merged.req_type)
        assert asdict(engine.engine_metrics) == asdict(untouched.engine_metrics)
        assert asdict(engine.media_system.system_metrics) == asdict(untouched.media_system.system_metrics)
    engine.issue_request(columns.addr, columns.size, columns.req_type)
    assert (engine.engine_metrics.total_bytes, engine.engine_metrics.memory_reqs_num) == (128, 4)


@pytest.mark.parametrize('instances', [1, 2, 3])
def test_merged_transfer_delivers_expanded_bytes_in_each_window(instances):
    """事件路径上合并传输在各实例上交付的字节等于展开后的请求落在各窗口内的字节，时长与逐请求拆分相同。"""
    event, split = (MemoryPool(MemoryPoolConfig(instance_count=instances,
                                               media_config=MediaConfig(capacity=4, bandwidth=75)))
                    for _ in range(2))
    windows, randomizer = _windows(event), random.Random(47)
    for iteration in range(30):
        merged = MergedRequestColumns(tuple(_random_segments(randomizer, event.total_capacity_bytes)))
        addresses, sizes = list(merged.addr), list(merged.size)
        expected = [0] * instances
        for address, length in zip(addresses, sizes):
            for index, (lo, hi) in enumerate(windows):
                expected[index] += max(0, min(address + length, hi) - max(address, lo))
        now = 1000.0 * iteration
        prediction = event.submit(merged.addr, merged.size, merged.req_type, now=now, transfer_id='m')[-1]
        delivered = event.finish('m', now=prediction.finish_time)
        assert delivered.size_bytes == merged.total_bytes == sum(expected)
        assert [(part.instance_index, part.size_bytes) for part in delivered.parts] == [
            (index, count) for index, count in enumerate(expected) if count]
        separate = split.submit(addresses, sizes, list(merged.req_type), now=now, transfer_id='s')[-1]
        result = split.finish('s', now=separate.finish_time)
        assert (delivered.standalone_time, delivered.contention_delay) == (result.standalone_time, result.contention_delay)
        assert [(part.instance_index, part.size_bytes) for part in result.parts] == [
            (part.instance_index, part.size_bytes) for part in delivered.parts]


def test_invalid_merged_columns_are_rejected_before_submission():
    pool = MemoryPool(MemoryPoolConfig(instance_count=2, media_config=MediaConfig(capacity=2, bandwidth=50)))
    columns = RequestColumns((RequestRun((0,), 0, 4, 64),))
    for offset in (2**31 - 32, -(2**31)):
        merged = MergedRequestColumns(((columns, 0), (columns, offset)))
        with pytest.raises(ValueError):
            pool.submit(merged.addr, merged.size, merged.req_type, now=0, transfer_id='bad')
        with pytest.raises(ValueError):
            pool.issue_request(merged.addr, merged.size, merged.req_type)
    assert all(engine.engine_metrics.total_bytes == 0 for engine in pool.instances)
    assert pool.submit([0], [64], [MemoryRequestType.KREAD], now=0, transfer_id='ok')[0].transfer_id == 'ok'


def test_merged_columns_are_released_without_reference_cycles():
    """合并请求列与它的视图没有互相的强引用：关闭自动 GC 时，提交结束或被拒绝之后弱引用立即失效。"""
    import gc
    import weakref

    pool = MemoryPool(MemoryPoolConfig(media_config=MediaConfig(capacity=1, bandwidth=50)))
    columns = RequestColumns((RequestRun((0, 64), 0, 2, 32),))

    def submit(name, offset):
        merged = MergedRequestColumns(((columns, 0), (columns, offset)))
        try:
            pool.submit(merged.addr, merged.size, merged.req_type, now=0, transfer_id=name)
        except ValueError:
            pass
        else:
            pool.finish(name, now=1.0)
        return weakref.ref(merged)

    enabled = gc.isenabled()
    gc.disable()
    try:
        for name, offset in (('accepted', 128), ('rejected', 2**40), ('accepted', 128)):
            assert submit(name, offset)() is None
    finally:
        if enabled:
            gc.enable()
