import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


def load_zslurm():
    loader = importlib.machinery.SourceFileLoader(
        "zslurm_engine_runtime_under_test", str(ROOT / "zslurm")
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_manager_pins_installed_launcher_chief_and_python(tmp_path):
    runtime = tmp_path / "bin"
    runtime.mkdir()
    launcher = runtime / "slurm_to_zslurm"
    chief = runtime / "zslurm_chief"
    python = runtime / "python"
    for path in (launcher, chief, python):
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)

    env = {"PATH": "/usr/bin:/bin"}
    zslurm = load_zslurm()
    resolved = zslurm._prepare_engine_runtime(
        env, runtime_dir=runtime, python_executable=python
    )

    assert resolved == [str(launcher), "--zslurm-runtime", str(python), str(chief), str(runtime)]
    assert env["ZSLURM_CHIEF_PATH"] == str(chief)
    assert env["ZSLURM_ENGINE_PYTHON"] == str(python)
    assert env["ZSLURM_ENGINE_ENV_BIN"] == str(runtime)


def test_explicit_engine_runtime_overrides_remain_authoritative(tmp_path):
    env = {
        "ZSLURM_ENGINE_LAUNCHER": "/configured/launcher",
        "ZSLURM_CHIEF_PATH": "/configured/chief",
        "ZSLURM_ENGINE_PYTHON": "/configured/python",
        "ZSLURM_ENGINE_ENV_BIN": "/configured/bin",
    }
    expected = env.copy()
    zslurm = load_zslurm()
    assert zslurm._prepare_engine_runtime(
        env, runtime_dir=tmp_path, python_executable="/another/python"
    ) == ["/configured/launcher"]
    assert env == expected


def test_nested_submission_strips_only_parent_slurm_memory_modes():
    zslurm = load_zslurm()
    env = dict(PATH='/bin', SLURM_MEM_PER_NODE='8192', SLURM_MEM_PER_CPU='8000',
               SLURM_MEM_PER_GPU='32000', ZSLURM_CHIEF_PATH='/bin/chief',
               SBATCH_MEM_PER_NODE='64000')
    result = zslurm._engine_submission_environment(env)
    assert result == dict(PATH='/bin', ZSLURM_CHIEF_PATH='/bin/chief', SBATCH_MEM_PER_NODE='64000')
    assert env['SLURM_MEM_PER_NODE'] == '8192'


def test_launcher_uses_pinned_python_for_copied_chief(tmp_path):
    chief = tmp_path / "chief.sh"
    chief.write_text("printf '%s\\n' \"$1\"\n")
    result = subprocess.run(
        [str(ROOT / "slurm_to_zslurm"), "from-pinned-runtime"],
        env={
            **os.environ,
            "ZSLURM_CHIEF_PATH": str(chief),
            "ZSLURM_ENGINE_PYTHON": "/bin/sh",
        },
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout == "from-pinned-runtime\n"


@pytest.mark.parametrize("configured", [False, True])
def test_submitted_pilot_uses_selected_runtime_with_empty_slurm_environment(
        tmp_path, monkeypatch, configured):
    manager_bin = tmp_path / "manager install" / "bin"
    worker_bin = tmp_path / "clustersnake" / "bin" if configured else manager_bin
    manager_bin.mkdir(parents=True)
    worker_bin.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "slurm_to_zslurm", manager_bin / "slurm_to_zslurm")
    (worker_bin / "python").symlink_to(sys.executable)
    (worker_bin / "zslurm_chief").write_text(
        "import json, os, sys\n"
        "print(json.dumps([sys.executable, __file__, os.environ['PATH'].split(':')[0], sys.argv[1:]]))\n")
    z = load_zslurm()
    monkeypatch.setattr(z, "__file__", str(manager_bin / "zslurm"))
    monkeypatch.setattr(z.sys, "executable", str(manager_bin / "python"))
    for name in ("ZSLURM_ENGINE_PYTHON", "ZSLURM_ENGINE_ENV_BIN",
                 "ZSLURM_ENGINE_LAUNCHER", "ZSLURM_CHIEF_PATH"):
        monkeypatch.delenv(name, raising=False)
    z.status.config = {"engine_environment": str(worker_bin.parent)} if configured else {}
    z.status.instance_name = "test instance"
    z.status.address, z.status.port = "manager", 1234
    monkeypatch.setattr(z.time, "sleep", lambda delay: None)
    monkeypatch.setattr(z, "add_log_line", lambda *args: None)
    monkeypatch.setattr(z, "set_status_message", lambda *args: None)
    calls = []

    def submit(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(communicate=lambda: (b"123\n", b""))

    monkeypatch.setattr(z, "Popen", submit)
    z.engines.start_slurm(z.gb, 2, "1-00:00:00", "staging", None, 1)
    args, = calls
    assert "--array=0-1" in args
    script_at = args.index(str(manager_bin / "slurm_to_zslurm"))
    spool = tmp_path / "slurm_script"
    shutil.copy2(args[script_at], spool)
    decoy = tmp_path / "login_bin"
    decoy.mkdir()
    (decoy / "zslurm_chief").write_text("#!/bin/sh\nexit 99\n")
    (decoy / "zslurm_chief").chmod(0o755)
    result = subprocess.run([spool, *args[script_at + 1:]], cwd=tmp_path,
                            env={"PATH": str(decoy) + ":/usr/bin:/bin"},
                            text=True, capture_output=True, check=True)
    assert json.loads(result.stdout) == [
        str(worker_bin / "python"), str(worker_bin / "zslurm_chief"), str(worker_bin),
        ["-a", "manager", "-p", "1234", "--instance", "test instance", "-t", "archive", "-c", "1"],
    ]


def test_spooled_installed_launcher_from_older_manager(tmp_path):
    # pip binds the installed script's shebang to the installing interpreter.
    # An older manager supplies chief options directly, even with no exported env.
    installed_bin = tmp_path / "conda-env" / "bin"
    installed_bin.mkdir(parents=True)
    python = installed_bin / "python"
    python.symlink_to(sys.executable)
    chief = installed_bin / "zslurm_chief"
    chief.write_text("import sys\nprint(sys.executable, sys.argv[1:])\n")
    spool = tmp_path / "slurm_script"
    _, body = (ROOT / "slurm_to_zslurm").read_bytes().split(b"\n", 1)
    spool.write_bytes(b"#!" + os.fsencode(python) + b"\n" + body)
    spool.chmod(0o755)
    result = subprocess.run([spool, "--version"], env={"PATH": "/bin:/usr/bin"},
                            cwd=tmp_path, text=True, capture_output=True, check=True)
    assert result.stdout.strip() == f"{python} ['--version']"


def test_bad_engine_environment_does_not_submit_a_pilot(tmp_path, monkeypatch):
    z = load_zslurm()
    z.status.config = {"engine_environment": str(tmp_path / "missing")}
    logs = []
    monkeypatch.setattr(z, "add_log_line", lambda gb, message, color: logs.append(message))
    monkeypatch.setattr(z, "set_status_message", lambda *args: None)
    monkeypatch.setattr(z, "Popen", lambda *a, **k: pytest.fail("unexpected sbatch"))
    assert not z.engines.start_slurm(z.gb, 1, "1-00:00:00", "normal", None, 1)
    assert any("missing/bin/python" in line for line in logs)
