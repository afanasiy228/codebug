import json

import pytest

import counterexamples
from sandbox.docker_runner import SandboxResult


def test_separate_task_namespaces(srv, monkeypatch, tmp_path):
    module = srv.module
    monkeypatch.setattr(module, "TASKS_REPO_DIR", str(tmp_path))
    monkeypatch.setattr(module, "_ready_tasks_for_read", lambda: True)
    debug = tmp_path / "debug" / "7"
    debug.mkdir(parents=True)
    (debug / "problem.json").write_text(json.dumps({"id": 7, "title": "Debug"}))
    root = tmp_path / "counterexamples" / "7"
    root.mkdir(parents=True)
    for filename in ("statement.md", "main.py", "wa.py", "validator.py", "sample.in", "sample.out"):
        (root / filename).write_text(filename)
    task = {
        "mode": "counterexample", "schemaVersion": 1, "id": 7, "title": "Counter",
        "language": "python", "limits": {"inputBytes": 100, "timeMs": 1000},
        "statement": "statement.md", "verificationStatus": "pending",
        "examples": [{"input": "sample.in", "output": "sample.out"}],
        "files": {"validator": "validator.py", "code": "wa.py", "solution": "main.py"},
        "checker": {"type": "tokens"},
    }
    manifest = root / "problem.json"
    manifest.write_text(json.dumps(task))
    assert module._next_task_id() == 8
    assert [item["title"] for item in module.list_tasks()] == ["Debug"]
    assert srv.client.get("/counterexamples/7").status_code == 404
    task["verificationStatus"] = "approved"
    manifest.write_text(json.dumps(task))
    view = srv.client.get("/counterexamples/7").get_json()
    assert view["code"] == "wa.py"
    assert view["examples"] == [{"input": "sample.in", "output": "sample.out"}]
    assert "main.py" not in str(view) and "validator.py" not in str(view)
    url = "/counterexamples/7/submit"
    assert srv.client.post(url, json={"input": "1"}).status_code == 401
    token = srv.add_user("student")
    headers = {"Authorization": f"Bearer {token}"}
    assert srv.client.post(url, headers=headers, json={"generator": "x", "input": "1"}).status_code == 400
    monkeypatch.setattr(counterexamples, "judge", lambda *args: "WA")
    result = srv.client.post(url, headers=headers, json={"input": "1"})
    assert result.get_json() == {"accepted": True, "verdict": "WA"}
    assert srv.client.post(url, headers=headers, json={"generator": "x", "language": "python"}).status_code == 400
    second = srv.client.post(url, headers=headers, json={"generator": "x", "language": "cpp"})
    assert second.status_code == 429
    assert 0 < second.get_json()["wait"] <= 30
    state = srv.client.get("/counterexamples/state", headers=headers).get_json()
    assert len(state["history"]) == 1 and state["history"][0]["id"] == 7
    assert srv.client.get("/counterexamples/catalog").get_json()[0]["title"] == "Counter"
    monkeypatch.setattr(counterexamples, "run_program", lambda *args: OK)
    run = "/counterexamples/7/run"
    assert srv.client.post(run, headers=headers, json={"input": "1"}).status_code == 200
    assert srv.client.post(run, headers=headers, json={"generator": "x"}).status_code == 400


OK = SandboxResult(0, "4\n", "")
TIMEOUT = SandboxResult(-1, "", "", timeout=True)


@pytest.mark.parametrize("runs, expected", [
    ([SandboxResult(1, "", "")], "INVALID_INPUT"),
    ([OK, TIMEOUT], "JUDGE_ERROR"),
    ([OK, OK, TIMEOUT, TIMEOUT], "TL"),
    ([OK, OK, TIMEOUT, OK], "MATCH"),
    ([OK, OK, SandboxResult(0, " 4 ", "")], "MATCH"),
    ([OK, OK, SandboxResult(0, "3", "")], "WA"),
    ([OK, OK, SandboxResult(1, "", "")], "JUDGE_ERROR"),
])
def test_counterexample_verdict(monkeypatch, tmp_path, runs, expected):
    results = iter(runs)
    monkeypatch.setattr(counterexamples, "run_program", lambda *args: next(results))
    task = {
        "limits": {"inputBytes": 100, "timeMs": 1000},
        "files": {"validator": "validator.py", "solution": "main.py", "code": "wa.py"},
    }
    for name in task["files"].values():
        (tmp_path / name).touch()
    assert counterexamples.judge(tmp_path, task, {"input": "4"}, tmp_path) == expected
