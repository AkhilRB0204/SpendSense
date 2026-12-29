"""
Run the SpendSense load, stress and outage tests against a LOCAL stack and write a summary.

    # from backend/, with the Docker Postgres from evaluation/performance.md running
    venv/bin/python -m loadtest.run --label baseline
    venv/bin/python -m loadtest.run --label after --phases load,stress,outage

Phases:
  load    10, 50 and 100 concurrent users for --duration seconds each: requests/s,
          p50/p95/p99 latency and error rate (overall and per endpoint).
  stress  add users in steps until errors appear; report the breaking point, the first errors
          (client side and in the server log), whether the server stayed up and recovered within
          a minute after the load stopped, and data-integrity checks.
  outage  make the database briefly unavailable (refuse connections, then freeze it) while
          requests arrive; report what users got and how long they waited.

Everything runs on this machine: the database URL must be local (localonly.py), the server is
loadtest/serve.py (one worker, Claude mocked, rate limits off). Results go to
loadtest/results/<label>.json; raw Locust CSVs and the server log stay in loadtest/results/raw/.
"""
import argparse
import csv
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
sys.path.insert(0, str(BACKEND))
from loadtest.localonly import require_local_database  # noqa: E402

DB_URL = require_local_database()

import httpx  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402

PY = sys.executable
LOCUST = str(Path(PY).with_name("locust"))
HOST = "http://127.0.0.1:8765"
RESULTS = HERE / "results"
RAW = RESULTS / "raw"
PG_CONTAINER = os.getenv("LOADTEST_PG_CONTAINER", "spendsense-loadtest-pg")
SEEDED = 300


# ---------------------------------------------------------------- database + server

def reset_database():
    """Drop everything in the local database and reseed (local only, checked above)."""
    eng = create_engine(DB_URL)
    with eng.begin() as c:
        if eng.dialect.name == "postgresql":
            c.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
    eng.dispose()
    subprocess.run([PY, "-m", "loadtest.seed", "--users", str(SEEDED)], cwd=BACKEND, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Server:
    def __init__(self, label):
        self.log_path = RAW / f"{label}-server.log"
        self.proc = None

    def start(self):
        self.log = open(self.log_path, "w")
        env = dict(os.environ, LOG_LEVEL="warning", PYTHONUNBUFFERED="1")
        self.proc = subprocess.Popen([PY, "-m", "loadtest.serve"], cwd=BACKEND, env=env,
                                     stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(60):
            try:
                if httpx.get(HOST + "/", timeout=1).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        raise RuntimeError(f"server didn't start; see {self.log_path}")

    def alive(self):
        return self.proc.poll() is None

    def stop(self):
        if self.proc and self.alive():
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.log.close()

    def first_errors(self, limit=8):
        """The first distinct error lines the server logged (exception types and messages)."""
        seen, out = set(), []
        for line in self.log_path.read_text(errors="replace").splitlines():
            if any(k in line for k in ("Error", "Exception", "Timeout", "timed out", "too many", "refused")):
                key = line.strip()[:160]
                if key not in seen:
                    seen.add(key)
                    out.append(key)
            if len(out) >= limit:
                break
        return out


def login_token():
    r = httpx.post(HOST + "/users/login", data={"username": "loadtest-0@example.test", "password": "LoadTest1!"},
                   timeout=30)
    r.raise_for_status()
    return r.json()["access_token"]


# ---------------------------------------------------------------- locust

def run_locust(prefix, users=None, duration=None, stress=False, writes_file=None):
    env = dict(os.environ, LOADTEST_SEEDED_USERS=str(SEEDED))
    if stress:
        env["STRESS"] = "1"
    if writes_file:
        env["LOADTEST_WRITES_FILE"] = str(writes_file)
    cmd = [LOCUST, "-f", str(HERE / "locustfile.py"), "--host", HOST, "--headless", "--only-summary",
           "--csv", str(RAW / prefix), "--csv-full-history", "--loglevel", "ERROR", "--stop-timeout", "10"]
    if not stress:
        cmd += ["-u", str(users), "-r", str(max(1, users // 5)), "-t", f"{duration}s"]
    subprocess.run(cmd, cwd=BACKEND, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def read_stats(prefix):
    rows = list(csv.DictReader(open(RAW / f"{prefix}_stats.csv")))

    def summarize(r):
        n, fails = int(r["Request Count"]), int(r["Failure Count"])
        return {"requests": n, "failures": fails, "rps": round(_f(r["Requests/s"]), 1),
                "p50_ms": _f(r["50%"]), "p95_ms": _f(r["95%"]), "p99_ms": _f(r["99%"]),
                "error_rate_pct": round(100 * fails / n, 2) if n else 0.0}
    agg = next(r for r in rows if r["Name"] == "Aggregated")
    return {"overall": summarize(agg),
            "endpoints": {f'{r["Type"]} {r["Name"]}'.replace("POST POST", "POST").replace("GET GET", "GET"): summarize(r)
                          for r in rows if r["Name"] != "Aggregated"}}


def read_failures(prefix, limit=10):
    path = RAW / f"{prefix}_failures.csv"
    if not path.exists():
        return []
    rows = sorted(csv.DictReader(open(path)), key=lambda r: -int(r["Occurrences"]))
    return [{"request": f'{r["Method"]} {r["Name"]}', "error": r["Error"][:200], "count": int(r["Occurrences"])}
            for r in rows[:limit]]


def read_history(prefix):
    rows = [r for r in csv.DictReader(open(RAW / f"{prefix}_stats_history.csv")) if r["Name"] == "Aggregated"]
    out = []
    for r in rows:
        out.append({"t": int(r["Timestamp"]), "users": int(r["User Count"]), "rps": _f(r["Requests/s"]) or 0.0,
                    "fps": _f(r["Failures/s"]) or 0.0, "p95_ms": _f(r["95%"]), "p50_ms": _f(r["50%"])})
    return out


# ---------------------------------------------------------------- phases

def phase_load(duration):
    out = {}
    for users in (10, 50, 100):
        prefix = f"load-{users}"
        run_locust(prefix, users=users, duration=duration)
        out[str(users)] = read_stats(prefix)
        o = out[str(users)]["overall"]
        print(f"  {users:>3} users: {o['rps']:>6} req/s  p50 {o['p50_ms']} ms  p95 {o['p95_ms']} ms  "
              f"p99 {o['p99_ms']} ms  errors {o['error_rate_pct']}%", flush=True)
    return out


def breaking_point(history, error_pct=1.0, p95_ms=5000, sustain=3):
    """First user count where errors > error_pct% (or p95 > p95_ms) for `sustain` samples in a row."""
    def first(pred):
        run = 0
        for i, h in enumerate(history):
            run = run + 1 if pred(h) else 0
            if run >= sustain:
                return history[i - sustain + 1]
        return None
    err = first(lambda h: h["rps"] > 0 and 100 * h["fps"] / h["rps"] > error_pct)
    slow = first(lambda h: (h["p95_ms"] or 0) > p95_ms)
    return {"errors_over_1pct": err, "p95_over_5s": slow}


def db_integrity(confirmed_writes):
    eng = create_engine(DB_URL)
    with eng.connect() as c:
        q = lambda sql: c.execute(text(sql)).scalar()
        lt_rows = q("SELECT count(*) FROM expenses WHERE description LIKE 'lt-%'")
        checks = {
            "confirmed_expense_writes": confirmed_writes,
            "load_test_expense_rows": lt_rows,
            "lost_writes": max(0, confirmed_writes - lt_rows),
            "committed_but_unconfirmed": max(0, lt_rows - confirmed_writes),   # client gave up, server finished
            "expenses_with_another_users_category": q(
                "SELECT count(*) FROM expenses e JOIN categories c ON c.category_id = e.category_id "
                "WHERE e.household_id IS NULL AND c.user_id IS DISTINCT FROM e.user_id"),
            "expenses_with_bad_amounts": q(
                "SELECT count(*) FROM expenses WHERE amount IS NULL OR amount <= 0 OR amount > 1000000"),
            "duplicate_expense_ids": q("SELECT count(*) - count(DISTINCT expense_id) FROM expenses"),
            "guests_without_sample_data": q(
                "SELECT count(*) FROM users u WHERE u.is_guest AND NOT EXISTS "
                "(SELECT 1 FROM expenses e WHERE e.user_id = u.user_id)"),
        }
    eng.dispose()
    checks["ok"] = (checks["lost_writes"] == 0 and checks["expenses_with_another_users_category"] == 0
                    and checks["expenses_with_bad_amounts"] == 0 and checks["duplicate_expense_ids"] == 0)
    return checks


def recovery_probe(token, seconds=60):
    """After load stops: poll a public and an authenticated, database-backed endpoint every 2s.
    Recovered = both return 200 in under a second."""
    start, samples, recovered_at = time.time(), [], None
    h = {"Authorization": f"Bearer {token}"}
    while time.time() - start < seconds:
        t0 = time.time()
        try:
            a = httpx.get(HOST + "/", timeout=10).status_code
            b = httpx.get(HOST + "/expenses", headers=h, timeout=10).status_code
        except httpx.HTTPError as e:
            a = b = type(e).__name__
        took = time.time() - t0
        samples.append({"after_s": round(t0 - start, 1), "root": a, "expenses": b, "seconds": round(took, 2)})
        if recovered_at is None and a == 200 and b == 200 and took < 1:
            recovered_at = round(t0 - start, 1)
            break
        time.sleep(2)
    return {"recovered": recovered_at is not None, "recovered_after_s": recovered_at, "samples": samples[-5:]}


def phase_stress(server):
    token = login_token()
    writes = RAW / "stress-writes.txt"
    run_locust("stress", stress=True, writes_file=writes)
    history = read_history("stress")
    confirmed = int(writes.read_text()) if writes.exists() else 0
    result = {
        "max_users_reached": max((h["users"] for h in history), default=0),
        "peak_rps": round(max((h["rps"] for h in history), default=0), 1),
        "breaking_point": breaking_point(history),
        "client_errors": read_failures("stress"),
        "server_first_errors": server.first_errors(),
        "server_alive_after": server.alive(),
    }
    result["recovery"] = recovery_probe(token) if server.alive() else {"recovered": False}
    result["integrity"] = db_integrity(confirmed)
    result["history_sampled"] = history[:: max(1, len(history) // 40)]
    bp = result["breaking_point"]["errors_over_1pct"]
    print(f"  breaking point: {bp['users'] if bp else 'none'} users; peak {result['peak_rps']} req/s; "
          f"alive {result['server_alive_after']}; recovered {result['recovery'].get('recovered_after_s')}s; "
          f"integrity ok {result['integrity']['ok']}", flush=True)
    return result


def _pg(sql):
    subprocess.run(["docker", "exec", PG_CONTAINER, "psql", "-U", "spendsense", "-d", "postgres", "-tAc", sql],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _hammer(token, seconds, out):
    """One request every 0.5s for `seconds`; record status, body and how long each took."""
    h = {"Authorization": f"Bearer {token}"}
    end = time.time() + seconds
    while time.time() < end:
        t0 = time.time()
        try:
            r = httpx.get(HOST + "/expenses", headers=h, timeout=40)
            status, body = r.status_code, r.text[:160]
        except httpx.HTTPError as e:
            status, body = type(e).__name__, ""
        out.append({"status": status, "seconds": round(time.time() - t0, 2), "body": body})
        time.sleep(0.5)


def _summarize(samples):
    by = {}
    for s in samples:
        by.setdefault(str(s["status"]), []).append(s["seconds"])
    return {k: {"count": len(v), "max_seconds": max(v), "example": next(s["body"] for s in samples
                                                                        if str(s["status"]) == k)}
            for k, v in by.items()}


def phase_outage():
    """Two drills, each ~8 seconds: (1) the database refuses connections and existing ones are
    killed; (2) the database container is frozen (no responses at all, like a network stall)."""
    token = login_token()
    db = urlparse(DB_URL).path.lstrip("/")
    out = {}

    samples = []
    t = threading.Thread(target=_hammer, args=(token, 20, samples))
    t.start()
    time.sleep(3)
    _pg(f"ALTER DATABASE {db} ALLOW_CONNECTIONS false")
    _pg(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{db}'")
    time.sleep(8)
    _pg(f"ALTER DATABASE {db} ALLOW_CONNECTIONS true")
    t.join()
    out["refused_connections_8s"] = {"by_status": _summarize(samples),
                                     "recovered": samples[-1]["status"] == 200}

    samples = []
    t = threading.Thread(target=_hammer, args=(token, 25, samples))
    t.start()
    time.sleep(3)
    subprocess.run(["docker", "pause", PG_CONTAINER], check=True, stdout=subprocess.DEVNULL)
    time.sleep(8)
    subprocess.run(["docker", "unpause", PG_CONTAINER], check=True, stdout=subprocess.DEVNULL)
    t.join()
    out["frozen_database_8s"] = {"by_status": _summarize(samples), "recovered": samples[-1]["status"] == 200}
    for k, v in out.items():
        print(f"  {k}: {v['by_status']} recovered={v['recovered']}", flush=True)
    return out


def phase_race(rounds=50):
    """Two truly simultaneous "Mark paid" requests on the same bill, `rounds` times, against the
    real server and PostgreSQL. Each round must create exactly one expense."""
    token = login_token()
    h = {"Authorization": f"Bearer {token}"}
    cats = httpx.get(HOST + "/categories", headers=h, timeout=10).json()
    cat_id = cats[0]["category_id"]
    due = time.strftime("%Y-%m-%d")
    outcomes, bad = {}, []
    for i in range(rounds):
        name = f"race-bill-{i}-{time.time_ns()}"
        bill = httpx.post(HOST + "/bills", headers=h, timeout=10, json={
            "name": name, "amount": "10.00", "category_id": cat_id, "frequency": "monthly",
            "next_due_date": due}).json()
        barrier, res = threading.Barrier(2), []

        def pay():
            barrier.wait()
            # Like the Bills page: the due date being paid is sent, so a second click on the same
            # occurrence is refused. (Without it, "pay" means "pay the next occurrence", and two
            # requests that don't overlap legitimately pay two months.)
            res.append(httpx.post(HOST + f"/bills/{bill['bill_id']}/pay", headers=h, timeout=30,
                                  json={"due_date": bill["next_due_date"]}).status_code)
        ts = [threading.Thread(target=pay) for _ in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        key = ",".join(str(x) for x in sorted(res))
        outcomes[key] = outcomes.get(key, 0) + 1
        made = sum(1 for e in httpx.get(HOST + "/expenses", headers=h, timeout=10).json() if e["description"] == name)
        if made != 1:
            bad.append({"round": i, "statuses": res, "expenses_created": made})
    out = {"rounds": rounds, "outcomes": outcomes, "rounds_with_wrong_expense_count": bad}
    print(f"  race: {outcomes}; rounds with != 1 expense: {len(bad)}", flush=True)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="run")
    ap.add_argument("--phases", default="load,stress,outage")
    ap.add_argument("--duration", type=int, default=60)
    args = ap.parse_args()
    RAW.mkdir(parents=True, exist_ok=True)
    phases = args.phases.split(",")
    summary = {"label": args.label, "database": DB_URL.split("@")[-1], "server": "1 uvicorn worker, Haiku mocked",
               "started": time.strftime("%Y-%m-%d %H:%M:%S")}
    for phase in phases:
        print(f"[{phase}]", flush=True)
        reset_database()           # every phase starts from the same seeded database
        server = Server(f"{args.label}-{phase}")
        server.start()
        try:
            if phase == "load":
                summary["load"] = phase_load(args.duration)
            elif phase == "stress":
                summary["stress"] = phase_stress(server)
            elif phase == "outage":
                summary["outage"] = phase_outage()
            elif phase == "race":
                summary["race"] = phase_race()
            summary.setdefault("server_alive_after", {})[phase] = server.alive()
        finally:
            server.stop()
    out = RESULTS / f"{args.label}.json"
    out.write_text(json.dumps(summary, indent=1, default=str) + "\n")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
