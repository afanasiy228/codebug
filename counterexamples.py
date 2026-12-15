"""Read and judge standalone counterexample packages."""
import json
from pathlib import Path

from sandbox import run_in_sandbox


def load_package(repo, task_id):
    root = Path(repo) / "counterexamples" / str(task_id)
    manifest = root / "problem.json"
    if not manifest.is_file():
        return None
    task = json.loads(manifest.read_text(encoding="utf-8"))
    if (task.get("mode") != "counterexample" or task.get("schemaVersion") != 1
            or task.get("id") != task_id or task.get("checker") != {"type": "tokens"}):
        raise ValueError("Unsupported counterexample package")
    return root, task


def read_file(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("Invalid package path")
    return path.read_text(encoding="utf-8")


def public_view(root, task):
    return {
        "id": task["id"],
        "title": task["title"],
        "language": task["language"],
        "limits": task["limits"],
        "generatorTemplate": task.get("generatorTemplate"),
        "statement": read_file(root, task["statement"]),
        "examples": [
            {key: read_file(root, example[key]) for key in ("input", "output")}
            for example in task["examples"]
        ],
        "code": read_file(root, task["files"]["code"]),
    }


def run_program(workdir, source, language, stdin, seconds):
    # Only the current program is mounted inside its container.
    workdir.mkdir()
    if language == "cpp":
        (workdir / "main.cpp").write_text(source, encoding="utf-8")
        build = run_in_sandbox(
            ["g++", "-std=c++17", "-O2", "main.cpp", "-o", "main"],
            workdir=str(workdir), language="cpp", timeout=30,
        )
        if build.returncode or build.timeout:
            return None
        command = ["./main"]
    elif language == "python":
        (workdir / "main.py").write_text(source, encoding="utf-8")
        command = ["python3", "main.py"]
    else:
        raise ValueError("Unsupported language")
    return run_in_sandbox(command, workdir=str(workdir), language=language,
                          input_data=stdin, timeout=seconds, input_limit_bytes=len(stdin.encode()))


def completed(result):
    return (result is not None and not result.timeout and not result.memory_exceeded
            and result.returncode == 0 and not result.stdout.endswith("\n[output truncated]\n"))


def judge(root, task, submission, workdir):
    limits = task["limits"]
    if "generator" in submission:
        generated = run_program(workdir / "generator", submission["generator"],
                                submission["language"], "", 5)
        if not completed(generated):
            return "GENERATOR_ERROR"
        data = generated.stdout
    else:
        data = submission["input"]
    if len(data.encode("utf-8")) > limits["inputBytes"]:
        return "INVALID_INPUT"

    def run_file(role, seconds, *, retry=False):
        name = task["files"][role]
        language = {".cpp": "cpp", ".py": "python"}[Path(name).suffix]
        directory = workdir / (role + "_retry" if retry else role)
        return run_program(directory, read_file(root, name), language, data, seconds)

    validator = run_file("validator", 5)
    if validator is not None and not validator.timeout and validator.returncode == 1:
        return "INVALID_INPUT"
    if not completed(validator):
        return "JUDGE_ERROR"

    seconds = limits["timeMs"] / 1000
    reference = run_file("solution", seconds)
    if not completed(reference):
        return "JUDGE_ERROR"
    candidate = run_file("code", seconds)
    if candidate is not None and candidate.timeout:
        # A single slow container startup should not count as a counterexample.
        candidate = run_file("code", seconds, retry=True)
        if candidate is not None and candidate.timeout:
            return "TL"
    if not completed(candidate):
        return "JUDGE_ERROR"
    return "WA" if candidate.stdout.split() != reference.stdout.split() else "MATCH"
