import dataclasses
import math

import pytest

from ..media import MediaConfig, MediaSystemBackend
from ..media.bandwidth import EqualShareBandwidth
from ..memory_pool import MemoryPool, MemoryPoolConfig
from ..memory_type import MemoryRequestType
from ..request_columns import RequestColumns, RequestRun

_GIB = 1024 ** 3
_READ = MemoryRequestType.KREAD
_WINDOW = _GIB
_TWO_ROWS = [(0, 0.02, 50 * _GIB, 0, _GIB), (0.02, 0.04, 100 * _GIB, _GIB, 3 * _GIB)]


def _pool(bandwidth_bytes_per_s, capacity_gib=4.0, instances=1,
          backend=MediaSystemBackend.ANALYTIC):
    return MemoryPool(MemoryPoolConfig(
        instance_count=instances,
        media_config=MediaConfig(media_type=backend, capacity=capacity_gib,
                                 bandwidth=bandwidth_bytes_per_s / _GIB)))


def _two_instances():
    """两个实例各 100 B/s 的池，容量 2 GiB，窗口边界在 1 GiB。"""
    return _pool(200.0, capacity_gib=2.0, instances=2)


def _submit(pool, transfer_id, now, *ranges):
    """提交一条传输，ranges 是 (地址, 字节数) 对；返回按标识索引的快照。"""
    predictions = pool.submit([addr for addr, _ in ranges], [size for _, size in ranges],
                              [_READ] * len(ranges), now=now, transfer_id=transfer_id)
    return {item.transfer_id: item for item in predictions}


def _assert_segments(segments, expected):
    """核对进度表，expected 每项是 (起点时刻, 终点时刻, 速率, 起点字节, 终点字节)。"""
    assert len(segments) == len(expected)
    for segment, row in zip(segments, expected):
        assert (segment.start_time, segment.end_time, segment.rate_bytes_per_s,
                segment.start_bytes, segment.end_bytes) == pytest.approx(row)


def _flat(rows):
    """把元组序列摊平成数值列表；pytest.approx 只对数值序列使用容差。"""
    return [value for row in rows for value in row]


def _check_table(part, arrival_time):
    segments = part.segments
    assert segments[0].start_time == pytest.approx(arrival_time)
    assert segments[0].start_bytes == 0
    assert segments[-1].end_bytes == part.size_bytes
    for earlier, later in zip(segments, segments[1:]):
        assert (later.start_time, later.start_bytes) == pytest.approx(
            (earlier.end_time, earlier.end_bytes))
    for segment in segments:
        assert segment.end_bytes - segment.start_bytes == pytest.approx(
            segment.rate_bytes_per_s * (segment.end_time - segment.start_time))


def _rate_at(result, moment):
    for segment in result.parts[0].segments:
        if segment.start_time <= moment < segment.end_time:
            return segment.rate_bytes_per_s
    return 0.0


class TestEqualShare:
    """带宽 100 GiB/s：1 GiB 独占带宽时需要 0.01 秒。"""

    def test_single_transfer(self):
        pool = _pool(100 * _GIB)
        prediction, = _submit(pool, 'a', 0, (0, _GIB)).values()
        assert (prediction.arrival_time, prediction.size_bytes, prediction.remaining_bytes) == (0, _GIB, _GIB)
        assert prediction.finish_time == pytest.approx(0.01)
        assert prediction.standalone_time == pytest.approx(0.01)
        assert prediction.contention_delay == 0
        assert _flat((part.instance_index, part.finish_time, part.remaining_bytes)
                     for part in prediction.parts) == pytest.approx([0, 0.01, _GIB])
        part, = pool.progress('a')
        assert (part.instance_index, part.size_bytes, part.fragments) == (0, _GIB, ((0, 0, _GIB),))
        _assert_segments(part.segments, [(0, 0.01, 100 * _GIB, 0, _GIB)])
        result = pool.finish('a', now=0.01)
        assert (result.finish_time, result.standalone_time, result.contention_delay) == pytest.approx(
            (0.01, 0.01, 0))
        _assert_segments(result.parts[0].segments, [(0, 0.01, 100 * _GIB, 0, _GIB)])

    def test_finish_at_predicted_time_within_rounding(self):
        # 事件时刻由另一个算式得出时，可以比预测完成时刻早一个浮点末位
        pool = _pool(100 * _GIB)
        prediction, = _submit(pool, 'a', 0, (0, 3 * _GIB)).values()
        early = math.nextafter(prediction.finish_time, 0.0)
        result = pool.finish('a', now=early)
        assert abs(result.finish_time - prediction.finish_time) < 1e-15
        # 池的时钟停在 a 的完成时刻，随后提交的传输从这里到达
        later, = _submit(pool, 'b', early, (3 * _GIB, _GIB)).values()
        assert later.arrival_time >= result.finish_time
        assert (later.arrival_time, later.finish_time) == pytest.approx(
            (prediction.finish_time, prediction.finish_time + _GIB / (100 * _GIB)))

    def test_finish_earlier_than_rounding_is_rejected(self):
        # 余量是时刻的 1e-12，在 1 秒附近是 1e-12 秒；早 1e-9 秒就是还没有交付完
        resource = EqualShareBandwidth(100.0)
        resource.submit('a', 100, 0.0)
        with pytest.raises(ValueError, match="bytes to deliver"):
            resource.finish('a', 1.0 - 1e-9)

    def test_completion_within_rounding_leaves_the_clock_there(self):
        # 转折点在 1 秒，调用时刻比它早一个浮点末位：a 在推进到的时刻交付完，
        # 时钟不早于它的完成时刻
        resource = EqualShareBandwidth(100.0)
        resource.submit('a', 100, 0.0)
        early = math.nextafter(1.0, 0.0)
        _, _, finish_time, segments, contention_delay = resource.finish('a', early)
        assert finish_time == pytest.approx(1.0, abs=1e-15)
        assert contention_delay == 0
        _assert_segments(segments, [(0, 1.0, 100, 0, 100)])
        # 再以较早的时刻调用，时钟不倒退
        assert resource.advance(early) >= finish_time

    def test_repeated_calls_within_rounding_keep_time_monotone(self):
        # a、b 各得 50 B/s：a 的 100 B 在 2 秒交付完，b 那时交付了 100 B
        resource = EqualShareBandwidth(100.0)
        resource.submit('a', 100, 0.0)
        resource.submit('b', 150, 0.0)
        early = math.nextafter(2.0, 0.0)
        # 推进到转折点前一个浮点末位，a 不算交付完
        assert resource.advance(early) == early
        assert set(resource.predictions()) == {'a', 'b'}
        a_finish = resource.finish('a', early)[2]
        assert a_finish == pytest.approx(2.0, abs=1e-15)
        resource.submit('c', 100, early)
        # b 还剩 50 B，与新到达的 c 均分：b 在 3 秒完成；c 那时交付了 50 B，
        # 再以 100 B/s 交付剩下的 50 B，在 3.5 秒完成
        predictions = resource.predictions()
        # b 以 50 B/s 交付了 150 B，多出 1.5 秒；c 以 50 B/s 交付了 50 B，多出 0.5 秒
        assert _flat(predictions[name] for name in ('b', 'c')) == pytest.approx(
            [50, 3.0, 1.5, 100, 3.5, 0.5])
        assert resource.advance(early) >= a_finish
        arrival, _, finish_time, segments, c_delay = resource.finish('c', 3.5)
        # c 的到达时刻不早于 a 的完成时刻
        assert arrival >= a_finish
        assert finish_time == pytest.approx(3.5)
        assert c_delay == pytest.approx(0.5)
        _assert_segments(segments, [(2.0, 3.0, 50, 0, 50), (3.0, 3.5, 100, 50, 100)])
        # b 在 a 完成前后都是 50 B/s，两段速率相同，合并成一段
        arrival, _, finish_time, segments, b_delay = resource.finish('b', 3.5)
        assert (arrival, finish_time) == pytest.approx((0, 3.0))
        assert b_delay == pytest.approx(1.5)
        _assert_segments(segments, [(0, 3.0, 50, 0, 150)])

    def test_small_transfers_submitted_together_share_the_bandwidth(self):
        # 100 B 在 100 GiB/s 下只要 3.7e-9 秒。四条陆续在 0 秒提交，先提交的不提前完成，
        # 四条各得 25 GiB/s，都在 4 × 100 B ÷ 带宽 秒完成
        resource = EqualShareBandwidth(100 * _GIB)
        for name in ('a', 'b', 'c', 'd'):
            resource.submit(name, 100, 0.0)
        alone = 100 / (100 * _GIB)
        assert _flat(resource.predictions()[name] for name in ('a', 'b', 'c', 'd')) == \
            pytest.approx([100, 4 * alone, 3 * alone] * 4)
        for name in ('a', 'b', 'c', 'd'):
            arrival, size, finish_time, segments, contention_delay = resource.finish(name, 4 * alone)
            assert (arrival, size) == (0.0, 100)
            assert finish_time == pytest.approx(4 * alone)
            assert contention_delay == pytest.approx(3 * alone)
            _assert_segments(segments, [(0, 4 * alone, 25 * _GIB, 0, 100)])

    def test_clock_cannot_order_a_completion_shorter_than_its_resolution(self):
        # 1 字节在 100 GiB/s 下需要 1e-11 秒，时钟在 1e6 秒处分辨不出这么长的时长
        resource = EqualShareBandwidth(100 * _GIB)
        resource.advance(1e6)
        resource.submit('a', 1, 1e6)
        with pytest.raises(RuntimeError, match="resolution"):
            resource.advance(1e6)

    def test_two_equal_transfers(self):
        pool = _pool(100 * _GIB)
        _submit(pool, 'a', 0, (0, _GIB))
        predictions = _submit(pool, 'b', 0, (_GIB, _GIB))
        # 两条各得一半带宽，都在 2 × 1 GiB ÷ 100 GiB/s = 0.02 秒完成
        assert [item.finish_time for item in predictions.values()] == pytest.approx([0.02, 0.02])
        assert [item.contention_delay for item in predictions.values()] == pytest.approx([0.01, 0.01])
        first = pool.finish('a', now=0.02)
        second = pool.finish('b', now=0.02)
        assert second.finish_time == pytest.approx(2 * _GIB / (100 * _GIB))
        assert first.finish_time == pytest.approx(second.finish_time)
        _assert_segments(first.parts[0].segments, [(0, 0.02, 50 * _GIB, 0, _GIB)])

    def test_two_unequal_transfers(self):
        pool = _pool(100 * _GIB, capacity_gib=8.0)
        _submit(pool, 'small', 0, (0, _GIB))
        predictions = _submit(pool, 'large', 0, (2 * _GIB, 3 * _GIB))
        # 各得带宽的一半：1 GiB 在 2 GiB ÷ 带宽 = 0.02 秒交付完，份额释放后
        # 大的那条以全部带宽交付剩下的 2 GiB，在 4 GiB ÷ 带宽 = 0.04 秒完成
        assert predictions['small'].finish_time == pytest.approx(0.02)
        assert predictions['large'].finish_time == pytest.approx(0.04)
        assert _flat((part.instance_index, part.remaining_bytes, part.finish_time)
                     for part in predictions['large'].parts) == pytest.approx([0, 3 * _GIB, 0.04])
        small = pool.finish('small', now=0.02)
        large = pool.finish('large', now=0.04)
        assert (small.finish_time, large.finish_time) == pytest.approx((0.02, 0.04))
        assert (small.standalone_time, large.standalone_time) == pytest.approx((0.01, 0.03))
        assert (small.contention_delay, large.contention_delay) == pytest.approx((0.01, 0.01))
        _assert_segments(large.parts[0].segments, _TWO_ROWS)

    def test_progress_matches_step_by_step_advance(self):
        pool = _pool(100 * _GIB, capacity_gib=8.0)
        _submit(pool, 'small', 0, (0, _GIB))
        _submit(pool, 'large', 0, (2 * _GIB, 3 * _GIB))
        # 时钟在 0.01 秒：已经过去的分段是 (0, 0.01) 上的一半带宽，预测的分段是
        # (0.01, 0.02) 上的一半带宽和 (0.02, 0.04) 上的全部带宽，前两段速率相同
        pool.get_engine(0).advance_transfer_clock(0.01)
        part, = pool.progress('large')
        _assert_segments(part.segments, _TWO_ROWS)
        # 每次推进 0.005 秒，逐步推进到 0.04 秒，已过去的分段与上面的进度表相同
        stepped = EqualShareBandwidth(100 * _GIB)
        stepped.submit('small', _GIB, 0)
        stepped.submit('large', 3 * _GIB, 0)
        for step in range(1, 9):
            stepped.advance(step * 0.005)
        finish_time, segments = stepped.finish('large', 0.04)[2:4]
        assert finish_time == pytest.approx(0.04)
        _assert_segments(segments, _TWO_ROWS)
        pool.finish('small', now=0.02)
        _assert_segments(pool.finish('large', now=0.04).parts[0].segments, _TWO_ROWS)

    def test_late_arrival_splits_earlier_transfer(self):
        pool = _pool(100 * _GIB, capacity_gib=8.0)
        _submit(pool, 'early', 0, (0, 3 * _GIB))
        predictions = _submit(pool, 'late', 0.01, (3 * _GIB, _GIB))
        # 先到的那条已经交付 1 GiB、还剩 2 GiB，后到的 1 GiB 与它均分：后到的在
        # 0.01 + 2 × 1 GiB ÷ 带宽 = 0.03 秒完成，先到的再以全部带宽交付 1 GiB，在 0.04 秒完成
        assert predictions['late'].finish_time == pytest.approx(0.03)
        assert predictions['early'].finish_time == pytest.approx(0.04)
        assert [predictions[name].contention_delay for name in ('early', 'late')] == pytest.approx(
            [0.01, 0.01])
        part, = pool.progress('early')
        _assert_segments(part.segments, [
            (0, 0.01, 100 * _GIB, 0, _GIB),
            (0.01, 0.03, 50 * _GIB, _GIB, 2 * _GIB),
            (0.03, 0.04, 100 * _GIB, 2 * _GIB, 3 * _GIB)])
        late = pool.finish('late', now=0.03)
        early = pool.finish('early', now=0.04)
        assert (late.arrival_time, late.finish_time, early.finish_time) == pytest.approx(
            (0.01, 0.03, 0.04))
        _assert_segments(late.parts[0].segments, [(0.01, 0.03, 50 * _GIB, 0, _GIB)])
        # 没有新提交时，提交时预测的多出时长就是最终的值
        assert [predictions[name].contention_delay for name in ('early', 'late')] == [
            early.contention_delay, late.contention_delay]


class TestMediaDuration:
    """介质时长是独占时长与因共享多出的时长之和，不随完成时刻的浮点舍入变化。"""

    def test_unshared_transfer_matches_sync_duration_bit_for_bit(self):
        # 到达时刻和字节数取自一次实际的 L3 读取，带宽是配置的 20 GB/s。完成时刻由
        # 时钟相加得到，它与到达时刻相减会带出 1e-17 秒量级的舍入误差，介质时长
        # 不这样计算。
        pool = _pool(20e9)
        bandwidth = pool.get_engine(0).bandwidth_resource.bandwidth_bytes_per_sec
        size, arrival = 35_503_680, 70.123456789
        assert (arrival + size / bandwidth) - arrival != size / bandwidth
        prediction, = _submit(pool, 'a', arrival, (0, size)).values()
        assert prediction.contention_delay == 0
        assert prediction.standalone_time + prediction.contention_delay == size / bandwidth
        result = pool.finish('a', now=prediction.finish_time)
        assert result.contention_delay == 0
        assert result.standalone_time + result.contention_delay == size / bandwidth
        # 同样的字节走同步路径，时长逐位相同
        assert pool.issue_request([size], [size], [_READ]).total_time == result.standalone_time

    def test_unshared_transfer_across_instances_matches_sync_duration(self):
        # 跨过窗口边界的传输在每个实例上各有一个部分，各部分都没有与其他传输重叠
        pool = _two_instances()
        prediction, = _submit(pool, 'a', 1e6 + 0.5, (_WINDOW - 100, 300)).values()
        assert prediction.contention_delay == 0
        result = pool.finish('a', now=prediction.finish_time)
        assert [(part.size_bytes, part.segments[-1].end_time - part.segments[0].start_time)
                for part in result.parts] == pytest.approx([(100, 1.0), (200, 2.0)])
        assert result.contention_delay == 0
        assert result.standalone_time + result.contention_delay == 2.0
        assert pool.issue_request([_WINDOW - 100], [300], [_READ]).total_time == result.standalone_time

    def test_shared_transfer_duration_counts_only_the_shared_segments(self):
        # 先到的 150 B 在 0～1 秒独占带宽，交付了 100 B；后到的 100 B 在 1 秒到达，
        # 两者平分：先到的剩下的 50 B 用了 1 秒，独占时只要 0.5 秒，多出 0.5 秒
        resource = EqualShareBandwidth(100.0)
        resource.submit('a', 150, 0.0)
        resource.submit('b', 100, 1.0)
        prediction = resource.predictions()['a']
        assert (prediction[1], prediction[2]) == pytest.approx((2.0, 0.5))
        _, size, finish_time, _, contention_delay = resource.finish('a', 2.0)
        assert (size, finish_time) == (150, pytest.approx(2.0))
        assert size / resource.bandwidth_bytes_per_sec + contention_delay == pytest.approx(2.0)


class TestShareReleasedAtMediaCompletion:
    """带宽 100 B/s：100 B 独占带宽时需要 1 秒。"""

    def test_settled_after_media_completion(self):
        pool = _pool(100.0, capacity_gib=1.0)
        _submit(pool, 'A', 0, (0, 100))
        predictions = _submit(pool, 'C', 5, (1000, 100))
        # A 在 1 秒交付完，C 在 5 秒到达时独占带宽，在 6 秒完成
        assert predictions['C'].finish_time == pytest.approx(6)
        settled = pool.finish('A', now=10)
        assert (settled.arrival_time, settled.finish_time, settled.standalone_time,
                settled.contention_delay) == pytest.approx((0, 1, 1, 0))
        _assert_segments(settled.parts[0].segments, [(0, 1, 100, 0, 100)])
        assert pool.finish('C', now=10).finish_time == pytest.approx(6)

    def test_unsettled_transfer_keeps_its_record(self):
        pool = _pool(100.0, capacity_gib=1.0)
        _submit(pool, 'A', 0, (0, 100))
        predictions = _submit(pool, 'C', 5, (1000, 100))
        # A 没有结清，但它已经在 1 秒交付完，C 不与它分摊带宽
        assert (predictions['A'].remaining_bytes, predictions['A'].finish_time) == pytest.approx(
            (0, 1))
        assert predictions['C'].finish_time == pytest.approx(6)
        assert pool.finish('C', now=6).finish_time == pytest.approx(6)
        part, = pool.progress('A')
        _assert_segments(part.segments, [(0, 1, 100, 0, 100)])


class TestMultipleInstances:
    """池的总带宽平分给两个实例。"""

    def test_part_completion_releases_share_on_that_instance(self):
        pool = _two_instances()
        predictions = _submit(pool, 'X', 0, (0, 100), (_WINDOW, 300))
        # X 在实例 0 上的 100 B 在 1 秒交付完，在实例 1 上的 300 B 在 3 秒
        assert _flat((part.instance_index, part.finish_time)
                     for part in predictions['X'].parts) == pytest.approx([0, 1, 1, 3])
        predictions = _submit(pool, 'Y', 2, (500, 100))
        # 实例 0 上 X 的份额已经释放，Y 独占带宽，在 2 + 1 = 3 秒完成
        assert (predictions['Y'].finish_time, predictions['X'].finish_time) == pytest.approx((3, 3))
        assert pool.finish('X', now=3).finish_time == pytest.approx(3)
        assert pool.finish('Y', now=3).finish_time == pytest.approx(3)

    def test_part_prediction_changes_while_pool_prediction_stays(self):
        pool = _two_instances()
        _submit(pool, 'X', 0, (0, 100), (_WINDOW, 100))
        for index in range(9):
            predictions = _submit(pool, f'n{index}', 0, (_WINDOW + 100 * (index + 1), 100))
        # 实例 0 上只有 X：1 秒完成。实例 1 上 10 条各 100 B 均分 100 B/s：10 秒完成
        assert _flat((part.instance_index, part.finish_time)
                     for part in predictions['X'].parts) == pytest.approx([0, 1, 1, 10])
        predictions = _submit(pool, 'Z', 0, (500, 100))
        # 实例 0 上 X 与 Z 均分，X 的这一部分推迟到 2 秒完成；整条传输仍由实例 1 决定
        assert _flat((part.instance_index, part.finish_time)
                     for part in predictions['X'].parts) == pytest.approx([0, 2, 1, 10])
        assert (predictions['X'].finish_time, predictions['Z'].finish_time) == pytest.approx((10, 2))

    def test_progress_maps_submitted_bytes_to_parts(self):
        # 100 GiB/s 平分给两个实例，各 50 GiB/s；容量 4 GiB，窗口边界在 2 GiB
        pool = _pool(100 * _GIB, capacity_gib=4.0, instances=2)
        mib = 1024 ** 2
        share = 50 * _GIB
        # 第二个请求 [2 GiB - 100 MiB, 2 GiB + 200 MiB) 跨过窗口边界：
        # 前 100 MiB 在实例 0，后 200 MiB 在实例 1
        _submit(pool, 'X', 0, (0, 100 * mib), (2 * _GIB - 100 * mib, 300 * mib), (200 * mib, 50 * mib))
        parts = pool.progress('X')
        # 第一个请求与第二个请求在提交列表里相邻，又都落在实例 0 上，合并成一项
        assert [(part.instance_index, part.size_bytes) for part in parts] == [
            (0, 250 * mib), (1, 200 * mib)]
        assert [part.fragments for part in parts] == [
            ((0, 0, 200 * mib), (400 * mib, 200 * mib, 50 * mib)), ((200 * mib, 0, 200 * mib),)]
        result = pool.finish('X', now=0.01)
        # 实例 0 上的 250 MiB 在 250 MiB ÷ 50 GiB/s 秒交付完，实例 1 上的 200 MiB 更早
        assert (result.size_bytes, result.finish_time) == pytest.approx((450 * mib, 250 * mib / share))
        assert [(part.instance_index, part.size_bytes, part.fragments) for part in result.parts] == [
            (0, 250 * mib, ((0, 0, 200 * mib), (400 * mib, 200 * mib, 50 * mib))),
            (1, 200 * mib, ((200 * mib, 0, 200 * mib),))]
        assert _flat((part.segments[-1].end_time, part.segments[-1].end_bytes)
                     for part in result.parts) == pytest.approx(
            [250 * mib / share, 250 * mib, 200 * mib / share, 200 * mib])
        # 不同实例上的传输互不影响：P、Q 各自独占所在实例的 50 GiB/s
        _submit(pool, 'P', 0.01, (500 * mib, 100 * mib))
        predictions = _submit(pool, 'Q', 0.01, (2 * _GIB + 500 * mib, 100 * mib))
        assert [predictions[name].finish_time for name in ('P', 'Q')] == pytest.approx(
            [0.01 + 100 * mib / share] * 2)
        assert [predictions[name].contention_delay for name in ('P', 'Q')] == [0, 0]

    def test_parts_are_sorted_by_instance_index(self):
        # 提交列表里实例 1 上的请求在前，实例 0 上的在后
        pool = _two_instances()
        prediction = _submit(pool, 'X', 0, (_WINDOW, 100), (0, 300))['X']
        assert [(part.instance_index, part.remaining_bytes) for part in prediction.parts] == [
            (0, 300), (1, 100)]
        expected = [(0, 300, ((100, 0, 300),)), (1, 100, ((0, 0, 100),))]
        assert [(part.instance_index, part.size_bytes, part.fragments)
                for part in pool.progress('X')] == expected
        result = pool.finish('X', now=3)
        assert [(part.instance_index, part.size_bytes, part.fragments)
                for part in result.parts] == expected

    def test_pool_clock_is_shared_when_a_part_completes_within_rounding(self):
        # X 在实例 0 上 100 B，1 秒交付完；Y 在实例 1 上 300 B，独占带宽
        pool = _two_instances()
        _submit(pool, 'X', 0, (0, 100))
        _submit(pool, 'Y', 0, (_WINDOW, 300))
        early = math.nextafter(1.0, 0.0)
        settled = pool.finish('X', now=early)
        assert settled.finish_time == pytest.approx(1.0, abs=1e-15)
        # 两个实例的时钟都在 X 的完成时刻附近，Y 那时已经交付 100 B
        predictions = _submit(pool, 'Z', early, (_WINDOW + 500, 100))
        assert predictions['Z'].arrival_time >= settled.finish_time
        assert predictions['Z'].arrival_time == pytest.approx(1.0, abs=1e-15)
        # Y 还剩 200 B，与新到达的 Z 均分：Z 在 3 秒完成，Y 在 4 秒完成
        assert (predictions['Z'].finish_time, predictions['Y'].finish_time) == pytest.approx((3, 4))
        z = pool.finish('Z', now=3)
        y = pool.finish('Y', now=4)
        assert (z.arrival_time, z.finish_time) == pytest.approx((1.0, 3.0))
        _assert_segments(z.parts[0].segments, [(1.0, 3.0, 50, 0, 100)])
        _assert_segments(y.parts[0].segments, [
            (0, 1.0, 100, 0, 100), (1.0, 3.0, 50, 100, 200), (3.0, 4.0, 100, 200, 300)])

    def test_small_unequal_transfers_complete_in_turn(self):
        # 100 GiB/s，100 B 需要 3.7e-9 秒。四条在 0 秒陆续提交，各得 25 GiB/s：
        # a 在 400 B ÷ 带宽 完成；之后三条各得三分之一，b 还剩 100 B，在 700 B ÷ 带宽 完成；
        # 之后两条均分，c 在 900 B ÷ 带宽 完成；d 最后独占，在 1000 B ÷ 带宽 完成
        pool = _pool(100 * _GIB)
        bw = 100 * _GIB
        for index, (name, size) in enumerate(zip('abcd', (100, 200, 300, 400))):
            predictions = _submit(pool, name, 0, (index * 512, size))
        assert [predictions[name].arrival_time for name in 'abcd'] == [0, 0, 0, 0]
        assert [predictions[name].finish_time for name in 'abcd'] == pytest.approx(
            [400 / bw, 700 / bw, 900 / bw, 1000 / bw])
        # 时钟推进到一半，a 已经交付 50 B，它的完成时刻不变
        pool.get_engine(0).advance_transfer_clock(200 / bw)
        part, = pool.progress('a')
        _assert_segments(part.segments, [(0, 400 / bw, bw / 4, 0, 100)])
        # 按各自的预测完成时刻结清，实际完成时刻与预测相同
        for name in 'abcd':
            result = pool.finish(name, now=predictions[name].finish_time)
            assert (result.arrival_time, result.finish_time) == (
                0, predictions[name].finish_time)
        assert pool.get_engine(0).advance_transfer_clock(2000 / bw) == 2000 / bw


class TestValidation:
    def test_finish_before_delivery(self):
        pool = _pool(100 * _GIB)
        _submit(pool, 'a', 0, (0, _GIB))
        with pytest.raises(ValueError, match="bytes to deliver"):
            pool.finish('a', now=0.005)

    def test_submit_before_latest_call(self):
        pool = _pool(100 * _GIB)
        _submit(pool, 'a', 5, (0, _GIB))
        with pytest.raises(ValueError, match="backwards"):
            _submit(pool, 'b', 4, (2 * _GIB, _GIB))
        with pytest.raises(ValueError, match="backwards"):
            pool.finish('a', now=4)
        # 被拒绝的提交没有登记传输
        predictions = pool.submit([2 * _GIB], [_GIB], [_READ], now=5, transfer_id='b')
        assert [item.transfer_id for item in predictions] == ['a', 'b']

    def test_duplicate_transfer_id(self):
        pool = _pool(100 * _GIB)
        _submit(pool, 'a', 0, (0, _GIB))
        with pytest.raises(ValueError, match="already registered"):
            _submit(pool, 'a', 0, (2 * _GIB, _GIB))
        # 已经交付完、尚未结清的标识同样不能重复使用
        settled_later = _pool(100 * _GIB, capacity_gib=2.0)
        _submit(settled_later, 'a', 0, (0, _GIB))
        with pytest.raises(ValueError, match="already registered"):
            _submit(settled_later, 'a', 0.02, (_GIB, _GIB))

    @pytest.mark.parametrize('addr, size', [
        ([0], [100, 100]),
        ([-1], [100]),
        ([0], [0]),
        ([7 * _GIB], [_GIB]),
        ([], []),
    ])
    def test_invalid_lists(self, addr, size):
        pool = _pool(100 * _GIB)
        with pytest.raises(ValueError):
            pool.submit(addr, size, [_READ] * len(size), now=0, transfer_id='bad')
        # 被拒绝的提交没有登记传输，时钟也没有推进
        predictions = _submit(pool, 'ok', 0, (0, _GIB))
        assert [item.transfer_id for item in predictions.values()] == ['ok']

    def test_unregistered_transfer(self):
        pool = _pool(100 * _GIB)
        with pytest.raises(KeyError):
            pool.finish('missing', now=0)
        with pytest.raises(KeyError):
            pool.progress('missing')

    def test_compact_columns_have_no_progress_table(self):
        pool = _pool(100 * _GIB)
        columns = RequestColumns((RequestRun((0,), 1024, 4, 256),))
        prediction, = pool.submit(columns.addr, columns.size, columns.req_type,
                                  now=0, transfer_id='compact')
        assert prediction.size_bytes == 1024
        with pytest.raises(ValueError, match="compact"):
            pool.progress('compact')
        result = pool.finish('compact', now=1024 / (100 * _GIB))
        assert (result.size_bytes, result.parts[0].fragments) == (1024, ())


class TestBackend:
    @pytest.mark.parametrize('backend', [MediaSystemBackend.RAMULATOR, MediaSystemBackend.MQSIM])
    def test_native_backend_rejects_event_path(self, backend):
        pool = _pool(100 * _GIB, backend=backend)
        with pytest.raises(RuntimeError, match="Analytic"):
            _submit(pool, 'a', 0, (0, _GIB))


class TestSyncPath:
    def test_issue_request_is_blocked_while_transfers_are_in_flight(self):
        pool = _pool(100 * _GIB, capacity_gib=2.0)
        assert pool.issue_request([0], [_GIB], [_READ]).total_time == pytest.approx(0.01)
        _submit(pool, 'a', 0, (0, _GIB))
        with pytest.raises(RuntimeError, match="in flight"):
            pool.issue_request([_GIB], [_GIB], [_READ])
        pool.finish('a', now=0.01)
        assert pool.issue_request([_GIB], [_GIB], [_READ]).total_time == pytest.approx(0.01)
        assert pool.get_engine(0).engine_metrics.total_bytes == 2 * _GIB

    def test_event_path_leaves_sync_metrics_unchanged(self):
        pool = _pool(100 * _GIB, capacity_gib=2.0)
        pool.issue_request([0], [_GIB], [_READ])
        engine = pool.get_engine(0)
        engine_metrics = dataclasses.asdict(engine.engine_metrics)
        system_metrics = dataclasses.asdict(engine.media_system.system_metrics)
        _submit(pool, 'a', 0, (0, _GIB))
        pool.progress('a')
        pool.finish('a', now=0.01)
        assert dataclasses.asdict(engine.engine_metrics) == engine_metrics
        assert dataclasses.asdict(engine.media_system.system_metrics) == system_metrics


class TestInvariants:
    """带宽 100 GiB/s：1 GiB 独占带宽时需要 0.01 秒，下面记作 T。"""

    def test_shares_sum_to_bandwidth_and_bytes_are_conserved(self):
        pool = _pool(100 * _GIB, capacity_gib=16.0)
        step = _GIB / (100 * _GIB)
        sizes = {'a': 5 * _GIB, 'b': 2 * _GIB, 'c': _GIB, 'd': _GIB}
        snapshots = [
            _submit(pool, 'a', 0, (0, sizes['a'])),
            _submit(pool, 'b', step, (6 * _GIB, sizes['b'])),
            _submit(pool, 'c', 2 * step, (9 * _GIB, sizes['c'])),
            _submit(pool, 'd', 2 * step, (11 * _GIB, sizes['d'])),
        ]
        # 手算各次快照的预测完成时刻，单位 T。
        # 0～1T：a 独占，交付 1 GiB；1T～2T：a、b 均分，各交付 0.5 GiB；
        # 2T 起四条均分，各 0.25 GiB/s：c、d 还剩 1 GiB，在 6T 完成；
        # b 那时还剩 0.5 GiB，以 0.5 GiB/s 在 7T 完成；a 那时还剩 2 GiB，在 9T 完成。
        expected = {'a': [5, 7, 8, 9], 'b': [5, 6, 7], 'c': [5, 6], 'd': [6]}
        for name, finishes in expected.items():
            observed = [snapshot[name].finish_time / step
                        for snapshot in snapshots if name in snapshot]
            assert observed == pytest.approx(finishes)
            assert all(later >= earlier for earlier, later in zip(observed, observed[1:]))
        results = {name: pool.finish(name, now=9 * step) for name in sizes}
        for name, finish in (('a', 9), ('b', 7), ('c', 6), ('d', 6)):
            # 2T 之后没有新提交，实际完成时刻等于最后一次预测
            assert results[name].finish_time == pytest.approx(finish * step)
            assert results[name].size_bytes == sizes[name]
            _check_table(results[name].parts[0], results[name].arrival_time)
        # 任意时刻各在途传输的份额之和等于带宽
        for tick in range(36):
            moment = (tick + 0.5) * 0.25 * step
            assert sum(_rate_at(results[name], moment) for name in sizes) == pytest.approx(100 * _GIB)


class TestSingleInstanceAddresses:
    """单实例的池用地址列表提交：结果与逐请求拆分相同，非法输入的报错也相同。"""

    @pytest.mark.parametrize('ranges', [
        [(0, 100)],
        [(0, 100), (512, 300), (4096, 7)],
        # 提交列表里乱序，第一个请求的结束地址恰好是两个实例的池的窗口边界
        [(_WINDOW - 100, 100), (0, 300), (1024, 7)],
    ])
    def test_parts_equal_those_of_the_general_split(self, ranges):
        # 两个实例的池走逐请求拆分。请求全部落在第一个窗口里时，各请求的片段在
        # 提交列表里首尾相接，合并成一项；单实例的池给出的是同一个结果
        total = sum(size for _, size in ranges)
        expected = [(0, total, ((0, 0, total),))]
        general = _pool(100 * _GIB, capacity_gib=2.0, instances=2)
        _submit(general, 'X', 0, *ranges)
        assert [(part.instance_index, part.size_bytes, part.fragments)
                for part in general.progress('X')] == expected
        pool = _pool(100 * _GIB)
        _submit(pool, 'X', 0, *ranges)
        assert [(part.instance_index, part.size_bytes, part.fragments)
                for part in pool.progress('X')] == expected
        result = pool.finish('X', now=total / (100 * _GIB))
        assert (result.size_bytes, result.standalone_time, result.contention_delay) == pytest.approx(
            (total, total / (100 * _GIB), 0))
        assert [(part.instance_index, part.size_bytes, part.fragments)
                for part in result.parts] == expected

    @pytest.mark.parametrize('addr, size', [
        # 第二个请求地址为负，第三个请求超出容量：报的是提交顺序里第一个非法的请求
        ([0, -1, 2 * _GIB], [100, 100, 100]),
        # 第二个请求超出容量，第三个请求地址为负
        ([0, 2 * _GIB, -1], [100, 100, 100]),
        ([0, 100, 200], [100, 0, -1]),
        # 只有地址为负的请求
        ([0, -1], [100, 100]),
        # 只有超出容量的请求：第二个请求的结束地址比容量多一个字节
        ([0, 2 * _GIB - 100], [100, 101]),
        ([], []),
    ])
    def test_invalid_lists_report_the_same_error_as_the_general_split(self, addr, size):
        general = _pool(100 * _GIB, capacity_gib=2.0, instances=2)
        with pytest.raises(ValueError) as expected:
            general.submit(addr, size, [_READ] * len(size), now=0, transfer_id='bad')
        pool = _pool(100 * _GIB, capacity_gib=2.0)
        with pytest.raises(ValueError) as actual:
            pool.submit(addr, size, [_READ] * len(size), now=0, transfer_id='bad')
        assert str(actual.value) == str(expected.value)
        # 被拒绝的提交没有登记传输
        assert pool.submit([0], [100], [_READ], now=0, transfer_id='ok')[0].transfer_id == 'ok'

    def test_range_ending_at_capacity_is_accepted(self):
        # 最后一个请求的结束地址等于容量时合法
        pool = _pool(100 * _GIB, capacity_gib=2.0)
        _submit(pool, 'edge', 0, (0, 100), (2 * _GIB - 100, 100))
        assert [(part.instance_index, part.size_bytes, part.fragments)
                for part in pool.progress('edge')] == [(0, 200, ((0, 0, 200),))]
        assert pool.finish('edge', now=200 / (100 * _GIB)).parts[0].fragments == ((0, 0, 200),)
