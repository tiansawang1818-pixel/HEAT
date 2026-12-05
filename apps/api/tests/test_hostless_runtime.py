import base64
import importlib.util
import json
import os
import signal
from pathlib import Path
import sys
import threading

import certifi
import pytest


spec = importlib.util.spec_from_file_location("hostless_runtime", Path(__file__).resolve().parents[3] / "scripts/hostless_runtime.py")
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


def managed_environment():
    return {
        "DATABASE_URL": "postgres://test:private-password@db.example.org/heatshift?sslmode=disable",
        "DATABASE_CA_PEM_BASE64": base64.b64encode(Path(certifi.where()).read_bytes()).decode(),
        "REDIS_URL": "rediss://test:private-password@cache.example.org:6380/0",
        "AUTH_REDIS_URL": "rediss://test:private-password@cache.example.org:6380/2",
        "AUTH_SESSION_SECRET": "isolated-test-secret-" * 3,
    }


def test_managed_connections_require_provider_ca_and_override_weaker_uri(tmp_path):
    from urllib.parse import parse_qs, urlsplit
    prepared = runtime.prepare_environment(managed_environment(), tmp_path)
    query = parse_qs(urlsplit(prepared["DATABASE_URL"]).query)
    assert query["sslmode"] == ["verify-full"]
    assert Path(query["sslrootcert"][0]).is_file()
    assert Path(query["sslrootcert"][0]).stat().st_mode & 0o777 == 0o600
    assert prepared["ADMIN_AUTH_MODE"] == "oidc" and prepared["ADMIN_API_KEY"] == ""
    assert prepared["DATABASE_MAX_OVERFLOW"] == "0"
    assert prepared["API_BOOTSTRAP_MARKER"] == str(tmp_path / "api-bootstrapped")


def test_hostless_assigned_port_8000_keeps_web_and_api_separate(tmp_path):
    from urllib.parse import urlsplit
    prepared = runtime.prepare_environment({**managed_environment(), "PORT": "8000"}, tmp_path)
    commands = runtime.runtime_commands(tmp_path)
    api = commands["api"][0]
    api_port = api[api.index("-b") + 1].rsplit(":", 1)[1]
    assert prepared["PORT"] == "8000"
    assert api_port != prepared["PORT"]
    assert urlsplit(prepared["API_INTERNAL_URL"]).port == int(api_port)


def test_earth_engine_secret_is_materialized_without_inheriting_encoded_key(tmp_path):
    key = {
        "type": "service_account", "project_id": "heatshift-test",
        "client_email": "reader@heatshift-test.iam.gserviceaccount.com",
        "token_uri": "https://oauth2.googleapis.com/token",
        "private_key": "-----BEGIN PRIVATE KEY-----\nTEST_PLACEHOLDER",
    }
    encoded = base64.b64encode(json.dumps(key).encode()).decode()
    env = {**managed_environment(), "GEE_PROJECT": "heatshift-test", "GEE_SERVICE_ACCOUNT_JSON_BASE64": encoded}
    prepared = runtime.prepare_environment(env, tmp_path)
    credential_file = Path(prepared["GOOGLE_APPLICATION_CREDENTIALS"])
    assert "GEE_SERVICE_ACCOUNT_JSON_BASE64" not in prepared
    assert json.loads(credential_file.read_text()) == key
    assert credential_file.stat().st_mode & 0o777 == 0o600
    with pytest.raises(ValueError, match="Invalid Earth Engine service account configuration"):
        runtime.prepare_environment({**env, "GEE_PROJECT": "other-project"}, tmp_path)
    with pytest.raises(ValueError, match="one credential source"):
        runtime.prepare_environment({**env, "GOOGLE_APPLICATION_CREDENTIALS": "/secrets/other.json"}, tmp_path)


@pytest.mark.parametrize("overrides", [
    {"DATABASE_CA_PEM_BASE64": ""}, {"DATABASE_CA_PEM_BASE64": "invalid"},
    {"DEMO_MODE": "true"}, {"ALLOW_FIXTURE_INGESTION": "true"},
    {"ADMIN_AUTH_MODE": "local_key"}, {"ENVIRONMENT": "development"},
    {"REDIS_URL": "redis://cache.example.org:6379/0"},
    {"AUTH_REDIS_URL": "rediss://cache.example.org/2?ssl_cert_reqs=none"},
    {"DATABASE_URL": "postgresql://db.example.org/heatshift?host=other.example.org"},
    {"AUTH_SESSION_SECRET": "short"},
    {"PORT": str(runtime.PRIVATE_API_PORT)},
])
def test_unsafe_or_incomplete_configuration_is_rejected(tmp_path, overrides):
    with pytest.raises((ValueError, OSError)):
        runtime.prepare_environment({**managed_environment(), **overrides}, tmp_path)


def test_only_explicit_isolated_ci_can_use_private_compose_backends(tmp_path):
    values = {**managed_environment(), "DATABASE_URL": "postgresql://postgres/heatshift_ci", "DATABASE_CA_PEM_BASE64": "", "REDIS_URL": "redis://redis/0", "AUTH_REDIS_URL": "redis://redis/2"}
    with pytest.raises(ValueError):
        runtime.prepare_environment(values, tmp_path)
    prepared = runtime.prepare_environment({**values, "CI": "true", "GITHUB_ACTIONS": "true", "HEATSHIFT_ISOLATED_CI": "true"}, tmp_path)
    assert prepared["DATABASE_URL"].startswith("postgresql+psycopg://postgres/heatshift_ci")


def test_a_failed_component_is_restarted_without_stopping_the_others(tmp_path, capsys):
    marker = tmp_path / "runs"
    script = "import pathlib,time; p=pathlib.Path(%r); n=len(p.read_text()) if p.exists() else 0; p.write_text('x'*(n+1)); time.sleep(0 if n == 0 else 30)" % str(marker)
    commands = {
        "waiting": ([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path),
        "flaky": ([sys.executable, "-c", script], tmp_path),
    }
    stop = threading.Event()
    snapshots = []
    timer = threading.Timer(3.0, stop.set)
    timer.start()
    assert runtime.supervise(commands, dict(os.environ), stop, grace_seconds=1,
                             on_started=lambda c: snapshots.append({k: v.pid for k, v in c.items()})) == 0
    assert marker.read_text() == "xx"
    assert len(snapshots) == 2 and snapshots[0]["waiting"] == snapshots[1]["waiting"]
    assert snapshots[0]["flaky"] != snapshots[1]["flaky"]
    assert '"event": "runtime.child_restarted", "component": "flaky"' in capsys.readouterr().out


def test_child_exit_stops_all_other_processes(tmp_path, capsys):
    commands = {
        "waiting": ([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path),
        "failed": ([sys.executable, "-c", "raise SystemExit(2)"], tmp_path),
    }
    children = {}
    assert runtime.supervise(commands, dict(os.environ), grace_seconds=1, on_started=children.update) == 1
    assert all(child.poll() is not None for child in children.values())
    assert '"component": "failed"' in capsys.readouterr().out


def test_shutdown_event_reaps_children(tmp_path):
    stop = threading.Event()
    children = {}

    def started(value):
        children.update(value)
        stop.set()

    commands = {"waiting": ([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path)}
    assert runtime.supervise(commands, dict(os.environ), stop, grace_seconds=1, on_started=started) == 0
    assert all(child.poll() is not None for child in children.values())


def test_ingestion_recycles_large_children(tmp_path):
    commands = runtime.runtime_commands(tmp_path)
    ingestion = commands["ingestion"][0]
    assert "--pool=prefork" in ingestion and "--max-memory-per-child=150000" in ingestion


def test_api_gets_a_larger_pool_within_the_managed_connection_budget():
    assert runtime.PROCESS_ENV["api"]["DATABASE_POOL_SIZE"] == "4"
    assert runtime.PROCESS_ENV["api"]["API_RECYCLE_RSS_MB"] == "250"
    # API 4 + ingestion child 2 stays under the 10-connection role limit.
    assert 4 + 2 < 10


def test_python_processes_limit_malloc_arenas_and_web_caps_its_heap():
    for name in ("api", "ingestion"):
        assert runtime.PROCESS_ENV[name]["MALLOC_ARENA_MAX"] == "2"
    assert runtime.PROCESS_ENV["web"]["NODE_OPTIONS"] == "--max-old-space-size=256"


def test_web_starts_only_after_the_api_listens(tmp_path, monkeypatch):
    started_before_wait = []

    def waited(port, child, stop, timeout_seconds=120):
        started_before_wait.append((port, sorted(spawned)))
        return True

    spawned = []
    real_popen = runtime.subprocess.Popen

    def popen(command, **kwargs):
        spawned.append(command[-1])
        return real_popen(command, **kwargs)

    monkeypatch.setattr(runtime, "wait_for_port", waited)
    monkeypatch.setattr(runtime.subprocess, "Popen", popen)
    stop = threading.Event()
    commands = {
        "api": ([sys.executable, "-c", "import time; time.sleep(30) # api"], tmp_path),
        "web": ([sys.executable, "-c", "import time; time.sleep(30) # web"], tmp_path),
    }
    runtime.supervise(commands, dict(os.environ), stop, grace_seconds=1,
                      on_started=lambda _: stop.set(), ready_ports={"api": 18000})
    assert started_before_wait == [(18000, ["import time; time.sleep(30) # api"])]
    assert len(spawned) == 2


def test_beat_and_dispatch_run_in_the_single_celery_worker(tmp_path):
    commands = runtime.runtime_commands(tmp_path)
    assert set(commands) == {"api", "web", "ingestion"}
    ingestion = commands["ingestion"][0]
    assert "-B" in ingestion and ingestion[ingestion.index("-Q") + 1] == "celery,control"


def test_stale_dispatch_ticks_expire_instead_of_piling_up():
    from app.celery_config import celery_settings
    from app.core.config import settings
    entry = celery_settings()["beat_schedule"]["dispatch-due-source-checks"]
    assert entry["options"]["expires"] == settings.scheduler_tick_seconds


def test_api_worker_is_recycled_to_cap_memory_growth(tmp_path):
    api = runtime.runtime_commands(tmp_path)["api"][0]
    assert api[1:3] == ["-m", "gunicorn"] and "app.core.gunicorn_worker.ApiWorker" in api
    assert api[api.index("-w") + 1] == "1"
    assert int(api[api.index("--max-requests") + 1]) > 0
    assert api[api.index("-b") + 1] == "127.0.0.1:%d" % runtime.PRIVATE_API_PORT
    # Preloading would keep a second copy of the app in the master process.
    assert "--preload" not in api


def test_shutdown_stops_web_before_the_api_it_proxies(tmp_path):
    stopped = []
    marker = tmp_path / "order.txt"
    script = ("import signal,sys,time,pathlib\n"
              "def bye(*_):\n"
              "    with open(%r,'a') as f: f.write(sys.argv[1]+'\\n')\n"
              "    sys.exit(0)\n"
              "signal.signal(signal.SIGTERM, bye)\n"
              "time.sleep(30)\n") % str(marker)
    import subprocess as sp
    children = [sp.Popen([sys.executable, "-c", script, name], start_new_session=True) for name in ("api", "web")]
    import time as t
    t.sleep(1)
    runtime.stop_children(children, grace_seconds=10)
    assert marker.read_text().split() == ["web", "api"]


def test_migrations_wait_for_the_previous_container_to_release_connections(tmp_path):
    import subprocess as sp
    calls = []

    def flaky(args, **kwargs):
        calls.append(args)
        if len(calls) < 3:
            raise sp.CalledProcessError(1, args)
    runtime.run_migrations(tmp_path, {}, threading.Event(), attempts=5, delay_seconds=0, run=flaky)
    assert len(calls) == 3

    def always(args, **kwargs):
        raise sp.CalledProcessError(1, args)
    with pytest.raises(sp.CalledProcessError):
        runtime.run_migrations(tmp_path, {}, threading.Event(), attempts=2, delay_seconds=0, run=always)


def test_api_worker_bounds_shutdown_so_event_streams_cannot_stall_a_recycle():
    from app.core.gunicorn_worker import ApiWorker
    assert ApiWorker.CONFIG_KWARGS["timeout_graceful_shutdown"] <= 5
    assert ApiWorker.CONFIG_KWARGS["loop"] == "auto"


def test_anon_memory_fraction_reads_the_cgroup(tmp_path):
    (tmp_path / "memory.max").write_text("1000\n")
    (tmp_path / "memory.stat").write_text("anon 900\nfile 50\n")
    assert runtime.anon_memory_fraction(tmp_path) == 0.9
    (tmp_path / "memory.max").write_text("max\n")
    assert runtime.anon_memory_fraction(tmp_path) is None
    assert runtime.anon_memory_fraction(tmp_path / "missing") is None


def test_memory_relief_recycles_only_the_api_worker():
    class Alive:
        pid = 10
        def poll(self):
            return None
    killed = []
    workers = runtime.relieve_memory({"api": Alive(), "ingestion": Alive()}, 0.9,
                                     kill=lambda pid, sig: killed.append((pid, sig)),
                                     find_children=lambda pid: [pid + 1] if pid == 10 else [])
    assert workers == [11] and killed == [(11, runtime.signal.SIGTERM)]


def test_child_pids_reads_parent_from_proc(tmp_path):
    for pid, ppid in ((5, 1), (6, 5), (7, 5)):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "stat").write_text("%d (python (x)) S %d 0 0" % (pid, ppid))
    (tmp_path / "self").mkdir()
    assert sorted(runtime.child_pids(5, tmp_path)) == [6, 7]


def test_supervisor_triggers_memory_relief(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(runtime, "relieve_memory", lambda children, fraction: calls.append(fraction))
    stop = threading.Event()
    commands = {"api": ([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path)}
    timer = threading.Timer(1.0, stop.set)
    timer.start()
    runtime.supervise(commands, dict(os.environ), stop, grace_seconds=1, memory_fraction=lambda: 0.95)
    assert calls == [0.95]


def test_events_are_printed_and_kept_in_redis_without_failing(monkeypatch, capsys):
    import types
    stored = []

    class Pipeline:
        def lpush(self, key, value):
            stored.append((key, json.loads(value)))
            return self

        def ltrim(self, key, start, end):
            assert (key, start, end) == (runtime.EVENT_LOG_KEY, 0, runtime.EVENT_LOG_LENGTH - 1)
            return self

        def execute(self):
            return None

    class FakeRedis:
        @classmethod
        def from_url(cls, url, **_):
            assert url == "rediss://cache.example:6380/0"
            return cls()

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def pipeline(self):
            return Pipeline()

    monkeypatch.setitem(sys.modules, "redis", types.SimpleNamespace(Redis=FakeRedis))
    monkeypatch.setattr(runtime, "_event_log_url", "rediss://cache.example:6380/0")
    runtime.emit({"event": "runtime.child_exited", "component": "api", "exit_code": -9})
    assert '"runtime.child_exited"' in capsys.readouterr().out
    assert stored[0][1]["component"] == "api" and stored[0][1]["at"].endswith("Z")

    class Broken(FakeRedis):
        @classmethod
        def from_url(cls, url, **_):
            raise ConnectionError("down")

    monkeypatch.setitem(sys.modules, "redis", types.SimpleNamespace(Redis=Broken))
    runtime.emit({"event": "runtime.boot", "phase": "configuration"})  # must not raise


def test_memory_sample_is_carried_into_the_next_containers_events(monkeypatch):
    import types
    values, events = {}, []

    class FakeRedis:
        @classmethod
        def from_url(cls, *_args, **_kwargs):
            return cls()

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def set(self, key, value, ex):
            assert ex == 7 * 86400
            values[key] = value

        def get(self, key):
            return values.get(key)

        def delete(self, key):
            values.pop(key, None)

    monkeypatch.setitem(sys.modules, "redis", types.SimpleNamespace(Redis=FakeRedis))
    monkeypatch.setattr(runtime, "_event_log_url", "rediss://cache.example:6380/0")
    monkeypatch.setattr(runtime, "emit", events.append)
    runtime.record_sample(0.912, 0.97)
    runtime.carry_previous_sample()  # next container boots
    assert events[0]["event"] == "runtime.previous_container_last_sample"
    assert events[0]["anon_fraction"] == 0.912 and events[0]["peak_anon_fraction"] == 0.97
    assert runtime.SAMPLE_KEY not in values
    runtime.carry_previous_sample()
    assert len(events) == 1


def test_supervisor_records_memory_samples(tmp_path, monkeypatch):
    samples = []
    monkeypatch.setattr(runtime, "SAMPLE_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(runtime, "record_sample", lambda fraction, peak: samples.append((fraction, peak)))
    stop = threading.Event()
    timer = threading.Timer(0.6, stop.set)
    timer.start()
    commands = {"api": ([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path)}
    runtime.supervise(commands, dict(os.environ), stop, grace_seconds=1, memory_fraction=lambda: 0.5)
    import time
    time.sleep(0.2)
    assert samples and samples[0] == (0.5, 0.5)


def test_tree_anon_counts_descendants(tmp_path):
    for pid, kb in ((10, 100), (11, 50), (12, 25)):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "status").write_text("Name:\tx\nRssAnon:\t%d kB\n" % kb)
    tree = {10: [11], 11: [12], 12: []}
    assert runtime.tree_anon_bytes(10, tmp_path, find_children=tree.get) == 175 * 1024


def test_oversized_ingestion_worker_gets_a_warm_shutdown(monkeypatch):
    class Worker:
        pid = 4321

        def poll(self):
            return None

    events, killed = [], []
    monkeypatch.setattr(runtime, "emit", events.append)
    small = runtime.recycle_oversized_ingestion({"ingestion": Worker()}, measure=lambda pid: 200 << 20,
                                                kill=lambda pid, sig: killed.append((pid, sig)))
    assert small is False and killed == []
    big = runtime.recycle_oversized_ingestion({"ingestion": Worker()}, measure=lambda pid: 400 << 20,
                                              kill=lambda pid, sig: killed.append((pid, sig)))
    assert big is True and killed == [(4321, signal.SIGTERM)]
    assert events[0] == {"event": "runtime.ingestion_recycle", "anon_mb": 400}

    def refuse(pid, sig):
        raise PermissionError("not permitted")

    denied = runtime.recycle_oversized_ingestion({"ingestion": Worker()}, measure=lambda pid: 400 << 20, kill=refuse)
    assert denied is False
    assert events[-1] == {"event": "runtime.ingestion_recycle_failed", "error_type": "PermissionError"}


def test_supervisor_restarts_a_recycled_ingestion_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "INGESTION_CHECK_SECONDS", 0)
    calls = []

    def recycle(children):
        if not calls:
            calls.append(children["ingestion"].pid)
            children["ingestion"].terminate()
            return True
        return False

    stop = threading.Event()
    snapshots = []
    timer = threading.Timer(2.0, stop.set)
    timer.start()
    commands = {"ingestion": ([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path)}
    runtime.supervise(commands, dict(os.environ), stop, grace_seconds=1, memory_fraction=lambda: 0.4,
                      recycle_ingestion=recycle, on_started=lambda c: snapshots.append(c["ingestion"].pid))
    assert len(snapshots) == 2 and snapshots[0] == calls[0] != snapshots[1]



def test_a_failing_housekeeping_step_never_ends_the_supervisor(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runtime, "INGESTION_CHECK_SECONDS", 0)

    def broken(children):
        raise PermissionError("not permitted")

    stop = threading.Event()
    timer = threading.Timer(1.0, stop.set)
    timer.start()
    commands = {"ingestion": ([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path)}
    result = runtime.supervise(commands, dict(os.environ), stop, grace_seconds=1, memory_fraction=lambda: 0.95,
                               recycle_ingestion=broken)
    assert result == 0
    out = capsys.readouterr().out
    assert "runtime.ingestion_recycle_failed" in out
