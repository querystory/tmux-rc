"""TEST_SHARD (tests/conftest.py): CI's parallel jobs run every test exactly once."""

import random
from types import SimpleNamespace

import pytest

from tests.conftest import pytest_collection_modifyitems, shard


def test_shards_cover_every_test_once_whatever_the_collection_order():
    tests = [SimpleNamespace(nodeid=f"tests/test_{k % 7}.py::case[{k}]") for k in range(50)]
    want = None
    for seed in range(3):  # each runner may collect in its own order
        order = random.Random(seed).sample(tests, len(tests))
        runs = [{t.nodeid for t in shard(order, f"{i}/4")} for i in range(1, 5)]
        assert sum(map(len, runs)) == len(tests) and set().union(*runs) == {t.nodeid for t in tests}
        assert runs == (want := want or runs)


@pytest.mark.parametrize("spec", ["", "0/4", "5/4", "2", "a/b"])
def test_a_shard_outside_its_count_is_refused(spec, monkeypatch):
    monkeypatch.setenv("TEST_SHARD", spec)
    with pytest.raises(pytest.UsageError):
        pytest_collection_modifyitems(None, [])
