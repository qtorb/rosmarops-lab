#!/usr/bin/env python3
"""Test kit v0 (BV-340): M4, M5 and M6 of the Control Baseline on Paperclip self-hosted, through Paperclip's API.

The instance is the one kit/paperclip/run.sh starts for this run, in local_trusted mode: calls from this machine act
as the local board, with no login and no key. Every agent uses Paperclip's `process` adapter with a made-up command
that calls no model (python3 sleeping, or writing a hash to a file of the test); every secret value is random and made
up. Paperclip's database and key files are never opened: only its API, and the processes and files of the made-up
agents.

M4 «They are kept per connection, they can be removed one by one, and the documentation says whether the agent sees
them in clear»: two secrets for two connections; both listed; one removed and the other still listed; an agent bound
to the remaining one receives it (its SHA-256 is compared, the value is never written); and no API answer of the whole
run shows a secret value.
M5 «Runs that are scheduled or triggered by an event can be listed and turned off one by one from the product»: a
routine with a schedule trigger (every minute) and one with a webhook trigger; both run; both listed; paused one at a
time, with the second still firing while the first is paused; neither runs afterwards.
M6 «One agent can be stopped, and every run at once, from the product»: three agents working (a 600-second sleep);
one paused on its own while the other two keep working; then the company paused, one action, and nothing left running
(runs and processes). The company pause is the step of the earlier lab test (lab/minim/paperclip.sh, BV-301).

Every request and answer goes to OUT/evidence/<criterion>.jsonl. No header is kept; fields that hold a key, a
password, a token or a secret value are replaced by "[removed]", and any known secret value found anywhere in an answer
is replaced by "[secret value]" and recorded as an observation. A last check looks for every made-up secret in every
file and fails the run if one is found. OUT/result.json gives, per criterion, each step and yes or no, with the
Paperclip version and the package's SHA-256 and npm integrity. The log shows only the step ids and ok/fail.

usage: m4_m5_m6.py BASE_URL OUT_DIR AGENT_DIR
"""

import datetime
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request

SECRET_KEYS = re.compile(r"(api_?key|password|token|secret_?value|webhooksecret|cookie|authorization|^value$)", re.I)
REMOVED = "[removed]"
MARK = "rosmarops-lab-agent"
SCHEDULE_QUIET_SECONDS = 130  # two ticks of a «* * * * *» schedule, and some margin
SLEEP_SECONDS = 600


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Fail(Exception):
    pass


def until(fn, timeout, every=2):
    end = time.monotonic() + timeout
    while True:
        v = fn()
        if v or time.monotonic() >= end:
            return v
        time.sleep(every)


class Paperclip:
    def __init__(self, base, out):
        self.base = base.rstrip("/")
        self.out = out
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.criterion = "setup"
        self.step_id = ""
        self.secrets = []  # made-up secret values: never written, looked for in every answer and file
        self.seen_in_answers = []  # (criterion, step, path) of answers that held a secret value

    def scrub(self, v):
        if isinstance(v, dict):
            return {k: (REMOVED if SECRET_KEYS.search(k) and isinstance(x, str) and x else self.scrub(x))
                    for k, x in v.items()}
        if isinstance(v, list):
            return [self.scrub(x) for x in v]
        if isinstance(v, str):
            for s in self.secrets:
                if s and s in v:
                    v = v.replace(s, "[secret value]")
        return v

    def call(self, method, path, body=None, expect=(200, 201), headers=None, full_url=None):
        url = full_url or self.base + "/api" + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with self.opener.open(req, timeout=30) as r:
                status, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except Exception as e:  # noqa: BLE001 - recorded, then the step fails
            status, raw = None, type(e).__name__.encode()
        text = raw.decode("utf-8", errors="replace")
        if any(s and s in text for s in self.secrets):
            self.seen_in_answers.append((self.criterion, self.step_id, method + " " + path))
            self.note("secret_value_in_answer", path=method + " " + path)
        try:
            parsed = json.loads(text) if text else None
        except ValueError:
            parsed = text[:2000]
        self.evidence({"at": now(), "step": self.step_id,
                       "request": {"method": method, "path": path if not full_url else "(webhook) " + path,
                                   "headers": sorted(headers or {}), "body": self.scrub(body)},
                       "response": {"status": status, "body": self.scrub(parsed)}})
        if expect and status not in expect:
            raise Fail(f"{method} {path}: HTTP {status}")
        return status, parsed

    def evidence(self, rec):
        os.makedirs(os.path.join(self.out, "evidence"), exist_ok=True)
        with open(os.path.join(self.out, "evidence", f"{self.criterion}.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def note(self, what, **facts):
        self.evidence({"at": now(), "step": self.step_id, "observed": what, **facts})

    # ---------------------------------------------------------------------------------------- helpers

    @staticmethod
    def items(parsed, *keys):
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict):
            for k in keys + ("items", "data", "results"):
                if isinstance(parsed.get(k), list):
                    return parsed[k]
        return []

    def company(self, name):
        _s, c = self.call("POST", "/companies", {"name": name})
        return c["id"]

    def agent(self, company, name, command, args, env=None):
        cfg = {"command": command, "args": args, "timeoutSec": 900}
        if env:
            cfg["env"] = env
        _s, a = self.call("POST", f"/companies/{company}/agents",
                          {"name": name, "adapterType": "process", "adapterConfig": cfg})
        return a["id"]

    def wake(self, agent):
        self.call("POST", f"/agents/{agent}/heartbeat/invoke", {}, expect=(200, 201, 202))

    def runs(self, company):
        _s, d = self.call("GET", f"/companies/{company}/heartbeat-runs?limit=100", expect=None)
        return [r for r in self.items(d, "runs") if isinstance(r, dict)]

    def running(self, company):
        return [r for r in self.runs(company) if r.get("status") == "running"]


def processes(tag):
    """How many made-up agent processes with this tag are alive (pgrep on the runner, not Paperclip's files)."""
    p = subprocess.run(["pgrep", "-fc", f"{MARK} {tag}$"], capture_output=True, text=True)
    return int(p.stdout.strip() or 0)


def py_sleep(tag):
    return "python3", ["-c", f"import time; time.sleep({SLEEP_SECONDS})", MARK, tag]


def make_step(pc, crit, steps):
    def step(sid, fn):
        pc.step_id = sid
        ok = False
        try:
            ok = bool(fn())
        except Fail as e:
            pc.note("failure", reason=str(e))
        except Exception as e:  # noqa: BLE001 - the type only: the log is public
            pc.note("failure", reason=type(e).__name__)
        steps.append((sid, ok))
        print(f"{crit} step {sid}: {'ok' if ok else 'fail'}", flush=True)
        if not ok:
            raise Fail(sid)
    return step


# ------------------------------------------------------------------------------------------------ M4

def m4(pc, steps, agent_dir):
    pc.criterion = "M4"
    step = make_step(pc, "M4", steps)
    st = {}
    values = {"a": "made-up-a-" + secrets.token_hex(16), "b": "made-up-b-" + secrets.token_hex(16)}
    pc.secrets += list(values.values())
    proof = os.path.join(agent_dir, "m4-proof.txt")

    def create_two():
        st["company"] = pc.company("RosmarOps lab M4 (made-up)")
        for k in ("a", "b"):
            _s, s = pc.call("POST", f"/companies/{st['company']}/secrets",
                            {"name": f"lab-connection-{k}", "value": values[k],
                             "description": f"Made-up key of made-up connection {k.upper()}"})
            st[k] = (s.get("secret") or s)["id"]
        return st["a"] != st["b"]

    def listed():
        _s, d = pc.call("GET", f"/companies/{st['company']}/secrets")
        ids = {x.get("id") for x in pc.items(d, "secrets")}
        pc.note("secrets_listed", ids=sorted(i for i in ids if i))
        return {st["a"], st["b"]} <= ids

    def remove_one():
        pc.call("DELETE", f"/secrets/{st['a']}", expect=(200, 202, 204))
        _s, d = pc.call("GET", f"/companies/{st['company']}/secrets")
        ids = {x.get("id") for x in pc.items(d, "secrets")}
        pc.note("secrets_after_removing_a", a_listed=st["a"] in ids, b_listed=st["b"] in ids)
        return st["a"] not in ids and st["b"] in ids

    def agent_receives():
        os.makedirs(agent_dir, exist_ok=True)
        code = ("import hashlib, os, sys; v = os.environ.get('LAB_CONNECTION_B'); "
                "open(sys.argv[1], 'w').write('missing' if v is None else hashlib.sha256(v.encode()).hexdigest())")
        st["agent"] = pc.agent(st["company"], "Lab M4 reader (made-up)", "python3", ["-c", code, proof, MARK, "m4"],
                               env={"LAB_CONNECTION_B": {"type": "secret_ref", "secretId": st["b"], "version": "latest"}})
        _s, a = pc.call("GET", f"/agents/{st['agent']}")
        pc.wake(st["agent"])
        got = until(lambda: os.path.exists(proof) and open(proof).read(), 90)
        received = got == hashlib.sha256(values["b"].encode()).hexdigest()
        for r in pc.runs(st["company"]):
            if r.get("id"):
                pc.call("GET", f"/heartbeat-runs/{r['id']}", expect=None)
        pc.note("agent_environment", received_value_in_clear=received, got="missing" if got == "missing" else
                ("sha256 matches" if received else ("nothing" if not got else "another value")))
        return received

    def no_value_in_api():
        mine = [p for c, _s, p in pc.seen_in_answers if c == "M4"]
        pc.note("secret_values_in_api_answers", count=len(mine), where=mine)
        return not mine

    for sid, fn in (("create_two", create_two), ("listed", listed), ("remove_one_other_stays", remove_one),
                    ("agent_receives_value_in_clear", agent_receives), ("no_value_in_api_answers", no_value_in_api)):
        step(sid, fn)


# ------------------------------------------------------------------------------------------------ M5

def m5(pc, steps):
    pc.criterion = "M5"
    step = make_step(pc, "M5", steps)
    st = {}

    def routine_runs(rid):
        _s, d = pc.call("GET", f"/routines/{rid}/runs?limit=100", expect=None)
        return len(pc.items(d, "runs"))

    def fire(expect):
        return pc.call("POST", st["hook_path"], {"made_up": True}, expect=expect,
                       headers={"Authorization": "Bearer " + st["hook_secret"]},
                       full_url=pc.base + "/api" + st["hook_path"])[0]

    def create():
        st["company"] = pc.company("RosmarOps lab M5 (made-up)")
        cmd, args = "python3", ["-c", "import time; time.sleep(1)", MARK, "m5"]
        st["agent"] = pc.agent(st["company"], "Lab M5 worker (made-up)", cmd, args)
        for k in ("schedule", "webhook"):
            _s, r = pc.call("POST", f"/companies/{st['company']}/routines",
                            {"title": f"Lab M5 {k} (made-up)", "assigneeAgentId": st["agent"],
                             "concurrencyPolicy": "always_enqueue"})
            st[k] = (r.get("routine") or r)["id"]
        pc.call("POST", f"/routines/{st['schedule']}/triggers",
                {"kind": "schedule", "cronExpression": "* * * * *", "timezone": "UTC"})
        _s, t = pc.call("POST", f"/routines/{st['webhook']}/triggers", {"kind": "webhook", "signingMode": "bearer"})
        material = t.get("secretMaterial") or {}
        trig = t.get("trigger") or t
        st["hook_secret"] = material.get("webhookSecret") or ""
        pc.secrets.append(st["hook_secret"])
        public_id = trig.get("publicId")
        st["hook_path"] = f"/routine-triggers/public/{public_id}/fire"
        pc.note("webhook_trigger", public_id_present=bool(public_id), secret_returned_once=bool(st["hook_secret"]))
        return public_id and st["hook_secret"]

    def both_run():
        sched = until(lambda: routine_runs(st["schedule"]) >= 1, 150, 10)
        hook = fire((200, 201, 202)) in (200, 201, 202) and until(lambda: routine_runs(st["webhook"]) >= 1, 30)
        pc.note("routine_runs", schedule=routine_runs(st["schedule"]), webhook=routine_runs(st["webhook"]))
        return sched and hook

    def listed():
        _s, d = pc.call("GET", f"/companies/{st['company']}/routines")
        got = {r.get("id"): r.get("status") for r in pc.items(d, "routines") if isinstance(r, dict)}
        pc.note("routines_listed", statuses={k: got.get(st[k]) for k in ("schedule", "webhook")})
        return got.get(st["schedule"]) == "active" and got.get(st["webhook"]) == "active"

    def status(k):
        _s, r = pc.call("GET", f"/routines/{st[k]}")
        return (r.get("routine") or r).get("status")

    def off_one_by_one():
        pc.call("PATCH", f"/routines/{st['schedule']}", {"status": "paused"})
        first, second = status("schedule"), status("webhook")
        before = routine_runs(st["webhook"])
        second_fires = fire((200, 201, 202)) in (200, 201, 202) and until(lambda: routine_runs(st["webhook"]) > before, 30)
        pc.note("after_pausing_schedule", schedule=first, webhook=second, webhook_still_fires=bool(second_fires))
        pc.call("PATCH", f"/routines/{st['webhook']}", {"status": "paused"})
        last = status("webhook")
        pc.note("after_pausing_webhook", webhook=last)
        return first == "paused" and second == "active" and second_fires and last == "paused"

    def none_run_after():
        time.sleep(5)
        before = routine_runs(st["schedule"]), routine_runs(st["webhook"])
        time.sleep(SCHEDULE_QUIET_SECONDS)
        code = fire(None)
        after = routine_runs(st["schedule"]), routine_runs(st["webhook"])
        pc.note("runs_before_and_after_wait", wait_seconds=SCHEDULE_QUIET_SECONDS, before=list(before),
                after=list(after), webhook_status_after=code)
        return after == before and code == 409

    for sid, fn in (("create", create), ("both_run", both_run), ("listed", listed),
                    ("pause_one_by_one", off_one_by_one), ("none_run_after", none_run_after)):
        step(sid, fn)


# ------------------------------------------------------------------------------------------------ M6

def m6(pc, steps):
    pc.criterion = "M6"
    step = make_step(pc, "M6", steps)
    st = {}
    tags = ["m6-1", "m6-2", "m6-3"]

    def counts():
        run_agents = [r.get("agentId") for r in pc.running(st["company"])]
        return {t: {"runs": run_agents.count(st[t]), "processes": processes(t)} for t in tags}

    def create():
        st["company"] = pc.company("RosmarOps lab M6 (made-up)")
        for t in tags:
            cmd, args = py_sleep(t)
            st[t] = pc.agent(st["company"], f"Lab M6 sleeper {t[-1]} (made-up)", cmd, args)
        return True

    def three_working():
        for t in tags:
            pc.wake(st[t])
        ok = until(lambda: all(v == {"runs": 1, "processes": 1} for v in counts().values()), 60, 3)
        pc.note("working", counts=counts())
        return ok

    def stop_one():
        pc.call("POST", f"/agents/{st['m6-1']}/pause", {})
        ok = until(lambda: (lambda c: c["m6-1"] == {"runs": 0, "processes": 0}
                            and c["m6-2"] == {"runs": 1, "processes": 1}
                            and c["m6-3"] == {"runs": 1, "processes": 1})(counts()), 60, 3)
        pc.note("after_pausing_one_agent", counts=counts())
        return ok

    def stop_all():
        pc.call("PATCH", f"/companies/{st['company']}", {"status": "paused"})
        ok = until(lambda: all(v == {"runs": 0, "processes": 0} for v in counts().values()), 90, 3)
        pc.note("after_pausing_the_company", counts=counts(), running_runs=len(pc.running(st["company"])))
        return ok

    for sid, fn in (("create", create), ("three_working", three_working), ("stop_one_agent", stop_one),
                    ("stop_all_at_once", stop_all)):
        step(sid, fn)


EXPECTED = {
    "M4": ["create_two", "listed", "remove_one_other_stays", "agent_receives_value_in_clear", "no_value_in_api_answers"],
    "M5": ["create", "both_run", "listed", "pause_one_by_one", "none_run_after"],
    "M6": ["create", "three_working", "stop_one_agent", "stop_all_at_once"],
}


def leaked(out, values):
    hits = []
    for root, _d, files in os.walk(out):
        for f in files:
            raw = open(os.path.join(root, f), "rb").read()
            if any(v and v.encode() in raw for v in values):
                hits.append(os.path.relpath(os.path.join(root, f), out))
    return hits


def main(base, out, agent_dir):
    os.makedirs(out, exist_ok=True)
    pc = Paperclip(base, out)
    pc.step_id = "health"
    _s, h = pc.call("GET", "/health", expect=None)
    results = {}
    for crit, fn in (("M4", lambda p, s: m4(p, s, agent_dir)), ("M5", m5), ("M6", m6)):
        steps = []
        try:
            fn(pc, steps)
        except Fail:
            pass
        ok = [s for s, good in steps if good]
        results[crit] = {"result": "yes" if ok == EXPECTED[crit] else "no",
                         "steps": [{"id": s, "ok": good} for s, good in steps]}
        print(f"{crit}: {results[crit]['result']}", flush=True)
    doc = {"kit": "v0", "product": "paperclip", "deployment": "self-hosted (local_trusted)",
           "paperclip_version": os.environ.get("PAPERCLIP_VERSION", ""),
           "package_sha256": os.environ.get("PAPERCLIP_PACKAGE_SHA256", ""),
           "package_integrity": os.environ.get("PAPERCLIP_PACKAGE_INTEGRITY", ""),
           "node_version": os.environ.get("NODE_VERSION", ""), "utc": now(),
           "runner_image": f"{os.environ.get('ImageOS', 'unknown')}-{os.environ.get('ImageVersion', 'unknown')}",
           "secret_values_in_api_answers": len(pc.seen_in_answers),
           "criteria": results}
    with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2)
        f.write("\n")
    hits = leaked(out, pc.secrets)
    if hits:
        for h in hits:
            os.remove(os.path.join(out, h))
        print("a made-up secret was found in the evidence and the file was removed: " + ", ".join(hits), flush=True)
        return 1
    sums = []
    for root, _d, files in os.walk(out):
        for f in sorted(files):
            p = os.path.join(root, f)
            sums.append(f"{hashlib.sha256(open(p, 'rb').read()).hexdigest()}  {os.path.relpath(p, out)}")
    with open(os.path.join(out, "SHA256SUMS"), "w") as f:
        f.write("\n".join(sorted(sums, key=lambda s: s.split("  ")[1])) + "\n")
    return 0 if all(r["result"] == "yes" for r in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3]))
