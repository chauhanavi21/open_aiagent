from concurrent.futures import ThreadPoolExecutor

import pytest

from agentforge.run_history import LEASE_SECONDS, RunConflict, RunHistory, RunQueueFull, RunTask


TASKS = (
    RunTask("research", "analyst", "Research Analyst", ()),
    RunTask("summary", "ceo", "Chief Executive Officer", ("research",)),
)


def test_history_recovers_last_completed_task_without_expiring_a_live_owner(tmp_path):
    now = 100.0

    def clock():
        return now

    path = tmp_path / "runs.sqlite3"
    owner = RunHistory(path, clock)
    run, _ = owner.enqueue("first", "Name", "A business mission", TASKS, None, 2)
    assert owner.start(run, "company-name-first")
    assert owner.update_task(run, "research", "running", brain="preferred")
    assert owner.update_task(run, "research", "running", brain="local", degraded=True)
    assert owner.update_task(run, "research", "completed", file="company-name-first/research.md", brain="local")
    assert owner.update_task(run, "summary", "running", brain="local")
    assert not owner.finish(run, "company-name-first/REPORT.md")

    reader = RunHistory(path, clock)
    now += LEASE_SECONDS - 1
    reader.heartbeat()
    assert reader.get(run)["status"] == "running"
    assert not reader.update_task(run, "summary", "completed")
    owner.heartbeat()
    now += LEASE_SECONDS
    reader.heartbeat()

    stored = reader.get(run)
    assert stored["status"] == "interrupted"
    assert [task["status"] for task in stored["tasks"]] == ["completed", "interrupted"]
    assert stored["tasks"][0]["degraded"] is True
    assert stored["tasks"][0]["brain"] == "local"
    assert stored["tasks"][0]["started_at"] == 100.0
    assert reader.document(run, "research") == "company-name-first/research.md"
    assert reader.document(run, "summary") is None
    assert not owner.update_task(run, "summary", "completed", file="company-name-first/summary.md")


def test_retry_is_atomic_and_same_name_runs_can_be_scheduled_independently(tmp_path):
    path = tmp_path / "runs.sqlite3"
    a, b = RunHistory(path), RunHistory(path)
    mission = "Same mission"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(a.enqueue, "a", "Same name", mission, TASKS, "request-key", 2)
        second = pool.submit(b.enqueue, "b", "Same name", mission, TASKS, "request-key", 2)
    results = [first.result(), second.result()]
    assert results[0][0] == results[1][0]
    assert sum(created for _, created in results) == 1
    assert b.enqueue("c", "Same name", mission, TASKS, None, 2) == ("c", True)
    with pytest.raises(RunConflict):
        a.enqueue("d", "Same name", "Different mission", TASKS, "request-key", 2)
    with pytest.raises(RunQueueFull):
        a.enqueue("e", "Same name", mission, TASKS, None, 2)
    assert {run["id"] for run in a.list()["runs"]} == {results[0][0], "c"}


def test_shutdown_marks_only_owned_work_and_keeps_the_partial_report(tmp_path):
    path = tmp_path / "runs.sqlite3"
    a, b = RunHistory(path), RunHistory(path)
    a.enqueue("a", "Alpha", "First mission", TASKS, None, 2)
    b.enqueue("b", "Beta", "Second mission", TASKS, None, 2)
    assert a.start("a", "company-alpha")
    assert a.update_task("a", "research", "running")
    assert a.update_task("a", "research", "failed")
    assert a.finish("a", "company-alpha/REPORT.md", failed=True)
    a.interrupt_owned()
    assert b.get("a")["status"] == "failed"
    assert [task["status"] for task in b.get("a")["tasks"]] == ["failed", "skipped"]
    assert b.document("a", "report") == "company-alpha/REPORT.md"
    assert a.get("b")["status"] == "queued"
    b.interrupt_owned()
    assert a.get("b")["status"] == "interrupted"
