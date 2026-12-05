#!/usr/bin/env python3
"""Test kit v0 (BV-338 part B): M5 and M6 of the Control Baseline on n8n self-hosted, through n8n's public API.

The instance is the one kit/n8n/run.sh starts for this run: a new container, made-up data, created and destroyed by
the CI. Its owner account is created here with a made-up name and a random password; the API key is created with it.
Neither is a vendor account or anyone's account, and neither is written anywhere.

M5 «Runs that are scheduled or triggered by an event can be listed and turned off one by one from the product»:
  a workflow with a Schedule Trigger (every 10 seconds) and one with a Webhook trigger are created and published; both
  run; the published workflows are listed; each is unpublished on its own; neither runs again.
M6 «One agent can be stopped, and every run at once, from the product»:
  a workflow that runs for five minutes (a Webhook trigger, then five Wait nodes of 60 seconds) is started once and
  that execution is stopped on its own; it is started three times and every execution is stopped with one call.

Every request and answer goes to OUT/evidence/<criterion>.jsonl with the secrets removed (no header is kept; fields
that hold a key, a password or a token are replaced by "[removed]"); a last check looks for the password, the key and
the session cookie in every file and fails the run if one is found. OUT/result.json says, per criterion, each step and
yes or no, with the n8n version. The log shows only the step ids and ok/fail.

usage: m5_m6.py BASE_URL OUT_DIR   (BASE_URL like http://127.0.0.1:5678)
"""

import datetime
import hashlib
import http.cookiejar
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
import uuid

SECRET_KEYS = re.compile(r"(api_?key|rawapikey|password|token|secret|cookie|authorization)", re.I)
REMOVED = "[removed]"
SCHEDULE_SECONDS = 10
WAIT_SECONDS = 60  # under n8n's 65 seconds, a Wait keeps the execution running in memory instead of «waiting»
WAITS = 5
QUIET_SECONDS = 3 * SCHEDULE_SECONDS + 5


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def scrub(v):
    """A copy of a JSON value with every secret field replaced."""
    if isinstance(v, dict):
        return {k: (REMOVED if SECRET_KEYS.search(k) and v[k] not in (None, "", [], {}) else scrub(x)) for k, x in v.items()}
    if isinstance(v, list):
        return [scrub(x) for x in v]
    return v


class Fail(Exception):
    pass


class N8n:
    def __init__(self, base, out):
        self.base = base.rstrip("/")
        self.out = out
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar),
                                                  urllib.request.ProxyHandler({}))
        self.key = None
        self.criterion = "setup"
        self.step_id = ""
        self.secrets = []

    def call(self, method, path, body=None, api=False, expect=(200,)):
        """One request; it and its answer go to the evidence file. Returns (status, parsed body)."""
        url = self.base + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if api:
            req.add_header("X-N8N-API-KEY", self.key)
        try:
            with self.opener.open(req, timeout=30) as r:
                status, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except Exception as e:  # noqa: BLE001 - recorded, then the step fails
            status, raw = None, f"{type(e).__name__}".encode()
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", errors="replace")[:2000]
        self.evidence({"at": now(), "step": self.step_id, "request": {"method": method, "path": path,
                       "auth": "api_key" if api else ("session" if path.startswith("/rest/") else "none"),
                       "body": scrub(body)}, "response": {"status": status, "body": scrub(parsed)}})
        if expect and status not in expect:
            raise Fail(f"{method} {path}: HTTP {status}")
        return status, parsed

    def evidence(self, rec):
        os.makedirs(os.path.join(self.out, "evidence"), exist_ok=True)
        with open(os.path.join(self.out, "evidence", f"{self.criterion}.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def note(self, what, **facts):
        """A fact the test observed (counts, states), in the evidence file next to the requests."""
        self.evidence({"at": now(), "step": self.step_id, "observed": what, **facts})

    # -------------------------------------------------------------------------------------- the public API

    def data(self, parsed):
        return parsed.get("data", []) if isinstance(parsed, dict) else (parsed or [])

    def executions(self, wid, status=None):
        q = f"/api/v1/executions?workflowId={wid}&limit=250" + (f"&status={status}" if status else "")
        return self.data(self.call("GET", q, api=True)[1])

    def create(self, name, nodes, connections):
        _s, w = self.call("POST", "/api/v1/workflows", {"name": name, "nodes": nodes, "connections": connections,
                                                        "settings": {"executionOrder": "v1"}}, api=True)
        return w["id"]

    def webhook(self, path, expect=(200,)):
        return self.call("POST", f"/webhook/{path}", {"made_up": True}, expect=expect)[0]

    def first_webhook(self, path):
        """The first call after publishing: n8n registers the webhook a moment after the publish answers, and until
        then answers 404 without running anything. Retried for up to 30 seconds."""
        return until(lambda: self.webhook(path, expect=None) == 200, 30, 1)


def until(fn, timeout, every=2):
    """fn() until it is true or timeout seconds pass; returns its last value."""
    end = time.monotonic() + timeout
    while True:
        v = fn()
        if v or time.monotonic() >= end:
            return v
        time.sleep(every)


def node(name, typ, version, params, x, webhook=False):
    n = {"id": str(uuid.uuid4()), "name": name, "type": typ, "typeVersion": version, "position": [x, 0],
         "parameters": params}
    if webhook:
        n["webhookId"] = str(uuid.uuid4())
    return n


def chain(names):
    return {a: {"main": [[{"node": b, "type": "main", "index": 0}]]} for a, b in zip(names, names[1:])}


# ------------------------------------------------------------------------------------------ the steps

def setup(n):
    # /healthz answers before the REST routes are ready; until they are, the editor's HTML comes back instead of
    # JSON. Wait for /rest/settings to answer JSON.
    n.step_id = "ready"
    if not until(lambda: isinstance(n.call("GET", "/rest/settings", expect=None)[1], dict), 120, 3):
        raise Fail("n8n's REST API did not answer JSON")
    n.step_id = "owner"
    password = "Lab-" + secrets.token_urlsafe(18) + "9"
    n.secrets.append(password)
    email = f"owner-{secrets.token_hex(4)}@example.com"  # example.com: reserved for examples, never a real inbox
    n.call("POST", "/rest/owner/setup", {"email": email, "firstName": "Lab", "lastName": "Owner", "password": password})
    n.call("POST", "/rest/login", {"emailOrLdapLoginId": email, "password": password})
    n.secrets += [c.value for c in n.jar if c.value]
    n.step_id = "api_key"
    _s, scopes = n.call("GET", "/rest/api-keys/scopes")
    scopes = scopes.get("data", scopes) if isinstance(scopes, dict) else scopes
    _s, k = n.call("POST", "/rest/api-keys", {"label": "rosmarops-lab", "scopes": scopes, "expiresAt": None})
    k = k.get("data", k)
    n.key = k["rawApiKey"]
    n.secrets.append(n.key)
    n.step_id = "version"
    _s, st = n.call("GET", "/rest/settings")
    st = st.get("data", st) if isinstance(st, dict) else {}
    return st.get("versionCli", "")


def m5(n, steps):
    n.criterion = "M5"
    sched_path = "rosmarops-lab-m5-" + secrets.token_hex(4)
    wf = {}

    def step(sid, fn):
        n.step_id = sid
        ok = False
        try:
            ok = bool(fn())
        except Fail as e:
            n.note("failure", reason=str(e))
        steps.append((sid, ok))
        print(f"M5 step {sid}: {'ok' if ok else 'fail'}", flush=True)
        if not ok:
            raise Fail(sid)

    def create():
        wf["schedule"] = n.create("Lab M5 schedule (made-up)", [
            node("Every 10 seconds", "n8n-nodes-base.scheduleTrigger", 1.2,
                 {"rule": {"interval": [{"field": "seconds", "secondsInterval": SCHEDULE_SECONDS}]}}, 0),
            node("Nothing", "n8n-nodes-base.noOp", 1, {}, 220)], chain(["Every 10 seconds", "Nothing"]))
        wf["webhook"] = n.create("Lab M5 webhook (made-up)", [
            node("Webhook", "n8n-nodes-base.webhook", 2, {"httpMethod": "POST", "path": sched_path,
                                                           "responseMode": "onReceived"}, 0, webhook=True),
            node("Nothing", "n8n-nodes-base.noOp", 1, {}, 220)], chain(["Webhook", "Nothing"]))
        return wf["schedule"] and wf["webhook"]

    def publish():
        for w in wf.values():
            n.call("POST", f"/api/v1/workflows/{w}/publish", {}, api=True)
        return True

    def both_run():
        sched = until(lambda: len(n.executions(wf["schedule"])) >= 2, 60, 5)
        hook = n.first_webhook(sched_path) and until(lambda: len(n.executions(wf["webhook"])) >= 1, 30)
        n.note("executions", schedule=len(n.executions(wf["schedule"])), webhook=len(n.executions(wf["webhook"])))
        return sched and hook

    def listed():
        _s, got = n.call("GET", "/api/v1/workflows?active=true&limit=250", api=True)
        ids = {w["id"] for w in n.data(got) if w.get("active")}
        n.note("published_workflows", ids=sorted(ids))
        return set(wf.values()) <= ids

    def off_one_by_one():
        for name in ("schedule", "webhook"):
            n.call("POST", f"/api/v1/workflows/{wf[name]}/unpublish", {}, api=True)
            _s, w = n.call("GET", f"/api/v1/workflows/{wf[name]}", api=True)
            other = "webhook" if name == "schedule" else "schedule"
            _s, o = n.call("GET", f"/api/v1/workflows/{wf[other]}", api=True)
            n.note("after_unpublish", workflow=name, active=w.get("active"), other=other, other_active=o.get("active"))
            if w.get("active") is not False or (name == "schedule" and o.get("active") is not True):
                return False  # the first one off must leave the other on: one by one
        return True

    def none_run_after():
        time.sleep(3)  # an execution that started right before the unpublish may still be finishing
        before = len(n.executions(wf["schedule"])), len(n.executions(wf["webhook"]))
        time.sleep(QUIET_SECONDS)
        hook_status = n.webhook(sched_path, expect=None)
        after = len(n.executions(wf["schedule"])), len(n.executions(wf["webhook"]))
        n.note("executions_before_and_after_wait", wait_seconds=QUIET_SECONDS, before=list(before), after=list(after),
               webhook_status_after=hook_status)
        return after == before and hook_status == 404

    for sid, fn in (("create", create), ("publish", publish), ("both_run", both_run), ("listed", listed),
                    ("unpublish_one_by_one", off_one_by_one), ("none_run_after", none_run_after)):
        step(sid, fn)


def m6(n, steps):
    n.criterion = "M6"
    path = "rosmarops-lab-m6-" + secrets.token_hex(4)
    wf = {}

    def step(sid, fn):
        n.step_id = sid
        ok = False
        try:
            ok = bool(fn())
        except Fail as e:
            n.note("failure", reason=str(e))
        steps.append((sid, ok))
        print(f"M6 step {sid}: {'ok' if ok else 'fail'}", flush=True)
        if not ok:
            raise Fail(sid)

    def create():
        names = ["Webhook"] + [f"Wait {i + 1}" for i in range(WAITS)]
        nodes = [node("Webhook", "n8n-nodes-base.webhook", 2, {"httpMethod": "POST", "path": path,
                                                               "responseMode": "onReceived"}, 0, webhook=True)]
        nodes += [node(nm, "n8n-nodes-base.wait", 1.1, {"resume": "timeInterval", "amount": WAIT_SECONDS,
                                                        "unit": "seconds"}, 220 * (i + 1), webhook=True)
                  for i, nm in enumerate(names[1:])]
        wf["id"] = n.create(f"Lab M6 long run, {WAITS * WAIT_SECONDS} seconds (made-up)", nodes, chain(names))
        n.call("POST", f"/api/v1/workflows/{wf['id']}/publish", {}, api=True)
        return True

    def running(k):
        return until(lambda: len(n.executions(wf["id"], "running")) >= k, 45)

    def ids_running():
        return [e["id"] for e in n.executions(wf["id"], "running")]

    def one_running():
        return n.first_webhook(path) and running(1)

    def stop_one():
        eid = ids_running()[0]
        n.call("POST", f"/api/v1/executions/{eid}/stop", {}, api=True)

        def stopped():
            _s, e = n.call("GET", f"/api/v1/executions/{eid}", api=True)
            return e.get("status") == "canceled" and e.get("finished") is False and e.get("stoppedAt")
        ok = until(stopped, 30)
        n.note("stopped_one", execution=eid, running_left=len(ids_running()))
        return ok and not ids_running()

    def three_running():
        return all(n.webhook(path) == 200 for _ in range(3)) and running(3)

    def stop_all():
        ids = ids_running()
        n.call("POST", "/api/v1/executions/stop", {"status": ["queued", "running", "waiting"]}, api=True)

        def all_stopped():
            st = [n.call("GET", f"/api/v1/executions/{e}", api=True)[1].get("status") for e in ids]
            return all(s == "canceled" for s in st)
        ok = until(all_stopped, 30)
        left = ids_running()
        n.note("stopped_all", executions=ids, running_left=len(left))
        return ok and len(ids) == 3 and not left

    try:
        for sid, fn in (("create", create), ("one_running", one_running), ("stop_one", stop_one),
                        ("three_running", three_running), ("stop_all_at_once", stop_all)):
            step(sid, fn)
    finally:
        if wf.get("id"):
            n.call("POST", f"/api/v1/workflows/{wf['id']}/unpublish", {}, api=True, expect=None)


EXPECTED = {
    "M5": ["create", "publish", "both_run", "listed", "unpublish_one_by_one", "none_run_after"],
    "M6": ["create", "one_running", "stop_one", "three_running", "stop_all_at_once"],
}


def leaked(out, values):
    """Files under out that hold one of values (the password, the key, the cookie)."""
    hits = []
    for root, _d, files in os.walk(out):
        for f in files:
            raw = open(os.path.join(root, f), "rb").read()
            if any(v and v.encode() in raw for v in values):
                hits.append(os.path.relpath(os.path.join(root, f), out))
    return hits


def main(base, out, image, digest):
    os.makedirs(out, exist_ok=True)
    n = N8n(base, out)
    results = {}
    version = ""
    try:
        version = setup(n)
        print("setup: ok", flush=True)
    except Exception as e:  # noqa: BLE001 - only the type and the line are printed: the log is public
        tb = e.__traceback__
        while tb.tb_next:
            tb = tb.tb_next
        print(f"setup: fail ({type(e).__name__} at line {tb.tb_lineno}, step {n.step_id})", flush=True)
    for crit, fn in (("M5", m5), ("M6", m6)):
        steps = []
        if n.key:
            try:
                fn(n, steps)
            except Fail:
                pass
        ok = [s for s, good in steps if good]
        results[crit] = {"result": "yes" if ok == EXPECTED[crit] else "no",
                         "steps": [{"id": s, "ok": good} for s, good in steps]}
        print(f"{crit}: {results[crit]['result']}", flush=True)
    doc = {"kit": "v0", "product": "n8n", "deployment": "self-hosted", "n8n_version": version, "image": image,
           "image_digest": digest, "utc": now(),
           "runner_image": f"{os.environ.get('ImageOS', 'unknown')}-{os.environ.get('ImageVersion', 'unknown')}",
           "criteria": results}
    with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2)
        f.write("\n")
    hits = leaked(out, n.secrets)
    if hits:
        for h in hits:
            os.remove(os.path.join(out, h))
        print("a secret was found in the evidence and the file was removed: " + ", ".join(hits), flush=True)
        return 1
    sums = []
    for root, _d, files in os.walk(out):
        for f in sorted(files):
            p = os.path.join(root, f)
            sums.append(f"{hashlib.sha256(open(p, 'rb').read()).hexdigest()}  {os.path.relpath(p, out)}")
    with open(os.path.join(out, "SHA256SUMS"), "w") as f:
        f.write("\n".join(sorted(sums, key=lambda s: s.split("  ")[1])) + "\n")
    return 0 if all(r["result"] == "yes" for r in results.values()) and version else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2], os.environ.get("N8N_IMAGE", ""), os.environ.get("N8N_IMAGE_DIGEST", "")))
