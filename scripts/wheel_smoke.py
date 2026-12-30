"""Prove that a built AllBrain wheel works outside the checkout."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any


class SmokeError(RuntimeError):
    """A wheel smoke step failed."""


def _log(step: int, total: int, message: str) -> None:
    print(f"[{step}/{total}] {message}: OK", flush=True)


def _tail(path: Path, limit: int = 600) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-limit:].strip()


def _run(command: list[str], *, cwd: Path, env: dict[str, str]) -> str:
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    output = result.stdout or ""
    if result.returncode != 0:
        raise SmokeError(f"{command[0]} failed (exit {result.returncode}): {output.strip()[-800:]}")
    return output


def _uv_env() -> dict[str, str]:
    """Keep the real home for uv's cache and interpreters, but forget the caller's checkout."""
    return {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}


def _isolation(tmp: Path, home: Path) -> dict[str, str]:
    homes = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")
    homes += ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME")
    return {
        **dict.fromkeys(homes, str(home)),
        "ALLBRAIN_ALLOWED_PROJECT_ROOTS": str(tmp),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }


def _child_env(tmp: Path, home: Path) -> dict[str, str]:
    env = {key: value for key, value in _uv_env().items() if "ALLBRAIN" not in key and key != "ALLOWED_PROJECT_ROOTS"}
    return {**env, **_isolation(tmp, home)}


def _venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _venv_cli(venv: Path) -> Path:
    return venv / ("Scripts/allbrain.exe" if os.name == "nt" else "bin/allbrain")


def _server_entry(cli: Path, project: Path, db_path: Path, work: Path, tmp: Path, home: Path) -> dict[str, Any]:
    return {
        "command": str(cli),
        "args": ["start", "--project", str(project), "--agent", "wheel-smoke", "--db-path", str(db_path)],
        "cwd": str(work),
        "env": _isolation(tmp, home),
    }


def _run_probe(python: Path, work: Path, env: dict[str, str], server: dict[str, Any]) -> None:
    output = _run([str(python), "-m", "allbrain.install.probe", json.dumps(server)], cwd=work, env=env)
    if "checks passed" not in output:
        raise SmokeError(f"probe did not report passing checks: {output[-800:]}")


def _read_response(proc: subprocess.Popen[str], request_id: int) -> dict[str, Any]:
    assert proc.stdout is not None
    while True:
        line = proc.stdout.readline()
        if not line:
            raise SmokeError(f"old server exited before answering request {request_id}")
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if message.get("id") != request_id:
            continue
        if "error" in message:
            raise SmokeError(f"old server JSON-RPC error: {message['error']}")
        result = message.get("result")
        if not isinstance(result, dict):
            raise SmokeError(f"old server returned no result for request {request_id}")
        return result


def _request(proc: subprocess.Popen[str], payload: dict[str, Any]) -> dict[str, Any]:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.flush()
    return _read_response(proc, payload["id"])


def _event_id(result: dict[str, Any]) -> str:
    if result.get("isError"):
        raise SmokeError(f"save_event failed: {result}")
    candidates: list[Any] = [result.get("structuredContent")]
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            try:
                candidates.append(json.loads(item.get("text", "")))
            except json.JSONDecodeError:
                continue
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        if candidate.get("ok") is False:
            raise SmokeError(f"save_event returned ok=false: {candidate.get('error')}")
        data = candidate.get("data")
        if isinstance(data, dict) and data.get("id") is not None:
            return str(data["id"])
    raise SmokeError(f"save_event response carried no event id: {result}")


def _seed_events(proc: subprocess.Popen[str], count: int) -> list[str]:
    init = _request(
        proc,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "wheel-smoke", "version": "0.1"},
            },
        },
    )
    if "serverInfo" not in init:
        raise SmokeError("old server initialize response had no serverInfo")
    assert proc.stdin is not None
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    proc.stdin.flush()
    event_ids: list[str] = []
    for index in range(count):
        result = _request(
            proc,
            {
                "jsonrpc": "2.0",
                "id": index + 2,
                "method": "tools/call",
                "params": {
                    "name": "save_event",
                    "arguments": {
                        "type": "file_modified",
                        "payload": {"seq": index, "check": "wheel_smoke_upgrade"},
                        "source": "wheel-smoke",
                    },
                },
            },
        )
        event_ids.append(_event_id(result))
    return event_ids


def _create_old_database(cli: Path, project: Path, db_path: Path, work: Path, env: dict[str, str]) -> list[str]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    stderr_path = work / "upgrade-source-server.log"
    command = [str(cli), "start", "--project", str(project), "--agent", "wheel-smoke-old", "--db-path", str(db_path)]
    with stderr_path.open("wb") as stderr_file:
        proc = subprocess.Popen(
            command,
            cwd=work,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        watchdog = threading.Timer(120, proc.kill)  # reading its answers has no timeout of its own
        watchdog.start()
        try:
            event_ids = _seed_events(proc, 3)
            assert proc.stdin is not None
            proc.stdin.close()
            try:
                returncode = proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
                raise SmokeError("old server did not exit after stdin was closed") from None
            if returncode != 0:
                raise SmokeError(f"old server exited with code {returncode}: {_tail(stderr_path)}")
        except Exception as exc:
            raise SmokeError(f"old server seeding failed: {exc} (server log: {_tail(stderr_path)})") from exc
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
    if len(event_ids) != 3:
        raise SmokeError(f"old package created {len(event_ids)} events, expected 3")
    return event_ids


def _find_backup(db_path: Path) -> Path:
    backups = sorted(db_path.parent.glob(f"{db_path.name}.bak-*"))
    if not backups:
        raise SmokeError(f"no backup file {db_path.name}.bak-* was created")
    if not backups[0].is_file() or backups[0].stat().st_size == 0:
        raise SmokeError(f"backup file {backups[0].name} is empty")
    return backups[0]


def _assert_events_present(db_path: Path, event_ids: list[str]) -> None:
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as connection:
        rows = {str(row[0]) for row in connection.execute("SELECT id FROM event")}
    missing = [event_id for event_id in event_ids if event_id not in rows]
    if missing:
        raise SmokeError(f"events missing after upgrade: {missing}")


def _check_database(cli: Path, project: Path, db_path: Path, work: Path, env: dict[str, str]) -> None:
    command = [str(cli), "doctor", "--project", str(project), "--db-path", str(db_path), "--verify-integrity"]
    output = _run(command, cwd=work, env=env)
    if "All checks passed" not in output:
        raise SmokeError(f"doctor did not report all checks passed: {output[-600:]}")


def _run_smoke(wheel: Path, tmp: Path, upgrade_from: str | None) -> None:
    home = tmp / "home"
    work = tmp / "work"
    project = tmp / "project"
    for directory in (home, work, project):
        directory.mkdir(parents=True)
    env = _child_env(tmp, home)
    total = 4 if upgrade_from else 3
    base_python = sys.executable

    venv = tmp / "venv"
    _run(["uv", "venv", "--python", base_python, str(venv)], cwd=work, env=_uv_env())
    python = _venv_python(venv)
    _run(["uv", "pip", "install", "--python", str(python), str(wheel)], cwd=work, env=_uv_env())
    cli = _venv_cli(venv)
    if not python.is_file() or not cli.is_file():
        raise SmokeError(f"wheel install produced no python/allbrain launcher in {venv}")
    _log(1, total, f"venv and wheel install ({wheel.name})")

    version_output = _run([str(cli), "--version"], cwd=work, env=env).strip()
    if version_output != f"allbrain {wheel.name.split('-')[1]}":
        raise SmokeError(f"unexpected allbrain --version output: {version_output!r}")
    load_data = "from allbrain.orchestrator.capabilities import CapabilityRegistry as R; assert R.load_default()"
    _run([str(python), "-c", load_data], cwd=work, env=env)
    _log(2, total, f"allbrain --version ({version_output})")

    fresh_db = tmp / "fresh" / "allbrain.db"
    fresh_db.parent.mkdir()
    server = _server_entry(cli, project, fresh_db, work, tmp, home)
    _run_probe(python, work, env, server)
    if not fresh_db.is_file():
        raise SmokeError(f"probe did not create database {fresh_db}")
    _check_database(cli, project, fresh_db, work, env)
    _log(3, total, "probe against fresh wheel database")

    if upgrade_from is None:
        return

    old_venv = tmp / "old-venv"
    _run(["uv", "venv", "--python", base_python, str(old_venv)], cwd=work, env=_uv_env())
    old_python = _venv_python(old_venv)
    _run(
        ["uv", "pip", "install", "--python", str(old_python), f"allbrain-agent-runtime=={upgrade_from}"],
        cwd=work,
        env=_uv_env(),
    )
    old_cli = _venv_cli(old_venv)
    if not old_cli.is_file():
        raise SmokeError(f"could not install allbrain-agent-runtime=={upgrade_from}")
    upgrade_dir = tmp / "upgrade"
    upgrade_dir.mkdir()
    old_db = upgrade_dir / "allbrain.db"
    event_ids = _create_old_database(old_cli, project, old_db, work, env)
    server = _server_entry(cli, project, old_db, work, tmp, home)
    _run_probe(python, work, env, server)
    backup = _find_backup(old_db)
    _assert_events_present(old_db, event_ids)
    _check_database(cli, project, old_db, work, env)
    _log(4, total, f"upgrade from {upgrade_from} (events preserved, {backup.name}, doctor passed)")


def _remove_tree(path: Path) -> None:
    for attempt in range(5):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if attempt == 4:  # never hide the result of the checks
                print(f"WARNING: could not remove {path}: {exc}", flush=True)
                return
            time.sleep(0.5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Smoke-test a built AllBrain wheel outside the checkout.")
    parser.add_argument("wheel", type=Path, help="Path to the built .whl file.")
    parser.add_argument(
        "--upgrade-from",
        metavar="VERSION",
        help="Also verify upgrading a database created by this PyPI version.",
    )
    args = parser.parse_args(argv)
    wheel = args.wheel.resolve()
    if not wheel.is_file():
        print(f"FAIL: wheel not found: {wheel}", flush=True)
        return 1
    tmp = Path(tempfile.mkdtemp(prefix="allbrain-wheel-smoke-")).resolve()
    try:
        _run_smoke(wheel, tmp, args.upgrade_from)
    except SmokeError as exc:
        print(f"FAIL: {exc}", flush=True)
        return 1
    except subprocess.TimeoutExpired as exc:
        print(f"FAIL: command timed out: {exc.cmd}", flush=True)
        return 1
    finally:
        _remove_tree(tmp)
    print("PASS: wheel smoke passed", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
