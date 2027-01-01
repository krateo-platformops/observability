#!/usr/bin/env python3
"""Two runs of the schema applier do not change the schema at the same time on one server (0.1.140), on the pinned ClickHouse, with this checkout's rendered users and schema.

An install or upgrade starts its Job while a run of the CronJob may still be at work. Every step that changes something therefore carries a query id
(file <n>-<step>.lock), and one ClickHouse server runs one statement of an id at a time (docs/configuration.md, "The ClickHouse schema").

  held      a query of another login holds the id: a run waits, changes nothing and fails that step by name (exit 1: a change takes seconds, so an id held for so long is a statement that hangs); when it is free the next run
            makes the object. Control: the same schema without the ids makes it at once, although the id is held.
  waits     the id becomes free while a run waits: the same run goes on and makes the object.
  together  two runs start at the same moment on a server without the chart's tables, three times: both exit 0, a third run finds nothing to do, every changing
            statement of the runs carried an id, and no two statements of one id overlapped in time.
SCHEMA_REPLICATED=1 makes `default` a Replicated database first, as on a cluster.

Needs docker, helm with the chart's subchart vendored under charts/, PyYAML.
Run: python3 tests/schema-two-runs-docker.py [repo-root]
Exit 0 = every check passed, 1 = at least one did not."""
import importlib.util
import os
import pathlib
import re
import subprocess
import sys
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

spec = importlib.util.spec_from_file_location("audit_page_table", HERE / "audit-page-table-docker.py")
P = importlib.util.module_from_spec(spec)
spec.loader.exec_module(P)
check, info, n = P.check, P.info, P.n
IDS = f"('{P.SCHEMA_ID}', '{P.LOCK_ID}')"
VIEW = "cmp.mv_otel_health"
MADE = f"SELECT count() FROM system.tables WHERE database = 'cmp' AND name = '{VIEW.split('.')[1]}'"
CHANGES = "user IN ('chart_ddl', 'page_ddl') AND is_initial_query AND query_kind IN ('Create', 'Alter', 'Drop', 'Rename', 'Insert')"


def hold(srv, seconds):
    """Another login keeps the id for `seconds`. Returns the thread; it runs once the server lists the query."""
    th = threading.Thread(target=lambda: srv.cli(f"SELECT sleep({seconds})", "default", settings=("--query_id", P.SCHEMA_ID, "--function_sleep_max_microseconds_per_block=100000000")))
    th.start()
    check(P.wait_until(lambda: n(srv, f"SELECT count() FROM system.processes WHERE query_id = '{P.SCHEMA_ID}'") == "1", 10, 0.2) is not None, "(setup) a query of another login holds the id")
    return th


def release(srv, th):
    srv.s(f"KILL QUERY WHERE query_id = '{P.SCHEMA_ID}' SYNC")
    th.join()


def held(srv, cm):
    short = {"SCHEMA_BUSY_WAIT": "3", "SCHEMA_BUSY_STEP": "1"}
    srv.load_schema(cm)
    srv.s(f"DROP VIEW {VIEW} SYNC")
    check(n(srv, MADE) == "0", f"(setup) {VIEW} is gone")
    th = hold(srv, 60)
    rc, log = srv.apply(extra_env=short)
    check(rc == 1 and P.waited((log,)) and "schema: FAILED step" in log and f"a statement with the query id {P.SCHEMA_ID} was still running after" in log and "left to another run" not in log and n(srv, MADE) == "0",
          f"held: the run waits, changes nothing and fails the step by name (rc {rc})")
    srv.load_schema(P.without_lock(cm))
    rc, log = srv.apply(extra_env=short)
    check(rc == 0 and not P.waited((log,)) and n(srv, MADE) == "1", f"held, control: without the ids the run makes {VIEW} at once (rc {rc})")
    srv.s(f"DROP VIEW {VIEW} SYNC")
    release(srv, th)
    srv.load_schema(cm)
    rc, log = srv.apply()
    check(rc == 0 and not P.waited((log,)) and n(srv, MADE) == "1", f"held: with the id free the next run makes it without waiting (rc {rc})")


def waits(srv, cm):
    srv.s(f"DROP VIEW {VIEW} SYNC")
    th = hold(srv, 60)
    box = []
    run = threading.Thread(target=lambda: box.append(srv.apply(extra_env={"SCHEMA_BUSY_STEP": "1"})))
    run.start()
    time.sleep(8)
    check(run.is_alive() and n(srv, MADE) == "0", "waits: after 8 s the run still waits and has made nothing")
    release(srv, th)
    run.join()
    rc, log = box[0]
    check(rc == 0 and P.waited((log,)) and "left to another run" not in log and n(srv, MADE) == "1", f"waits: the id is free, the same run makes it (rc {rc})")


def empty(srv):
    """A server without the chart's tables. What the tests before made is removed by hand, the views first."""
    for kind in ("engine IN ('MaterializedView', 'View')", "engine NOT IN ('MaterializedView', 'View')"):
        for name in n(srv, f"SELECT concat(database, '.', name) FROM system.tables WHERE database IN ('default', 'cmp', 'showback') AND name NOT LIKE '.%' AND {kind}").splitlines():
            srv.s(f"DROP TABLE IF EXISTS {name} SYNC")
    left = n(srv, "SELECT count() FROM system.tables WHERE database IN ('default', 'cmp', 'showback')")
    return check(left == "0", f"(setup) no table is left ({left})")


def together(srv, cm, times=3):
    overlapped = 0
    for i in range(1, times + 1):
        if not empty(srv):
            return
        since = P.mark(srv)
        runs = P.two_at_once(srv)
        check(all(rc == 0 for rc, _ in runs), f"together {i}: both runs exit 0 ({[rc for rc, _ in runs]})")
        if any(rc for rc, _ in runs):
            info(" | ".join(l[:300] for _, log in runs for l in log.splitlines() if "last answer" in l)[:1500])
        overlapped += P.waited([log for _, log in runs])
        then = P.mark(srv)
        rc, log = srv.apply()
        P.no_ddl(srv, then, rc, f"together {i}: a third run finds nothing to do")
        log_of = f"FROM system.query_log WHERE {CHANGES} AND event_time_microseconds >= toDateTime64('{since}', 6)"
        bare = n(srv, f"SELECT count() {log_of} AND type = 'QueryStart' AND query_id NOT IN {IDS}")
        done = int(n(srv, f"SELECT count() {log_of} AND type = 'QueryFinish' AND query_id IN {IDS}") or 0)
        check(bare == "0" and done >= 12, f"together {i}: every changing statement carried an id ({done} with one, {bare} without)")
        # one row per statement: when it began and when it had ended; the next one of the same id must not begin before that. The server notes the beginning a moment before
        # it looks at the id, hence the 5 ms.
        cross = n(srv, f"SELECT countIf(begin < before - INTERVAL 5 MILLISECOND) FROM (SELECT query_id, query_start_time_microseconds AS begin, lagInFrame(event_time_microseconds, 1, toDateTime64(0, 6)) "
                       f"OVER (PARTITION BY query_id ORDER BY query_start_time_microseconds ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS before {log_of} AND type = 'QueryFinish' AND query_id IN {IDS})")
        check(cross == "0", f"together {i}: no two statements of one id overlapped ({cross})")
    info(f"together: in {overlapped} of {times} rounds one run met a statement of the other and waited (chance; `held` and `waits` prove the waiting)")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    B = P.load_billing(root)
    docs = B.render(root, "--set", "global.clickhouseDefaultUser.closed=false", "--set", "auditPage.read=source")   # source: no step of the page that waits for a later run
    cm = B.schema_cm(docs)
    srv, (work, usersd, envfile) = B.start(next(x for x in docs if x["kind"] == "ClickHouseCluster"))
    try:
        if check(srv.ready(), "ClickHouse answers"):
            if os.environ.get("SCHEMA_REPLICATED"):
                P.make_replicated(srv)
            srv.load_schema(cm)
            rc, log = srv.apply()
            check(rc == 0, f"the first run exits 0 ({(log.strip().splitlines() or [''])[-1][:200]})")
            held(srv, cm)
            waits(srv, cm)
            together(srv, cm)
    finally:
        subprocess.run(["docker", "rm", "-f", srv.name], capture_output=True)
        for f in (usersd, envfile):
            os.unlink(f)
        os.rmdir(work)
    print(f"\n{len(P.failures)} failure(s)")
    return 1 if P.failures else 0


if __name__ == "__main__":
    sys.exit(main())
