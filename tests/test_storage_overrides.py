"""ZSLURM_HOME / ZSLURM_CONFIG_FILE select a private config and instance set."""
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

import zslurm_coord
import zslurm_shared
from tests.test_engine_runtime import load_zslurm


ROOT = Path(__file__).resolve().parents[1]


def run_python(code, tmp_path, **env):
    """Run *code* with a private HOME so the real ~/.zslurm is never touched."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    base = {k: v for k, v in os.environ.items()
            if k not in zslurm_shared.STORAGE_ENV_NAMES}
    base.update(HOME=str(home), PYTHONPATH=f"{ROOT / 'tests'}:{ROOT}")
    base.update(env)
    result = subprocess.run([sys.executable, "-c", textwrap.dedent(code)],
                            cwd=tmp_path, env=base, text=True,
                            capture_output=True, check=True)
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_layout_without_overrides_is_unchanged(tmp_path):
    layout = zslurm_shared.default_storage_layout(environ={})
    home = os.path.expanduser("~")
    assert layout["config_home"] in (os.path.join(home, ".zslurm"),
                                     os.path.join(home, ".zslurm.d"))
    assert layout["overrides"] == {}
    assert zslurm_shared.default_storage_layout(
        tmp_path, environ={"ZSLURM_HOME": "/elsewhere"})["config_home"] == str(
            tmp_path / ".zslurm")


def test_home_override_holds_instances_and_default_config(tmp_path):
    layout = zslurm_shared.default_storage_layout(
        environ={"ZSLURM_HOME": str(tmp_path / "run")})
    assert layout["config_home"] == str(tmp_path / "run")
    assert layout["instance_dir"] == str(tmp_path / "run" / "instances")
    assert layout["config_file"] == str(tmp_path / "run" / "config.yaml")
    assert layout["overrides"] == {"ZSLURM_HOME": str(tmp_path / "run")}


def test_overrides_are_absolute_and_independent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    layout = zslurm_shared.default_storage_layout(
        environ={"ZSLURM_CONFIG_FILE": "cfg/site.yaml", "ZSLURM_HOME": " "})
    assert layout["config_file"] == str(tmp_path / "cfg" / "site.yaml")
    assert layout["overrides"] == {
        "ZSLURM_CONFIG_FILE": str(tmp_path / "cfg" / "site.yaml")}
    assert layout["config_home"].endswith((".zslurm", ".zslurm.d"))


def test_clients_resolve_only_the_selected_instance_set(tmp_path):
    run = tmp_path / "run"
    config = tmp_path / "run-config.yaml"
    config.write_text("job_id_floor: 7\n")
    result = run_python("""
        import json, os, zslurm_shared as s
        s.set_instance_config('private', {'bind_host': 'h', 'base_port': 1})
        os.makedirs(os.path.expanduser('~/.zslurm/instances'))
        open(os.path.expanduser('~/.zslurm/instances/shared.yaml'), 'w').write(
            'name: shared\\nbind_host: h\\nbase_port: 2\\nrpcpath: x\\n')
        print(json.dumps({'names': s.get_instance_names(),
                          'resolved': s.resolve_instance_name(),
                          'dir': s.INSTANCE_DIR,
                          'config': s.get_config(),
                          'env': s.storage_environment()}))
    """, tmp_path, ZSLURM_HOME=str(run), ZSLURM_CONFIG_FILE=str(config))
    assert result == {
        "names": ["private"], "resolved": "private",
        "dir": str(run / "instances"), "config": {"job_id_floor": 7},
        "env": {"ZSLURM_HOME": str(run), "ZSLURM_CONFIG_FILE": str(config)},
    }
    assert (run / "instances" / "private.yaml").is_file()


def test_explicit_config_file_must_exist(tmp_path):
    code = """
        import json, zslurm_shared as s
        try:
            s.get_config()
        except RuntimeError as error:
            print(json.dumps(str(error)))
    """
    message = run_python(code, tmp_path,
                         ZSLURM_CONFIG_FILE=str(tmp_path / "missing.yaml"))
    assert "missing.yaml not found" in message
    # A private home without config.yaml behaves like a fresh ~/.zslurm.
    assert run_python("""
        import json, zslurm_shared as s
        print(json.dumps(s.get_config()))
    """, tmp_path, ZSLURM_HOME=str(tmp_path / "run")) == {}


def test_manager_cleanup_never_touches_another_home(tmp_path):
    """Stale-instance cleanup removes files only in the selected home."""
    run = tmp_path / "run"
    result = run_python(f"""
        import json, os
        from tests.test_engine_runtime import load_zslurm
        z = load_zslurm()
        s = z.zslurm_shared
        shared = os.path.expanduser('~/.zslurm/instances')
        os.makedirs(shared)
        for name in ('shared', 'escape'):
            with open(os.path.join(shared, name + '.yaml'), 'w') as fh:
                fh.write('name: ' + name + '\\nbind_host: h\\nbase_port: 1\\n')
        s.set_instance_config('stale', {{'bind_host': 'h', 'base_port': 1}})
        # A record naming a path outside the directory maps to a safe file name.
        s.set_instance_config('x', {{'name': '../../home/.zslurm/instances/escape',
                                     'bind_host': 'h', 'base_port': 1}})
        z._ping_instance = lambda name, timeout=10.0: False
        z._cleanup_unreachable_instances()
        print(json.dumps({{'shared': sorted(os.listdir(shared)),
                          'run': sorted(os.listdir({str(run / 'instances')!r}))}}))
    """, tmp_path, ZSLURM_HOME=str(run))
    assert result == {"shared": ["escape.yaml", "shared.yaml"], "run": ["x.yaml"]}


def test_instance_path_rejects_escape(monkeypatch, tmp_path):
    monkeypatch.setattr(zslurm_shared, "INSTANCE_DIR", str(tmp_path / "i"))
    monkeypatch.setattr(zslurm_shared, "CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(zslurm_shared, "_safe_name", lambda name: "../x")
    with pytest.raises(ValueError):
        zslurm_shared._instance_path("x")


def test_pilot_launch_passes_storage_selection(tmp_path):
    runtime = tmp_path / "bin"
    runtime.mkdir()
    for name in ("slurm_to_zslurm", "zslurm_chief", "python"):
        (runtime / name).write_text("#!/bin/sh\nexit 0\n")
        (runtime / name).chmod(0o755)
    z = load_zslurm()
    storage = {"ZSLURM_HOME": "/run/state", "ZSLURM_CONFIG_FILE": "/run/c.yaml"}
    env = {"ZSLURM_HOME": "relative"}
    args = z._prepare_engine_runtime(
        env, runtime_dir=runtime, python_executable=runtime / "python",
        storage_env=storage)
    assert args[:5] == [str(runtime / "slurm_to_zslurm"),
                        "--zslurm-env", "ZSLURM_CONFIG_FILE=/run/c.yaml",
                        "--zslurm-env", "ZSLURM_HOME=/run/state"]
    assert args[5] == "--zslurm-runtime"
    assert env["ZSLURM_HOME"] == "/run/state"
    assert env["ZSLURM_CONFIG_FILE"] == "/run/c.yaml"

    local_env = {}
    assert z._prepare_engine_runtime(
        local_env, local=True, runtime_dir=runtime,
        python_executable=runtime / "python", storage_env=storage) == [
            str(runtime / "python"), str(runtime / "zslurm_chief")]
    assert local_env["ZSLURM_HOME"] == "/run/state"

    launcher_env = {"ZSLURM_ENGINE_LAUNCHER": "/site/launcher"}
    assert z._prepare_engine_runtime(
        launcher_env, storage_env=storage) == ["/site/launcher"]
    assert launcher_env["ZSLURM_CONFIG_FILE"] == "/run/c.yaml"

    default_env = {}
    args = z._prepare_engine_runtime(
        default_env, runtime_dir=runtime, python_executable=runtime / "python",
        storage_env={})
    assert "--zslurm-env" not in args
    assert "ZSLURM_HOME" not in default_env


def test_launcher_exports_storage_to_chief_without_slurm_environment(tmp_path):
    chief = tmp_path / "chief.py"
    chief.write_text(
        "import json, os, sys\n"
        "print(json.dumps([os.environ.get('ZSLURM_HOME'),"
        " os.environ.get('ZSLURM_CONFIG_FILE'), sys.argv[1:]]))\n")
    result = subprocess.run(
        [sys.executable, str(ROOT / "slurm_to_zslurm"),
         "--zslurm-env", "ZSLURM_HOME=/run/state",
         "--zslurm-env", "ZSLURM_CONFIG_FILE=/run/c.yaml",
         "--zslurm-runtime", sys.executable, str(chief), str(tmp_path),
         "--instance", "private"],
        env={"PATH": "/usr/bin:/bin"}, text=True, capture_output=True, check=True)
    assert json.loads(result.stdout) == [
        "/run/state", "/run/c.yaml", ["--instance", "private"]]

    rejected = subprocess.run(
        [sys.executable, str(ROOT / "slurm_to_zslurm"),
         "--zslurm-env", "PATH=/tmp", "--zslurm-runtime", sys.executable,
         str(chief), str(tmp_path)],
        env={"PATH": "/usr/bin:/bin"}, text=True, capture_output=True)
    assert rejected.returncode != 0
    assert "does not accept PATH" in rejected.stderr


def test_coordinator_follows_and_forwards_storage_selection(tmp_path):
    overrides = zslurm_coord._storage_overrides(
        {"ZSLURM_HOME": str(tmp_path / "run dir"), "ZSLURM_CONFIG_FILE": ""})
    assert overrides == {"ZSLURM_HOME": str(tmp_path / "run dir")}
    script = zslurm_coord._storage_env_script(overrides)
    assert f"export ZSLURM_HOME='{tmp_path / 'run dir'}'" in script
    assert "unset ZSLURM_CONFIG_FILE" in script
    assert zslurm_coord._storage_env_script({}) == (
        "unset ZSLURM_HOME 2>/dev/null || true\n"
        "unset ZSLURM_CONFIG_FILE 2>/dev/null || true")
    result = run_python("""
        import json, zslurm_coord as c
        print(json.dumps([c.STATE_DIR, c.INSTANCES]))
    """, tmp_path, ZSLURM_HOME=str(tmp_path / "run"))
    assert result == [str(tmp_path / "run"), str(tmp_path / "run" / "instances")]
