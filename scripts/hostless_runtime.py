#!/usr/bin/env python3
"""Supervise the complete bounded runtime; persistent state stays in PG/Redis."""
import base64
import json
import os
from pathlib import Path
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


PRIVATE_API_PORT = 18000


def prepare_earth_engine_credentials(env, scratch):
    encoded = env.pop("GEE_SERVICE_ACCOUNT_JSON_BASE64", "")
    if not encoded:
        return
    project = env.get("GEE_PROJECT", "")
    if not project or len(encoded) > 32_768 or env.get("GOOGLE_APPLICATION_CREDENTIALS"):
        raise ValueError("Earth Engine requires a project and one credential source")
    try:
        raw = base64.b64decode(encoded, validate=True)
        key = json.loads(raw)
        if (not isinstance(key, dict) or key.get("type") != "service_account"
                or key.get("project_id") != project or key.get("token_uri") != "https://oauth2.googleapis.com/token"
                or not str(key.get("client_email", "")).endswith(f"@{project}.iam.gserviceaccount.com")
                or not str(key.get("private_key", "")).startswith("-----BEGIN PRIVATE KEY-----\n")):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("Invalid Earth Engine service account configuration") from None
    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    key_path = scratch / "earthengine-key.json"
    with tempfile.NamedTemporaryFile(dir=scratch, prefix="earthengine-", delete=False) as output:
        temporary_path = Path(output.name)
        try:
            output.write(raw)
            output.flush()
            temporary_path.replace(key_path)
        finally:
            temporary_path.unlink(missing_ok=True)
    env["GOOGLE_APPLICATION_CREDENTIALS"] = str(key_path)


def prepare_environment(source, scratch):
    env = dict(source)
    for key in ("DEMO_MODE", "ALLOW_FIXTURE_INGESTION", "NEXT_PUBLIC_DEMO_MODE"):
        if env.get(key, "false").lower() not in {"false", "0"}:
            raise ValueError("Synthetic data is not allowed in this runtime")
        env[key] = "false"
    if env.get("ENVIRONMENT", "production") != "production" or env.get("ADMIN_AUTH_MODE", "oidc") != "oidc":
        raise ValueError("Production OIDC administration is mandatory")
    if len(env.get("AUTH_SESSION_SECRET", "")) < 32:
        raise ValueError("A private session encryption secret is required")
    env.update(ENVIRONMENT="production", ADMIN_AUTH_MODE="oidc", ADMIN_API_KEY="",
               DASHBOARD_ADMIN_TOKEN="", DATABASE_POOL_SIZE="2", DATABASE_MAX_OVERFLOW="0",
               DATABASE_POOL_TIMEOUT_SECONDS="10", HOSTNAME="0.0.0.0",
               API_INTERNAL_URL=f"http://127.0.0.1:{PRIVATE_API_PORT}", NEXT_PUBLIC_API_URL="",
               RATE_LIMIT_ENABLED="true", METRICS_REQUIRE_ADMIN="true", XDG_CACHE_HOME=str(scratch / "cache"),
               API_BOOTSTRAP_MARKER=str(scratch / "api-bootstrapped"))
    env["HOSTLESS_COMBINED_RUNTIME"] = "true"
    parsed = urlsplit(env.get("DATABASE_URL", ""))
    if parsed.scheme not in {"postgres", "postgresql", "postgresql+psycopg"} or not parsed.hostname or not parsed.path.strip("/"):
        raise ValueError("Explicit PostgreSQL database is required")
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if {"host", "hostaddr", "port", "dbname", "service", "servicefile"}.intersection(query):
        raise ValueError("Database routing overrides are not supported")
    isolated_ci = all(env.get(key) == "true" for key in ("CI", "GITHUB_ACTIONS", "HEATSHIFT_ISOLATED_CI"))
    if isolated_ci and parsed.hostname == "postgres":
        # Only the disposable CI Compose network uses private plain transport.
        query = {}
    else:
        encoded_ca = env.get("DATABASE_CA_PEM_BASE64", "")
        if not encoded_ca or len(encoded_ca) > 2_800_000:
            raise ValueError("An explicit provider CA bundle is required")
        pem = base64.b64decode(encoded_ca, validate=True)
        context = ssl.create_default_context(cadata=pem.decode("ascii"))
        if not context.get_ca_certs():
            raise ValueError("Provider CA is invalid")
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        ca_path = scratch / "postgres-ca.pem"
        descriptor = os.open(ca_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(pem)
        query.update(sslmode="verify-full", sslrootcert=str(ca_path), connect_timeout="8")
    env["DATABASE_URL"] = urlunsplit(("postgresql+psycopg", parsed.netloc, parsed.path, urlencode(query), ""))
    for key in ("REDIS_URL", "AUTH_REDIS_URL"):
        redis = urlsplit(env.get(key, ""))
        private_ci = isolated_ci and redis.scheme == "redis" and redis.hostname == "redis"
        if not redis.hostname or redis.query or redis.fragment or (redis.scheme != "rediss" and not private_ci):
            raise ValueError("Managed Redis requires TLS without URL overrides")
    port = int(env.get("PORT", "3000"))
    if not 1024 <= port <= 65535:
        raise ValueError("Invalid web port")
    if port == PRIVATE_API_PORT:
        raise ValueError("Assigned web port conflicts with the private API port")
    env["PORT"] = str(port)
    prepare_earth_engine_credentials(env, scratch)
    return env


# The managed role allows 10 connections. Each process has its own pool:
# API 4 + ingestion child 2 = 6, leaving room for migrations.
# The API serves every browser at ~0.5-1 s per remote query, so two
# connections queued past the 10 s pool timeout during restarts (HTTP 500).
# glibc gives each thread its own malloc arena; two arenas bound the
# fragmentation of the threaded API and Celery workers. Node's heap is capped
# so the web server collects garbage before it grows into the shared budget.
PROCESS_ENV = {
    "api": {"DATABASE_POOL_SIZE": "4", "MALLOC_ARENA_MAX": "2", "API_RECYCLE_RSS_MB": "250"},
    "ingestion": {"MALLOC_ARENA_MAX": "2"},
    "web": {"NODE_OPTIONS": "--max-old-space-size=256"},
}


def runtime_commands(root):
    api = root / "apps" / "api"
    celery = [sys.executable, "-m", "celery", "-A", "app.worker.celery_app"]
    worker = ["worker", "--loglevel=INFO", "--concurrency=1", "--without-gossip", "--without-mingle"]
    # 768 MiB holds the API, one Celery worker and Node. Ingestion keeps a
    # prefork child so hard time limits still apply, and replaces it after any
    # task that leaves it above 150 MB. Beat runs embedded (-B) and the worker
    # also consumes the control queue: a separate dispatcher process held
    # about 180 MB of private memory just to run a one-minute dispatch tick,
    # and the host stopped the service at its memory limit. Stale ticks expire
    # in the queue, so a long task delays dispatch but never piles it up.
    ingestion = worker + ["--pool=prefork", "--max-memory-per-child=150000",
                          "-B", "--schedule=/tmp/heatshift/celerybeat-schedule"]
    return {
        # Python never returns freed heap to the OS, so the API grew past 300 MB
        # and pushed the container into its memory limit. Gunicorn keeps the
        # listening socket and replaces its single worker after about 400 requests
        # of requests; requests queue briefly instead of being refused.
        "api": ([sys.executable, "-m", "gunicorn", "app.main:app", "-k", "app.core.gunicorn_worker.ApiWorker",
                 "-w", "1", "-b", "127.0.0.1:%d" % PRIVATE_API_PORT, "--max-requests", "250",
                 "--max-requests-jitter", "50", "--timeout", "180", "--graceful-timeout", "10",
                 # Gunicorn writes to stderr, which the host reports as errors;
                 # its routine worker-recycle INFO lines are not.
                 "--log-level", "warning",
                 # No --preload: a preloaded master keeps a second copy of the
                 # app (~130 MB) that this 768 MiB container cannot spare.
                 "--keep-alive", "5"], api),
        "web": (["node", "server.js"], root / "apps" / "web"),
        "ingestion": (celery + ingestion + ["-Q", "celery,control", "--hostname=ingestion@%h"], api),
    }


def stop_children(children, grace_seconds=25, step_seconds=8):
    """Stop children in reverse start order, letting each exit before the next.

    Start order is api, web, ingestion, so the public web server
    stops before the private API it proxies to; signalling both at once let
    the API close while the web was still forwarding a request ("socket hang
    up"). Anything still running at the overall deadline is killed.
    """
    deadline = time.monotonic() + grace_seconds
    for child in reversed(children):
        if child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
            try:
                child.wait(timeout=max(0.01, min(step_seconds, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                pass
    for child in children:
        try:
            child.wait(timeout=max(0.01, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait(timeout=5)


def run_migrations(root, env, stop, attempts=12, delay_seconds=15, run=subprocess.run):
    """Apply migrations, waiting while the previous container still holds connections.

    During a rolling deploy the old container keeps its database pools until it
    stops, and the managed role allows only 10 connections, so the first
    migration attempt can fail with "too many connections". Retry for about
    three minutes before giving up.
    """
    for attempt in range(1, attempts + 1):
        try:
            run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=root / "apps" / "api", env=env,
                check=True, timeout=120)
            return
        except subprocess.CalledProcessError:
            if attempt == attempts or stop.is_set():
                raise
            emit({"event": "runtime.migrations_retry", "attempt": attempt})
            stop.wait(delay_seconds)


EVENT_LOG_KEY = "heatshift:runtime:events"
EVENT_LOG_LENGTH = 50
_event_log_url = None


def emit(event):
    """Print a runtime event and keep a short copy in Redis.

    The host keeps logs only for the current container, so the events that
    led to a restart (a stop signal, a component exiting, memory relief) were
    lost with it. Redis outlives the container; /api/system/runtime shows the
    last events. Logging must never take the supervisor down.
    """
    print(json.dumps(event), flush=True)
    if not _event_log_url:
        return
    try:
        record = json.dumps({**event, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        with _redis_client() as client:
            client.pipeline().lpush(EVENT_LOG_KEY, record).ltrim(EVENT_LOG_KEY, 0, EVENT_LOG_LENGTH - 1).execute()
    except Exception:
        pass


SAMPLE_KEY = "heatshift:runtime:last_sample"
SAMPLE_INTERVAL_SECONDS = 30


def _redis_client():
    import redis
    return redis.Redis.from_url(_event_log_url, socket_connect_timeout=2, socket_timeout=2)


def record_sample(fraction, peak):
    """Overwrite the latest memory sample in Redis (never raises).

    The host has stopped the container without a stop signal; the sample
    a killed container left behind shows how full memory was beforehand.
    """
    if not _event_log_url:
        return
    try:
        sample = {"anon_fraction": None if fraction is None else round(fraction, 3),
                  "peak_anon_fraction": None if peak is None else round(peak, 3),
                  "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        with _redis_client() as client:
            client.set(SAMPLE_KEY, json.dumps(sample), ex=7 * 86400)
    except Exception:
        pass


def carry_previous_sample():
    """Move the previous container's last memory sample into the event log."""
    if not _event_log_url:
        return
    try:
        with _redis_client() as client:
            previous = client.get(SAMPLE_KEY)
            client.delete(SAMPLE_KEY)
    except Exception:
        return
    if previous:
        try:
            emit({"event": "runtime.previous_container_last_sample", **json.loads(previous)})
        except ValueError:
            pass


def wait_for_port(port, child, stop, timeout_seconds=120):
    """Return once something listens on localhost:port, or the child or deadline ends."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline and child.poll() is None and not stop.is_set():
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            stop.wait(0.5)
    return False


CGROUP = Path("/sys/fs/cgroup")
MEMORY_RELIEF_FRACTION = 0.88
MEMORY_RELIEF_COOLDOWN_SECONDS = 30
MAX_RESTARTS_PER_WINDOW = 3
RESTART_WINDOW_SECONDS = 600


def anon_memory_fraction(cgroup=CGROUP):
    """Share of the container memory limit held by anonymous memory, or None."""
    try:
        limit = (cgroup / "memory.max").read_text().strip()
        if limit == "max":
            return None
        stat = dict(line.split() for line in (cgroup / "memory.stat").read_text().splitlines())
        return int(stat["anon"]) / int(limit)
    except (OSError, ValueError, KeyError):
        return None


def child_pids(parent_pid, proc=Path("/proc")):
    pids = []
    for entry in proc.iterdir() if proc.is_dir() else []:
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue
        if int(fields[1]) == parent_pid:
            pids.append(int(entry.name))
    return pids


def tree_anon_bytes(pid, proc=Path("/proc"), find_children=None):
    """Private (RssAnon) memory of a process and its descendants."""
    find_children = find_children or (lambda parent: child_pids(parent, proc))
    total, pending, seen = 0, [pid], set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        try:
            for line in (proc / str(current) / "status").read_text().splitlines():
                if line.startswith("RssAnon:"):
                    total += int(line.split()[1]) * 1024
        except (OSError, ValueError, IndexError):
            continue
        pending.extend(find_children(current))
    return total


# The Celery worker's main process and embedded Beat grew slowly (private
# memory 264 MB on 18 Nov to 326 MB on 27 Nov) while the prefork child is
# already replaced above 150 MB. Past this size the supervisor asks the
# worker for a warm shutdown (running tasks finish; acks_late redelivers
# anything unfinished) and starts a fresh one. The web and API stay up.
INGESTION_RECYCLE_BYTES = 340 * 1024 * 1024
INGESTION_CHECK_SECONDS = 60


def recycle_oversized_ingestion(children, *, measure=tree_anon_bytes, kill=os.kill):
    worker = children.get("ingestion")
    if worker is None or worker.poll() is not None:
        return False
    size = measure(worker.pid)
    if size <= INGESTION_RECYCLE_BYTES:
        return False
    emit({"event": "runtime.ingestion_recycle", "anon_mb": size // (1024 * 1024)})
    # Signal the Celery main process only; it stops its pool and Beat itself.
    # Signalling the whole process group raised PermissionError twice (30 Nov
    # and 1 Dec), which ended the supervisor and restarted the container.
    try:
        kill(worker.pid, signal.SIGTERM)
    except OSError as error:
        emit({"event": "runtime.ingestion_recycle_failed", "error_type": type(error).__name__})
        return False
    return True


def relieve_memory(children, fraction, *, kill=os.kill, find_children=child_pids):
    """Replace the API worker before the container reaches its memory limit.

    A kernel OOM kill ends one process, the supervisor then stops the rest and
    the host restarts the container (about a minute offline). The API worker
    holds the most reclaimable heap; Gunicorn replaces it within seconds while
    the listening socket stays open.
    """
    api = children.get("api")
    if api is None or api.poll() is not None:
        return []
    workers = find_children(api.pid)
    for pid in workers:
        try:
            kill(pid, signal.SIGTERM)
        except OSError:
            pass
    emit({"event": "runtime.memory_relief", "anon_fraction": round(fraction, 3), "recycled_workers": len(workers)})
    return workers


def supervise(commands, env, stop=None, *, grace_seconds=25, on_started=None, ready_ports=None,
              memory_fraction=anon_memory_fraction, recycle_ingestion=None):
    stop = stop if stop is not None else threading.Event()
    children = {}
    try:
        def spawn(name):
            command, cwd = commands[name]
            children[name] = subprocess.Popen(command, cwd=cwd, env={**env, **PROCESS_ENV.get(name, {})},
                                              start_new_session=True)
            # Start the public web server only after the private API listens, so
            # health checks during a deploy are not proxied to a closed port.
            if ready_ports and name in ready_ports:
                wait_for_port(ready_ports[name], children[name], stop)

        for name in commands:
            spawn(name)
        if on_started:
            on_started(children)
        restarts = {name: [] for name in commands}
        next_memory_check = relief_allowed_at = 0.0
        next_ingestion_check = time.monotonic() + INGESTION_CHECK_SECONDS
        recycle_ingestion = recycle_ingestion or recycle_oversized_ingestion
        next_sample = time.monotonic() + SAMPLE_INTERVAL_SECONDS
        peak = None
        while not stop.wait(0.2):
            now = time.monotonic()
            if now >= next_memory_check:
                next_memory_check = now + 2
                fraction = memory_fraction()
                if fraction is not None:
                    peak = fraction if peak is None else max(peak, fraction)
                if now >= next_sample:
                    # Off the supervision loop: a slow Redis must not delay it.
                    threading.Thread(target=record_sample, args=(fraction, peak), daemon=True).start()
                    next_sample, peak = now + SAMPLE_INTERVAL_SECONDS, None
                if fraction is not None and fraction >= MEMORY_RELIEF_FRACTION and now >= relief_allowed_at:
                    try:
                        relieve_memory(children, fraction)
                    except Exception as error:
                        emit({"event": "runtime.memory_relief_failed", "error_type": type(error).__name__})
                    relief_allowed_at = now + MEMORY_RELIEF_COOLDOWN_SECONDS
            if now >= next_ingestion_check:
                next_ingestion_check = now + INGESTION_CHECK_SECONDS
                try:
                    recycled = recycle_ingestion(children)
                except Exception as error:
                    # Housekeeping must never end the supervisor.
                    emit({"event": "runtime.ingestion_recycle_failed", "error_type": type(error).__name__})
                    recycled = False
                if recycled:
                    # A warm shutdown can wait for a running task.
                    next_ingestion_check = now + 15 * 60
            for name, child in list(children.items()):
                if child.poll() is None:
                    continue
                emit({"event": "runtime.child_exited", "component": name, "exit_code": child.returncode})
                # A kernel OOM kill of one component used to end the supervisor,
                # and the host then restarted the whole container: one to two
                # minutes of its 404 page. Restart just that component, unless
                # it keeps failing, which needs the host's attention.
                recent = [at for at in restarts[name] if now - at < RESTART_WINDOW_SECONDS]
                if len(recent) >= MAX_RESTARTS_PER_WINDOW:
                    return 1
                restarts[name] = recent + [now]
                spawn(name)
                emit({"event": "runtime.child_restarted", "component": name, "restarts_in_window": len(restarts[name])})
                if on_started:
                    on_started(children)
        # Record the stop before the children's grace period: the host may
        # kill the container before a later event could be written.
        emit({"event": "runtime.stop_requested"})
        return 0
    finally:
        stop_children(list(children.values()), grace_seconds)


def main():
    root = Path(__file__).resolve().parents[1]
    scratch = Path("/tmp/heatshift")
    stop = threading.Event()
    received = []

    def request_stop(signum, _frame):
        received.append(signum)
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, request_stop)
    phase = "configuration"
    try:
        emit({"event": "runtime.boot", "phase": phase})
        env = prepare_environment(os.environ, scratch)
        global _event_log_url
        _event_log_url = env.get("REDIS_URL")
        carry_previous_sample()
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        phase = "migrations"
        migration_started = time.monotonic()
        emit({"event": "runtime.boot", "phase": phase})
        run_migrations(root, env, stop)
        emit({"event": "runtime.migrations_completed", "duration_ms": round((time.monotonic() - migration_started) * 1000)})
        phase = "processes"

        def announce(children):
            state = {name: child.pid for name, child in children.items()}
            (scratch / "processes.json").write_text(json.dumps(state))
            emit({"event": "runtime.started", "components": list(state)})

        result = supervise(runtime_commands(root), env, stop, on_started=announce, ready_ports={"api": PRIVATE_API_PORT})
        # A stop signal means the host ended the container (deploy, restart
        # or memory limit); without one a component kept failing.
        emit({"event": "runtime.stopped", "signal": signal.Signals(received[0]).name if received else None,
              "exit_code": result})
        return result
    except Exception as error:
        # Never print configuration, URI arguments, CA contents or exceptions.
        emit({"event": "runtime.startup_failed", "phase": phase, "error_type": type(error).__name__})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
