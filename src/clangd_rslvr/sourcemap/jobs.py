"""Resumable, single-coordinator file scans on explicitly supplied services.

A snapshot must identify all inputs (including toolchain and dependencies).
Workers must read that immutable snapshot or reject changes before returning.
Interrupted tasks may run again. Only the current lease can commit a result.
"""
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import sqlite3
import sys
import time
from typing import Callable
from uuid import uuid4


@dataclass(frozen=True)
class Worker:
    name: str
    snapshot: str
    memory: int  # estimated resident bytes, including service and request overhead
    scan: Callable[[str, object], object]


_timings = ContextVar("scan_timings", default=None)


@contextmanager
def profile(operation):
    """Optionally instrument symbol, AST, overlay or dependency requests inside scan."""
    start = time.monotonic()
    try:
        yield
    finally:
        buffer = _timings.get()
        if buffer is not None:
            buffer.append((operation, time.monotonic() - start))


def _peak_bytes():
    # Process lifetime high-water mark. External clangd processes are separate.
    if sys.platform != "win32":
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    import ctypes
    counters = (ctypes.c_size_t * 8)
    class Counters(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("faults", ctypes.c_uint32), ("values", counters)]
    info = Counters()
    handle = ctypes.c_void_p(-1)
    if not ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(info), ctypes.sizeof(info)):
        raise ctypes.WinError()
    return info.values[0]


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _scan(worker, filename, data):
    buffer = deque(maxlen=64)
    token = _timings.set(buffer)
    start = time.monotonic()
    try:
        result = _encode(worker.scan(filename, json.loads(data)))
        error = None
    except Exception as exc:
        result, error = None, f"{type(exc).__name__}: {exc}"
    finally:
        _timings.reset(token)
    return result, error, time.monotonic() - start, buffer


_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job TEXT PRIMARY KEY, snapshot TEXT, digest TEXT, owner TEXT, expiry REAL,
    elapsed REAL DEFAULT 0, peak INTEGER DEFAULT 0, cached INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS service_leases (
    service TEXT PRIMARY KEY, job TEXT, owner TEXT
);
CREATE TABLE IF NOT EXISTS tasks (
    job TEXT, file TEXT, state TEXT DEFAULT 'queued', attempts INTEGER DEFAULT 0,
    result TEXT, error TEXT, worker TEXT, PRIMARY KEY(job,file)
);
CREATE TABLE IF NOT EXISTS events (
    job TEXT, file TEXT, attempt INTEGER, worker TEXT, started REAL, duration REAL, error TEXT,
    PRIMARY KEY(job,file,attempt)
);
"""


def _status(db, job):
    row = db.execute("SELECT elapsed,peak,expiry,cached FROM jobs WHERE job=?", (job,)).fetchone()
    if not row:
        raise KeyError(job)
    elapsed, peak, expiry, cached = row
    counts = dict(db.execute("SELECT state,count(*) FROM tasks WHERE job=? GROUP BY state", (job,)))
    active = [r[0] for r in db.execute(
        "SELECT file FROM tasks WHERE job=? AND state='active' ORDER BY file", (job,))]
    retried, = db.execute("SELECT count(*) FROM tasks WHERE job=? AND attempts>1", (job,)).fetchone()
    completed, queued = counts.get("completed", 0), counts.get("queued", 0)
    eta = elapsed * (queued + len(active)) / completed if completed and elapsed else None
    return dict(completed=completed, cached=cached, queued=queued, active=active, retried=retried,
                failed=counts.get("failed", 0), elapsed=elapsed, peakBytes=peak,
                etaSeconds=eta, leaseExpires=expiry)


def status(path, job_id):
    """Read durable progress without taking a worker lease."""
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN")
        return _status(db, job_id)


def run_job(path, job_id, snapshot, files, workers, *, memory_budget, retries=1,
            progress=None, lease_seconds=60):
    """Resume a pinned file group. Failed files get a fresh retry budget per invocation.

    Supply distinct, compatible workers. One file group occupies one worker until
    its overlays are restored. Profiling samples are bounded and never journaled.
    """
    if not snapshot or not workers or retries < 0 or lease_seconds <= 0:
        raise ValueError("invalid snapshot, workers, retries or lease")
    if len({w.name for w in workers}) != len(workers) or any(
            w.snapshot != snapshot or w.memory <= 0 for w in workers):
        raise ValueError("require distinct compatible workers with memory estimates")
    available = deque()
    for worker in sorted(workers, key=lambda w: w.memory):
        if worker.memory > memory_budget:
            break
        available.append(worker)
        memory_budget -= worker.memory
    if not available:
        raise ValueError("memory budget below one worker")
    digest = hashlib.sha256()
    inputs = {file: _encode(files[file]) for file in sorted(files)}
    for file, payload in inputs.items():
        digest.update(_encode(file).encode())
        digest.update(payload.encode())
    identity = (snapshot, digest.hexdigest())
    owner = uuid4().hex
    with closing(sqlite3.connect(path)) as db:
        db.executescript(_SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT snapshot,digest,expiry FROM jobs WHERE job=?", (job_id,)).fetchone()
            if row:
                if row[:2] != identity:
                    raise ValueError("job inputs changed")
                if row[2] and row[2] > time.time():
                    raise RuntimeError("job already leased")
                db.execute("UPDATE tasks SET state='queued' WHERE job=? AND state!='completed'", (job_id,))
            else:
                db.execute("INSERT INTO jobs(job,snapshot,digest) VALUES(?,?,?)", (job_id, *identity))
                db.executemany("INSERT INTO tasks(job,file) VALUES(?,?)", ((job_id, f) for f in inputs))
            # All schedulers for a service share this workflow journal. Never
            # overlap two temporary overlays, even across different job IDs.
            db.execute("DELETE FROM service_leases WHERE job IN "
                       "(SELECT job FROM jobs WHERE expiry IS NULL OR expiry<=?)", (time.time(),))
            for worker in available:
                try:
                    db.execute("INSERT INTO service_leases VALUES(?,?,?)", (worker.name, job_id, owner))
                except sqlite3.IntegrityError as exc:
                    raise RuntimeError(f"service already leased: {worker.name}") from exc
            db.execute("UPDATE jobs SET owner=?,expiry=?,cached=(SELECT count(*) FROM tasks "
                       "WHERE job=? AND state='completed') WHERE job=?",
                       (owner, time.time()+lease_seconds, job_id, job_id))
        worker_count = len(available)
        last = time.monotonic()
        samples = deque(maxlen=256)

        def renew(release=False):
            nonlocal last
            now = time.monotonic()
            changed = db.execute(
                "UPDATE jobs SET elapsed=elapsed+?,peak=max(peak,?),owner=?,expiry=? WHERE job=? AND owner=? "
                "AND (SELECT COUNT(*) FROM service_leases WHERE owner=?)=?",
                (now-last, _peak_bytes(), None if release else owner,
                 None if release else time.time()+lease_seconds, job_id, owner, owner, worker_count))
            if not changed.rowcount:
                raise RuntimeError("job lease lost")
            last = now

        try:
            queue = deque((f, n, retries) for f, n in db.execute(
                "SELECT file,attempts FROM tasks WHERE job=? AND state='queued' ORDER BY file", (job_id,)))
            pending = {}
            with ThreadPoolExecutor(max_workers=len(available)) as pool:
                while queue or pending:
                    while available and queue:
                        file, n, remaining = queue.popleft()
                        worker = available.popleft()
                        with db:
                            renew()
                            db.execute("UPDATE tasks SET state='active',worker=?,attempts=? WHERE job=? AND file=?",
                                       (worker.name, n+1, job_id, file))
                            db.execute("INSERT INTO events(job,file,attempt,worker,started) VALUES(?,?,?,?,?)",
                                       (job_id, file, n+1, worker.name, time.time()))
                        future = pool.submit(_scan, worker, file, inputs[file])
                        pending[future] = worker, file, n+1, remaining
                    done, _ = wait(pending, timeout=lease_seconds/3, return_when=FIRST_COMPLETED)
                    with db:
                        renew()
                        for future in done:
                            worker, file, attempt, remaining = pending.pop(future)
                            result, error, duration, timings = future.result()
                            samples.extend((file, op, seconds) for op, seconds in timings)
                            available.append(worker)
                            state = "completed"
                            if error:
                                state = "failed"
                                if remaining:
                                    queue.append((file, attempt, remaining-1))
                                    state = "queued"
                            db.execute("UPDATE tasks SET state=?,result=?,error=? WHERE job=? AND file=?",
                                       (state, result, error, job_id, file))
                            db.execute("UPDATE events SET duration=?,error=? WHERE job=? AND file=? AND attempt=?",
                                       (duration, error, job_id, file, attempt))
                    if progress:
                        progress(_status(db, job_id))
            results = {}
            errors = {}
            for file, result, error in db.execute(
                    "SELECT file,result,error FROM tasks WHERE job=? ORDER BY file", (job_id,)):
                if error:
                    errors[file] = error
                else:
                    results[file] = json.loads(result)
        finally:
            with db:
                renew(release=True)
                db.execute("DELETE FROM service_leases WHERE owner=?", (owner,))
                db.execute("UPDATE tasks SET state='queued' WHERE job=? AND state='active'", (job_id,))
                summary = _status(db, job_id)
        return dict(results=results, errors=errors, timings=list(samples), status=summary)
