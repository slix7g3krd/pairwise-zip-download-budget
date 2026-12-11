"""管道接口语义测试：等长、同序、确定性、输入不变、输出独立。"""

import pytest

from web import pipeline


@pytest.fixture(autouse=True)
def _reset():
    pipeline.reset()
    yield
    pipeline.reset()


def test_empty_and_none():
    assert pipeline.process([]) == []
    assert pipeline.prepare(None) == 0
    assert pipeline.prepare([]) == 0


def test_length_order_and_value():
    batch = [{"values": [1, 2, 3]}, {"values": [7]}, {"values": [0, 0, 0, 8]}]
    out = pipeline.process(batch)
    assert [o["label"] for o in out] == [6, 7, 0]
    assert len(out) == len(batch)


def test_outputs_are_independent_objects():
    batch = [{"values": [1]} for _ in range(50)]
    out = pipeline.process(batch)
    assert len({id(o) for o in out}) == len(out)  # 没有共享同一个 dict
    out[0]["label"] = 999
    assert all(o["label"] == 1 for o in out[1:])  # 改一个不影响其他


def test_inputs_not_mutated():
    batch = [{"values": [1, 2]}, {"values": [3, 4]}]
    snapshot = [dict(b) for b in batch]
    pipeline.process(batch)
    assert batch == snapshot


def test_determinism_across_reset():
    batch = [{"values": list(range(i, i + 9))} for i in range(200)]
    a = pipeline.process(batch)
    pipeline.reset()
    b = pipeline.process(batch)
    assert a == b


def test_custom_labels_option():
    batch = [{"values": [10]}]
    assert pipeline.process(batch, {"labels": 3})[0]["label"] == 10 % 3
    # 默认仍是 8
    assert pipeline.process(batch)[0]["label"] == 2


def test_prepare_validates_and_counts():
    assert pipeline.prepare([{"values": [1]}, {"values": [2, 3]}]) == 2
    with pytest.raises(TypeError):
        pipeline.prepare([{"wrong": 1}])


def test_invalid_labels():
    with pytest.raises(ValueError):
        pipeline.process([{"values": [1]}], {"labels": 0})
