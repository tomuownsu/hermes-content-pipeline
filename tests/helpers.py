"""Shared test helpers: load the plugin modules from files and fake the Executor. No network, no Instagram."""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def fresh_store():
    """store.py on a throwaway SQLite file."""
    s = load("cp_test_store", "store.py")
    d = Path(tempfile.mkdtemp(prefix="cp-test-"))
    s._db_path = lambda: d / "posts.db"
    s.PUBLISHERS.clear()
    return s


def ok(value):
    """What mcp__executor__execute returns on success (as seen from somed's getLimit call)."""
    return json.dumps({"result": json.dumps({"status": "completed", "execution": {"ok": True, "value": value,
                                                                                    "toolCalls": []}, "unavailableApps": []})})


def fail(message):
    return json.dumps({"result": json.dumps({"status": "completed", "execution": {"ok": False, "error": {"message": message}}})})


class FakeExecutor:
    """Records every call; answers from scripted handlers. ``dispatch`` has the registry's signature."""

    def __init__(self, quota_used=0, recent=None, status_seq=None, publish=None, create_fail=None,
                 trial_mode="reject_create", trial_key="trial_params", insights=None, bad_metrics=()):
        self.calls = []
        self.quota_used = quota_used
        self.recent = list(recent or [])
        self.status_seq = list(status_seq or [])
        self.publish = publish  # None = succeed; "error" = fail without posting; "error_but_live" = fail after posting
        self.create_fail = create_fail
        self.n = 0
        self.live = []
        # trial_mode: how Instagram reacts to an INVALID graduation_strategy that reaches it.
        #   reject_create | reject_status | drop (Executor drops the field) | unrelated (some other error)
        self.trial_mode, self.trial_key = trial_mode, trial_key
        self.probe_containers = set()
        self.insights = insights or {}
        self.bad_metrics = set(bad_metrics)

    def dispatch(self, tool, args):
        assert tool == "mcp__executor__execute", tool
        code = args["code"]
        if code.startswith('return await tools["instagram-unified-login"].'):
            assert 'acc_11237d52-84ad-4b96-ba1b-c888514f0296' in code
            code = code.replace('tools["instagram-unified-login"].', "tools.instagram.", 1)
        assert code.startswith("return await tools.") and code.endswith(");")
        path, rest = code[len("return await "):].split("(", 1)
        payload = json.loads(rest[:-2])
        self.calls.append((path, payload))
        inp, acc = payload["input"], payload["accountId"]
        short = path.removeprefix("tools.instagram.")
        if short == "profile.get":
            return ok({"username": "quantivizedsystems"})
        if short == "publishing.getLimit":
            return ok({"data": [{"quota_usage": self.quota_used, "config": {"quota_total": 100, "quota_duration": 86400}}]})
        if short == "media.list":
            return ok({"data": [dict(r) for r in self.recent + self.live]})
        if short == "publishing.createContainer":
            if self.create_fail:
                return fail(self.create_fail)
            probe = any(isinstance(v, dict) and "NOT_A_STRATEGY_PROBE" in v.values() for v in inp.values())
            if probe:
                forwarded = self.trial_key in inp and self.trial_mode != "drop"
                if self.trial_mode == "unrelated":
                    return fail("Media download has failed. The media URI doesn't meet our requirements.")
                if forwarded and self.trial_mode == "reject_create":
                    return fail("(#100) Invalid parameter: trial_params.graduation_strategy must be MANUAL or SS_PERFORMANCE")
                self.n += 1
                if forwarded and self.trial_mode == "reject_status":
                    self.probe_containers.add(f"c{self.n}")
                return ok({"id": f"c{self.n}"})
            self.n += 1
            return ok({"id": f"c{self.n}"})
        if short == "publishing.getContainerStatus":
            if inp["containerId"] in self.probe_containers:
                return ok({"status_code": "ERROR", "status": "Invalid trial_params graduation_strategy", "id": inp["containerId"]})
            st = self.status_seq.pop(0) if self.status_seq else "FINISHED"
            text = {"FINISHED": "Finished: Media has been uploaded and it is ready to be published."}.get(st, st)
            return ok({"id": inp["containerId"], "status": text, "status_code": st})  # flat, as seen live
        if short == "media.insights":
            names = inp["metric"].split(",")
            if self.bad_metrics & set(names):
                return fail(f"(#100) metric[0] must be one of the following values: views, reach (got {inp['metric']})")
            return ok({"data": [{"name": n, "period": "lifetime", "values": [{"value": self.insights[n]}], "id": f"{inp['mediaId']}/insights/{n}/lifetime"}
                                for n in names if n in self.insights]})
        if short == "publishing.publish":
            parent = inp["containerId"]
            caption = next((p["input"].get("caption") for pth, p in reversed(self.calls)
                            if pth.endswith("createContainer") and p["input"].get("caption") is not None), "")
            if self.publish in ("error_but_live", None):
                self.live.append({"id": "m1", "caption": caption, "permalink": "https://www.instagram.com/p/LIVE1/"})
            if self.publish == "error":
                return fail("timeout")
            if self.publish == "error_but_live":
                return json.dumps({"error": "Tool execution failed: TimeoutError"})
            return ok({"id": "m1", "container": parent, "account": acc})
        if short == "media.get":
            return ok({"id": inp["mediaId"], "permalink": "https://www.instagram.com/p/LIVE1/", "media_product_type": "REELS"})
        raise AssertionError(f"unexpected executor path {path}")

    def paths(self):
        return [p.removeprefix("tools.instagram.") for p, _ in self.calls]
