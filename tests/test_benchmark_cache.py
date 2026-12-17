from unittest.mock import Mock

import pytest

from scripts import benchmark_cache as bench


def test_stats_nearest_rank():
    assert bench.stats(range(1, 21)) == dict(n=20, avg_ms=10.5, median_ms=10.5,
                                            p95_ms=19, min_ms=1, max_ms=20)


def test_workload_comparison():
    summary = {m: {case: dict(n=4, avg_ms=ms) for case in ("all_info", *bench.CASES)}
               for m, ms in [("on", 2), ("off", 8)]}
    assert bench.compare(summary)["all_info"] == dict(speedup=4, improvement_pct=75)
    summary["on"]["purchase"]["n"] -= 1
    with pytest.raises(RuntimeError):
        bench.compare(summary)


def test_exclude_warmup_and_classify():
    rows = [dict(round=r, case="repeated_info", ms=ms, cache="hits", status=200, error="")
            for r, ms in [(0, 100), (1, 2)]]
    assert bench.summarize(rows)["hits"]["avg_ms"] == 2
    rows[1]["cache"] = "bypass"
    assert set(bench.summarize(rows)) == {"repeated_info", "all_info"}


@pytest.mark.parametrize("status,error", [(409, ""), (200, "failure"), (200, "")])
def test_exclude_failed_or_unverified_purchase(status, error):
    with pytest.raises(RuntimeError):
        bench.summarize([dict(round=1, case="purchase", status=status, error=error,
                              ms=1, cache="", order_id="", replica="")])


def test_orders_require_new_matching_success():
    row = dict(id="abc", book_id=2, book_title="Book", status="success")
    assert bench.check_orders({}, [row], [row], "Book")[1] == "abc"
    for other in ([], [dict(row, id="xyz")]):
        with pytest.raises(RuntimeError):
            bench.check_orders({}, [row], other, "Book")
    with pytest.raises(RuntimeError):
        bench.check_orders({"abc": row}, [row], [row], "Book")


def test_stale_stock_and_counter_mismatch():
    trial = bench.Trial("on", [{}])
    trial.request = Mock(return_value={"quantity": 5})
    trial.counters = Mock(return_value=dict(hits=0, misses=0))
    with pytest.raises(RuntimeError, match="Stale"):
        trial.info("after_purchase", {"quantity": 4}, "misses")
    with pytest.raises(RuntimeError, match="Expected misses"):
        trial.info("after_purchase", {"quantity": 5}, "misses")
    trial.request.side_effect = [{"quantity": 4}, {"quantity": 5}]
    with pytest.raises(RuntimeError):
        trial.stock(4)


def test_actual_rotation_required():
    rows = [dict(case="purchase"), dict(case="purchase")]
    log = "Order replica: http://order1:5002 endpoint: /purchase/2\n"
    with pytest.raises(RuntimeError):
        bench.verify_rotation(rows, log * 2)
    bench.verify_rotation(rows, log + log.replace("order1", "order2"))
    assert rows[1]["replica"] == "order2"


def test_reject_regular_or_existing_volumes():
    project = "bazarbench_12345678_on"
    volumes = {s + "_data": dict(name=project + "_" + s + "_data") for s in bench.SERVICES[1:]}
    config = dict(name=project, services=dict.fromkeys(bench.SERVICES), volumes=volumes)
    with pytest.raises(RuntimeError, match="existing volume"):
        bench.validate(config, project, [project + "_catalog1_data"])
    volumes["order2_data"]["name"] = "normal_order2_data"
    with pytest.raises(RuntimeError, match="Unsafe"):
        bench.validate(config, project, [])
    with pytest.raises(RuntimeError, match="Unsafe project"):
        bench.validate(config, "normal", [])


def test_http_error_recorded(monkeypatch):
    conn = Mock()
    conn.getresponse.return_value.status = 409
    conn.getresponse.return_value.read.return_value = b"out of stock"
    monkeypatch.setattr(bench, "HTTPConnection", Mock(return_value=conn))
    trial = bench.Trial("on", [])
    with pytest.raises(RuntimeError, match="409"):
        trial.request("purchase", "/purchase/2", "POST")
    assert trial.rows[0]["status"] == 409


def test_wrong_mode_stops_before_writes_and_cleans_up(monkeypatch):
    project = "bazarbench_12345678_off"
    docker = Mock(side_effect=['{"volumes": {}}', "", "", "", "", "true", ""])
    monkeypatch.setattr(bench, "docker", docker)
    monkeypatch.setattr(bench, "validate", Mock())
    measure = Mock()
    monkeypatch.setattr(bench.Trial, "measure", measure)
    with pytest.raises(RuntimeError, match="CACHE_ENABLED"):
        bench.experiment(project, "off", None, [])
    measure.assert_not_called()
    assert docker.call_args.args[:3] == ("compose", "-p", project)
    assert "down" in docker.call_args.args


def test_previous_results_preserved(tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["benchmark_cache.py", "--run-id", "12345678"])
    directory = tmp_path / "docs" / "performance" / "12345678"
    directory.mkdir(parents=True)
    old = directory / "raw_on.csv"
    old.write_text("previous")
    with pytest.raises(FileExistsError):
        bench.main()
    assert old.read_text() == "previous"
