"""Instagram publisher for the content pipeline (via the Executor MCP) + public media hosting.

Nothing here decides WHETHER a post may go out; ``store.publish_due`` does that (approved, due, approval
hash still valid) and hands the post over already claimed. This module only does the HOW, defensively:

  * The Instagram account is explicit per post (``personal`` / ``business``). No account -> blocked.
  * Quota (getLimit) and a duplicate check (media.list caption match) run before anything is created.
  * Instagram fetches media from public URLs, so local files are staged on a ``MediaHost`` that lives
    for exactly one publish (uploaded/served, then deleted/closed in ``finally``).
  * The ``publish`` call is made at most once. If it errors, media.list decides what happened;
    it is never retried automatically.

Exceptions carry ``blocked = True`` when the post should simply stay approved and be tried on a later
run (nothing was created on Instagram). Anything else marks the post ``failed`` for a human to look at.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import hmac
import http.server
import json
import os
import re
import secrets
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

ACCOUNTS = {
    "personal": "acc_de3e5ea0-f4f7-4baf-a61a-a00881e2b120",  # yurikorolevonline
    "business": "acc_11237d52-84ad-4b96-ba1b-c888514f0296",  # Quantivized Systems, verified at use
}
VIDEO_EXT = {".mp4", ".mov", ".m4v"}
IMAGE_EXT = {".jpg", ".jpeg", ".png"}
MAX_CAROUSEL = 10
CONTENT_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".mp4": "video/mp4",
                 ".m4v": "video/mp4", ".mov": "video/quicktime"}
TRIAL_STRATEGIES = {"manual": "MANUAL", "auto": "SS_PERFORMANCE"}  # Meta: trial_params.graduation_strategy
# Executor's createContainer takes camelCase keys (imageUrl -> image_url) and allows extra keys, but whether it
# forwards (and how it renames) an unlisted nested object is unknown, so both spellings are probed.
TRIAL_FORMS = (("trial_params", "graduation_strategy"), ("trialParams", "graduationStrategy"))
TRIAL_PROBE_VALUE = "NOT_A_STRATEGY_PROBE"
_TRIAL_ERR = re.compile(r"trial|graduation", re.I)
REEL_METRICS = ("views", "reach", "likes", "comments", "shares", "saved", "total_interactions",
                "ig_reels_avg_watch_time", "ig_reels_video_view_total_time", "reels_skip_rate")
FEED_METRICS = ("views", "reach", "likes", "comments", "shares", "saved", "total_interactions")


class PublishError(RuntimeError):
    """Publishing failed; the post is marked failed."""

    blocked = False


class Blocked(PublishError):
    """Nothing was created on Instagram; leave the post approved and try again on a later run."""

    blocked = True


class ExecutorError(PublishError):
    pass


class ExecutorUnavailable(Blocked):
    pass


class MediaHostUnavailable(Blocked):
    pass


class TrialUnconfirmed(Blocked):
    """We could not prove Executor passes the trial setting to Instagram, so the reel is not published."""


# ---- Executor -------------------------------------------------------------------------------
_PATH_RE = re.compile(r"^tools(\.[A-Za-z_][A-Za-z0-9_]*)+$")


class Executor:
    """Calls Executor tools through the ``mcp__executor__execute`` MCP tool (JS ``code`` argument)."""

    TOOL = "mcp__executor__execute"

    def __init__(self, dispatch):
        self._dispatch = dispatch

    def call(self, path: str, account_id: str, payload: dict):
        if not _PATH_RE.match(path):
            raise ValueError(f"bad executor path {path!r}")
        if account_id == ACCOUNTS["business"] and path.startswith("tools.instagram."):
            path = path.replace("tools.instagram.", 'tools["instagram-unified-login"].', 1)
        args = json.dumps({"accountId": account_id, "input": payload}, ensure_ascii=False)
        raw = self._dispatch(self.TOOL, {"code": f"return await {path}({args});"})
        return parse_executor_result(raw, path)


def _loads(v):
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return v


def parse_executor_result(raw, path=""):
    obj = _loads(raw)
    if isinstance(obj, dict) and "result" not in obj and obj.get("error"):
        err = str(obj["error"])
        if "Unknown tool" in err or "not available" in err.lower():
            raise ExecutorUnavailable(f"the Executor MCP isn't connected in this profile ({err})")
        raise ExecutorError(f"{path}: {err}")
    if isinstance(obj, dict) and "result" in obj:
        obj = _loads(obj["result"])
    if not isinstance(obj, dict):
        raise ExecutorError(f"{path}: unexpected Executor response {str(obj)[:200]}")
    if obj.get("unavailableApps"):
        raise ExecutorUnavailable(f"Executor app unavailable: {obj['unavailableApps']}")
    ex = obj.get("execution") or {}
    if obj.get("status") != "completed" or not ex.get("ok", False):
        msg = ex.get("error") or obj.get("error") or obj.get("status") or "unknown error"
        if isinstance(msg, dict):
            msg = msg.get("message") or json.dumps(msg)[:300]
        raise ExecutorError(f"{path}: {msg}")
    return ex.get("value")


# ---- media classification ---------------------------------------------------------------------
def media_kind(src: str) -> str:
    ext = Path(urllib.parse.urlparse(src).path if is_url(src) else src).suffix.lower()
    if ext in VIDEO_EXT:
        return "video"
    if ext in IMAGE_EXT:
        return "image"
    raise PublishError(f"unsupported media type for Instagram: {src} (use .jpg/.png or .mp4/.mov)")


def is_url(s: str) -> bool:
    return bool(re.match(r"^https?://", s, re.I))


# ---- media hosts ------------------------------------------------------------------------------
class PublicUrlsOnly:
    """No hosting: every media item must already be a public URL."""

    name = "none"

    @contextlib.contextmanager
    def stage(self, media: list[str]):
        local = [m for m in media if not is_url(m)]
        if local:
            raise MediaHostUnavailable(
                f"{len(local)} local file(s) need public URLs and no media host is configured "
                "(set CONTENT_PIPELINE_MEDIA_HOST=r2 or ephemeral)")
        yield list(media)


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def presign_s3(method: str, host: str, path: str, *, access_key: str, secret_key: str, region: str,
               expires: int, now: _dt.datetime, service: str = "s3", headers: dict | None = None) -> str:
    """AWS SigV4 query-string presigned URL (works for Cloudflare R2 with region 'auto').

    ``headers`` (e.g. Content-Type) are signed too, so the request must send exactly those values."""
    signed = {"host": host, **{k.lower(): str(v).strip() for k, v in (headers or {}).items()}}
    names = sorted(signed)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = now.strftime("%Y%m%d")
    scope = f"{day}/{region}/{service}/aws4_request"
    q = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{access_key}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(expires),
        "X-Amz-SignedHeaders": ";".join(names),
    }
    canon_q = "&".join(f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(v, safe='')}" for k, v in sorted(q.items()))
    canon_path = urllib.parse.quote(path, safe="/-_.~")
    canon_headers = "".join(f"{n}:{signed[n]}\n" for n in names)
    canonical = "\n".join([method, canon_path, canon_q, canon_headers, ";".join(names), "UNSIGNED-PAYLOAD"])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = _sign(_sign(_sign(_sign(("AWS4" + secret_key).encode(), day), region), service), "aws4_request")
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"https://{host}{canon_path}?{canon_q}&X-Amz-Signature={sig}"


class R2Host:
    """Uploads local files to a PRIVATE Cloudflare R2 bucket and hands Instagram short-lived presigned
    GET URLs. Objects are deleted again after the publish attempt. Needs an R2 API token (S3 keys)."""

    name = "r2"

    def __init__(self, account_id, access_key, secret_key, bucket, *, expires=3600, urlopen=None, clock=None):
        self.host = f"{account_id}.r2.cloudflarestorage.com"
        self.bucket, self.ak, self.sk, self.expires = bucket, access_key, secret_key, expires
        self._open = urlopen or (lambda req: urllib.request.urlopen(req, timeout=120))
        self._clock = clock or (lambda: _dt.datetime.now(_dt.timezone.utc))

    def _url(self, method, key, expires=None, headers=None):
        return presign_s3(method, self.host, f"/{self.bucket}/{key}", access_key=self.ak, secret_key=self.sk,
                          region="auto", expires=expires or self.expires, now=self._clock(), headers=headers)

    @contextlib.contextmanager
    def stage(self, media: list[str]):
        prefix = f"cp/{secrets.token_hex(12)}"
        keys, out = [], []
        try:
            for i, m in enumerate(media):
                if is_url(m):
                    out.append(m)
                    continue
                p = Path(m).expanduser()
                key = f"{prefix}/{i:02d}{p.suffix.lower()}"
                ctype = CONTENT_TYPES.get(p.suffix.lower(), "application/octet-stream")
                req = urllib.request.Request(self._url("PUT", key, 900, {"Content-Type": ctype}), data=p.read_bytes(),
                                             method="PUT", headers={"Content-Type": ctype})
                try:
                    self._open(req).close()
                except Exception as e:  # noqa: BLE001
                    raise MediaHostUnavailable(f"R2 upload failed for {p.name}: {e}") from e
                keys.append(key)
                out.append(self._url("GET", key))
            yield out
        finally:
            for key in keys:
                with contextlib.suppress(Exception):
                    self._open(urllib.request.Request(self._url("DELETE", key, 300), method="DELETE")).close()


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class _OnlyFiles(http.server.SimpleHTTPRequestHandler):
    def list_directory(self, path):  # no directory listings
        self.send_error(404)
        return None

    def do_POST(self):  # noqa: N802
        self.send_error(405)

    def log_message(self, format, *args):  # noqa: A002 - quiet server
        pass


class EphemeralHttpHost:
    """Serves copies of the files from this machine for one publish only: a random 32-hex path, a
    temporary ``ufw allow <port>/tcp``, and everything (server, firewall rule, copies) removed in
    ``finally``. No new accounts, but plain HTTP on the VPS IP and a short window with a port open."""

    name = "ephemeral"

    def __init__(self, public_base: str, port: int, *, firewall=True, run=None, bind="0.0.0.0"):
        self.base, self.port, self.firewall, self.bind = public_base.rstrip("/"), int(port), firewall, bind
        self._run = run or (lambda cmd: subprocess.run(cmd, check=True, capture_output=True, timeout=30))

    @contextlib.contextmanager
    def stage(self, media: list[str]):
        root = Path(tempfile.mkdtemp(prefix="cp-stage-"))
        token = secrets.token_hex(16)
        (root / token).mkdir()
        server = opened = None
        try:
            out = []
            for i, m in enumerate(media):
                if is_url(m):
                    out.append(m)
                    continue
                p = Path(m).expanduser()
                name = f"{i:02d}{p.suffix.lower()}"
                shutil.copyfile(p, root / token / name)
                out.append(f"{self.base}/{token}/{name}")
            if len(out) and any(not is_url(m) for m in media):
                handler = lambda *a, **kw: _OnlyFiles(*a, directory=str(root), **kw)  # noqa: E731
                try:
                    server = _Server((self.bind, self.port), handler)
                except OSError as e:
                    raise MediaHostUnavailable(f"can't serve media on port {self.port}: {e}") from e
                threading.Thread(target=server.serve_forever, daemon=True).start()
                if self.firewall:
                    try:
                        self._run(["ufw", "allow", f"{self.port}/tcp"])
                        opened = True
                    except Exception as e:  # noqa: BLE001
                        raise MediaHostUnavailable(f"couldn't open port {self.port}: {e}") from e
            yield out
        finally:
            if opened:
                with contextlib.suppress(Exception):
                    self._run(["ufw", "delete", "allow", f"{self.port}/tcp"])
            if server:
                server.shutdown()
                server.server_close()
            shutil.rmtree(root, ignore_errors=True)


class _NoHost(PublicUrlsOnly):
    """Hosting isn't usable (e.g. R2 settings missing): public URLs still pass, local files are blocked."""

    def __init__(self, reason):
        self.reason = reason

    @contextlib.contextmanager
    def stage(self, media: list[str]):
        if any(not is_url(m) for m in media):
            raise MediaHostUnavailable(self.reason)
        yield list(media)


R2_ENV = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")


def media_host_from_env(env=None):
    """CONTENT_PIPELINE_MEDIA_HOST: r2 (default) | ephemeral | none."""
    env = os.environ if env is None else env
    kind = (env.get("CONTENT_PIPELINE_MEDIA_HOST") or "r2").strip().lower()
    if kind == "r2":
        missing = [k for k in R2_ENV if not env.get(k)]
        if missing:
            return _NoHost(f"local media need the R2 media host, which is missing {', '.join(missing)} in the server .env")
        return R2Host(env["R2_ACCOUNT_ID"], env["R2_ACCESS_KEY_ID"], env["R2_SECRET_ACCESS_KEY"], env["R2_BUCKET"],
                      expires=int(env.get("R2_URL_TTL_SECONDS") or 3600))
    if kind == "ephemeral":
        base = env.get("CONTENT_PIPELINE_PUBLIC_BASE")
        if not base:
            return _NoHost("ephemeral media host needs CONTENT_PIPELINE_PUBLIC_BASE (e.g. http://50.6.205.114:8765)")
        port = int(env.get("CONTENT_PIPELINE_PUBLIC_PORT") or urllib.parse.urlparse(base).port or 8765)
        return EphemeralHttpHost(base, port, firewall=env.get("CONTENT_PIPELINE_UFW", "1") != "0")
    if kind == "none":
        return PublicUrlsOnly()
    return _NoHost(f"unknown CONTENT_PIPELINE_MEDIA_HOST {kind!r} (use r2, ephemeral or none)")


# ---- publisher ------------------------------------------------------------------------------
def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip().casefold()


def _items(v):
    if isinstance(v, dict):
        v = v.get("data", v.get("items", v.get("media")))
    return v if isinstance(v, list) else None


def _id(v, what):
    if isinstance(v, dict):
        v = v.get("id") or v.get("containerId") or v.get("mediaId")
    if not v:
        raise PublishError(f"{what} returned no id")
    return str(v)


def _status(v) -> str:
    if isinstance(v, dict):
        v = v.get("status_code") or v.get("statusCode") or v.get("status")
    return str(v or "").upper()


class InstagramPublisher:
    P_LIMIT = "tools.instagram.publishing.getLimit"
    P_CREATE = "tools.instagram.publishing.createContainer"
    P_STATUS = "tools.instagram.publishing.getContainerStatus"
    P_PUBLISH = "tools.instagram.publishing.publish"
    P_LIST = "tools.instagram.media.list"
    P_GET = "tools.instagram.media.get"
    P_INSIGHTS = "tools.instagram.media.insights"

    def __init__(self, executor, host=None, *, accounts=None, sleep=time.sleep, poll_every=10.0,
                 poll_timeout=300.0, allow_trial=False, dup_window=25, probe_polls=3):
        self.ex, self.host = executor, host
        self.accounts = accounts or ACCOUNTS
        self.sleep, self.poll_every, self.poll_timeout = sleep, poll_every, poll_timeout
        self.allow_trial, self.dup_window, self.probe_polls = allow_trial, dup_window, probe_polls

    # -- checks (read-only) --
    def account_id(self, post) -> str:
        acc = post.get("account")
        if not acc:
            raise Blocked("no Instagram account set on this post (personal or business); refusing to guess")
        if acc not in self.accounts:
            raise Blocked(f"unknown Instagram account {acc!r}")
        aid = self.accounts[acc]
        if acc == "business":
            try:
                profile = self.ex.call("tools.instagram.profile.get", aid, {"fields": "username"})
            except Exception as exc:
                raise Blocked("Executor cannot verify Instagram Business identity; reconnect @quantivizedsystems") from exc
            if not isinstance(profile, dict) or str(profile.get("username", "")).casefold() != "quantivizedsystems":
                raise Blocked("Business profile did not return @quantivizedsystems; refusing to proceed")
        return aid

    def plan(self, post) -> dict:
        media = post.get("media") or []
        if not media:
            raise PublishError("no media")
        if len(media) > MAX_CAROUSEL:
            raise PublishError(f"Instagram carousels take at most {MAX_CAROUSEL} items")
        kinds = [media_kind(m) for m in media]
        kind = "carousel" if len(media) > 1 else ("reel" if kinds[0] == "video" else "image")
        trial = post.get("trial") or "off"
        if trial != "off":
            if trial not in TRIAL_STRATEGIES:
                raise PublishError(f"unknown trial setting {trial!r}")
            if kind != "reel":
                raise PublishError("trial only applies to a single-video reel")
            if not self.allow_trial:
                raise Blocked("trial reels are switched off (CONTENT_PIPELINE_TRIAL_REELS is not 1). Run "
                              "content_trial_check once with a test video, then turn them on")
        return {"kind": kind, "kinds": kinds, "trial": trial}

    def check_quota(self, acc):
        v = self.ex.call(self.P_LIMIT, acc, {})
        rows = _items(v) or ([v] if isinstance(v, dict) else [])
        if not rows or not isinstance(rows[0], dict):
            raise Blocked(f"couldn't read publishing quota: {str(v)[:200]}")
        used = rows[0].get("quota_usage")
        total = (rows[0].get("config") or {}).get("quota_total")
        if used is None or total is None:
            raise Blocked(f"couldn't read publishing quota: {str(v)[:200]}")
        if int(used) >= int(total):
            raise Blocked(f"Instagram publishing quota used up ({used}/{total} in 24h)")
        return int(total) - int(used)

    def recent_media(self, acc, limit=None):
        v = self.ex.call(self.P_LIST, acc, {"limit": limit or self.dup_window,
                                            "fields": "id,caption,permalink,timestamp,media_type,media_product_type"})
        rows = _items(v)
        if rows is None:
            raise Blocked(f"couldn't read recent media: {str(v)[:200]}")
        return [r for r in rows if isinstance(r, dict)]

    def find_duplicate(self, acc, caption):
        rows = self.recent_media(acc)
        if rows and not any("caption" in r for r in rows):
            # The fields were ignored (ids only): we can't tell, so refuse rather than risk a double post.
            raise Blocked("media.list didn't return captions; can't rule out a duplicate")
        want = _norm(caption)
        for r in rows:
            if want and _norm(r.get("caption", "")) == want:
                return {"id": r.get("id"), "url": r.get("permalink")}
        return None

    def preflight(self, post) -> dict:
        """Everything that can be checked without creating anything on Instagram."""
        acc = self.account_id(post)
        plan = self.plan(post)
        left = self.check_quota(acc)
        dup = self.find_duplicate(acc, post.get("caption", ""))
        return {"account": post["account"], **plan, "quota_left": left, "duplicate": dup}

    # -- containers --
    def _status(self, acc, cid):
        v = self.ex.call(self.P_STATUS, acc, {"containerId": cid})
        detail = v.get("status") if isinstance(v, dict) else None
        return _status(v), str(detail or "")

    def _wait(self, acc, cid, label):
        waited = 0.0
        while True:
            st, detail = self._status(acc, cid)
            if st in ("FINISHED", "PUBLISHED"):
                return
            if st in ("ERROR", "EXPIRED"):
                raise PublishError(f"{label} container {cid} is {st}" + (f": {detail}" if detail and detail != st else ""))
            if waited >= self.poll_timeout:
                raise PublishError(f"{label} container {cid} still {st or 'unknown'} after {int(waited)}s")
            self.sleep(self.poll_every)
            waited += self.poll_every

    def probe_trial(self, acc, video_url, log=lambda m: None) -> dict:
        """Prove Executor forwards the trial setting, without risking an audience.

        Creates a REELS container with an INVALID graduation_strategy. If Instagram rejects it with a
        trial-related error (at creation or while processing), the field reached Instagram and that
        spelling is used. If the container is accepted, the field was dropped (the probe container is
        never published and expires in 24h). Anything else is inconclusive. Never publishes.
        """
        tried = []
        for key, sub in TRIAL_FORMS:
            body = {"mediaType": "REELS", "videoUrl": video_url, key: {sub: TRIAL_PROBE_VALUE}}
            try:
                cid = _id(self.ex.call(self.P_CREATE, acc, body), "createContainer")
            except ExecutorUnavailable:
                raise
            except PublishError as e:
                if _TRIAL_ERR.search(str(e)):
                    log(f"trial probe: {key} reached Instagram (rejected: {str(e)[:160]})")
                    return {"key": key, "sub": sub, "evidence": str(e)[:300], "tried": tried}
                tried.append({"key": key, "result": "inconclusive error", "error": str(e)[:300]})
                continue
            verdict = {"key": key, "result": "accepted (setting dropped)", "container": cid}
            for _ in range(self.probe_polls):
                st, detail = self._status(acc, cid)
                if st == "ERROR" and _TRIAL_ERR.search(detail):
                    log(f"trial probe: {key} reached Instagram (container ERROR: {detail[:160]})")
                    return {"key": key, "sub": sub, "evidence": detail[:300], "tried": tried}
                if st in ("ERROR", "EXPIRED"):
                    verdict = {"key": key, "result": f"container {st}, not trial-related", "detail": detail[:300]}
                    break
                if st == "FINISHED":
                    break
                self.sleep(self.poll_every)
            tried.append(verdict)
        raise TrialUnconfirmed("could not confirm that Executor passes the trial setting to Instagram, so this "
                               "reel would reach followers; not publishing. Probe: " + json.dumps(tried)[:600])

    def _containers(self, acc, post, plan, urls, log):
        caption, opts = post.get("caption", ""), post.get("options") or {}
        if plan["kind"] == "carousel":
            children = []
            for i, (url, k) in enumerate(zip(urls, plan["kinds"])):
                body = {"isCarouselItem": True, **({"videoUrl": url, "mediaType": "VIDEO"} if k == "video" else {"imageUrl": url})}
                cid = _id(self.ex.call(self.P_CREATE, acc, body), "createContainer")
                if k == "video":
                    self._wait(acc, cid, f"item {i + 1}")
                children.append(cid)
            log(f"{len(children)} carousel items created")
            body = {"mediaType": "CAROUSEL", "children": children, "caption": caption}
        elif plan["kind"] == "reel":
            body = {"mediaType": "REELS", "videoUrl": urls[0], "caption": caption}
            if plan["trial"] != "off":
                form = self.probe_trial(acc, urls[0], log)  # raises TrialUnconfirmed (blocked) if not proven
                body[form["key"]] = {form["sub"]: TRIAL_STRATEGIES[plan["trial"]]}
            else:
                body["shareToFeed"] = bool(opts.get("share_to_feed", True))
        else:
            body = {"imageUrl": urls[0], "caption": caption}
        cid = _id(self.ex.call(self.P_CREATE, acc, body), "createContainer")
        self._wait(acc, cid, plan["kind"])
        return cid

    def _media(self, acc, media_id, fields="permalink,media_type,media_product_type,timestamp"):
        with contextlib.suppress(Exception):
            v = self.ex.call(self.P_GET, acc, {"mediaId": media_id, "fields": fields})
            if isinstance(v, dict):
                return v
        return {}

    def __call__(self, post, log=lambda msg: None) -> dict:
        acc = self.account_id(post)
        plan = self.plan(post)
        self.check_quota(acc)
        dup = self.find_duplicate(acc, post.get("caption", ""))
        if dup:
            return {"url": dup.get("url"), "media_id": dup.get("id"), "duplicate": True}
        host = self.host or PublicUrlsOnly()
        with host.stage(list(post["media"])) as urls:
            cid = self._containers(acc, post, plan, urls, log)
            log(f"container {cid} ready" + (f" (trial: {plan['trial']})" if plan["trial"] != "off" else ""))
            try:
                res = self.ex.call(self.P_PUBLISH, acc, {"containerId": cid})
                media_id = _id(res, "publish")
            except Exception as e:  # noqa: BLE001 - the one call we never retry
                try:
                    dup = self.find_duplicate(acc, post.get("caption", ""))
                except Exception as e2:  # noqa: BLE001
                    raise PublishError(f"publish call failed ({e}); could not confirm whether it went live "
                                       f"({e2}). Check Instagram before retrying.") from e
                if dup:
                    return {"url": dup.get("url"), "media_id": dup.get("id"), "recovered": True}
                raise PublishError(f"publish call failed ({e}); media.list shows it is not live. Not retried.") from e
        m = self._media(acc, media_id)
        return {"url": m.get("permalink"), "media_id": media_id, "product_type": m.get("media_product_type")}

    # -- trial check (for a human/agent, never publishes) --
    def trial_check(self, account, video, trial="manual", log=lambda m: None) -> dict:
        """Run the probe, then build a REAL trial container from ``video`` and wait for FINISHED.
        The container is never published; Instagram expires it after 24h."""
        acc = self.account_id({"account": account})
        if trial not in TRIAL_STRATEGIES:
            raise PublishError(f"trial must be one of {sorted(TRIAL_STRATEGIES)}")
        if media_kind(video) != "video":
            raise PublishError("trial check needs a video (.mp4/.mov)")
        host = self.host or PublicUrlsOnly()
        with host.stage([video]) as urls:
            form = self.probe_trial(acc, urls[0], log)
            body = {"mediaType": "REELS", "videoUrl": urls[0], "caption": "trial check (never published)",
                    form["key"]: {form["sub"]: TRIAL_STRATEGIES[trial]}}
            cid = _id(self.ex.call(self.P_CREATE, acc, body), "createContainer")
            self._wait(acc, cid, "trial check")
        return {"ok": True, "forwarded_as": form["key"], "probe_evidence": form["evidence"], "container": cid,
                "status": "FINISHED", "published": False,
                "note": "Container built with the trial setting and left unpublished; it expires in 24h."}

    # -- insights (read-only) --
    def resolve_media_id(self, acc, permalink):
        if not permalink:
            return None
        for r in self.recent_media(acc, limit=50):
            if r.get("permalink") == permalink:
                return r.get("id")
        return None

    def insights(self, post) -> dict:
        """{"media_id", "metrics": {name: number}, "errors": {name: msg}} for one published post."""
        acc = self.account_id(post)
        media_id = post.get("external_id") or self.resolve_media_id(acc, post.get("external_url"))
        if not media_id:
            raise PublishError("can't find this post's Instagram media id (no external_id and its permalink "
                               "isn't in the last 50 posts)")
        is_reel = len(post.get("media") or []) == 1 and media_kind(post["media"][0]) == "video"
        names = REEL_METRICS if is_reel else FEED_METRICS
        metrics, errors = {}, {}
        try:
            metrics = parse_insights(self.ex.call(self.P_INSIGHTS, acc, {"mediaId": media_id, "metric": ",".join(names)}))
        except ExecutorUnavailable:
            raise
        except PublishError:
            for n in names:  # one bad metric fails the whole Graph call; fall back to one at a time
                try:
                    metrics.update(parse_insights(self.ex.call(self.P_INSIGHTS, acc, {"mediaId": media_id, "metric": n})))
                except ExecutorUnavailable:
                    raise
                except PublishError as e:
                    errors[n] = str(e)[:200]
        for n in names:
            if n not in metrics and n not in errors:
                errors[n] = "not returned"
        return {"media_id": media_id, "metrics": metrics, "errors": errors, "kind": "reel" if is_reel else "feed"}


def parse_insights(v) -> dict:
    """Graph insights -> {name: number}. Accepts {data:[{name, values:[{value}]}]} or {data:[{name,
    total_value:{value}}]} or a flat {name: value} dict."""
    rows = _items(v)
    out = {}
    if rows is None and isinstance(v, dict):
        return {k: x for k, x in v.items() if isinstance(x, (int, float))}
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("name"):
            continue
        val = None
        if isinstance(r.get("total_value"), dict):
            val = r["total_value"].get("value")
        elif r.get("values"):
            val = (r["values"][-1] or {}).get("value")
        elif "value" in r:
            val = r["value"]
        if isinstance(val, (int, float)):
            out[r["name"]] = val
    return out


def build(dispatch, env=None):
    """Publisher wired to the real Executor. Media-host config errors surface at publish time (blocked)."""
    env = os.environ if env is None else env

    class _LazyHost:
        name = "lazy"

        def stage(self, media):
            return media_host_from_env(env).stage(media)

    return InstagramPublisher(Executor(dispatch), _LazyHost(),
                              allow_trial=env.get("CONTENT_PIPELINE_TRIAL_REELS") == "1")
