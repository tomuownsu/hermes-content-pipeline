"""Content pipeline storage + rules. Shared by the agent tools and the REST API.

Invariants (enforced here, not in the UI):
  * Status flow: draft -> pending_approval -> approved -> published | failed.
  * ``approve`` is the ONLY way to reach ``approved`` and it is exposed only through the REST
    API (the desktop UI). The agent tools never call it.
  * Approval is bound to a SHA-256 of platform + caption + media + scheduled_at. ANY edit to
    those fields drops an approved/pending post back to ``draft`` and clears the approval, so
    nothing is ever published that differs from what a human looked at.
  * ``publish_due`` only publishes posts that are approved, due, and whose hash still matches.
    It claims a post (approved -> publishing) before calling the publisher, so two runs can never
    publish the same post, and a crash mid-publish leaves it in ``publishing`` (never retried
    automatically) instead of approved.
  * Instagram posts carry an explicit ``account`` (personal / business). The publisher refuses posts
    without one; there is no default.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

PLATFORMS = ("instagram", "linkedin", "tiktok")
STATUSES = ("draft", "pending_approval", "approved", "publishing", "rejected", "published", "failed", "cancelled")
ACCOUNTS = ("personal", "business")  # Instagram accounts; mapped to Executor ids in publisher.py
OPTION_KEYS = {"share_to_feed": (True, False)}
TRIALS = ("off", "manual", "auto")  # auto = Meta SS_PERFORMANCE (graduates to followers if it performs)
VARIANTS = ("hookA", "hookB", "hookC", "winner-feed", "zoom-speed-trial", "rerun-feed")
META_FIELDS = ("notes", "variant", "reel_id")  # never posted; editing them keeps approval
MAX_CAROUSEL = 10
LIMITS = {"instagram": 2200, "linkedin": 3000, "tiktok": 2200}
CONTENT_FIELDS = ("platform", "caption", "media", "scheduled_at", "account", "options", "trial")

_lock = threading.RLock()


class PipelineError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db_path() -> Path:
    # One shared store for every profile (the default root), so the calendar looks the same
    # whichever profile is selected in the app.
    from hermes_constants import get_default_hermes_root

    d = Path(get_default_hermes_root()) / "content-pipeline"
    d.mkdir(parents=True, exist_ok=True)
    return d / "posts.db"


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(_db_path(), timeout=10)
    c.row_factory = sqlite3.Row
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS posts (
          id TEXT PRIMARY KEY, platform TEXT NOT NULL, status TEXT NOT NULL,
          caption TEXT NOT NULL DEFAULT '', media TEXT NOT NULL DEFAULT '[]',
          scheduled_at TEXT, notes TEXT NOT NULL DEFAULT '',
          approved_at TEXT, approved_hash TEXT, rejected_reason TEXT,
          published_at TEXT, external_url TEXT, error TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events (
          id INTEGER PRIMARY KEY AUTOINCREMENT, post_id TEXT NOT NULL, ts TEXT NOT NULL,
          actor TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS ix_posts_sched ON posts(scheduled_at);
        CREATE INDEX IF NOT EXISTS ix_events_post ON events(post_id);
        """
    )
    cols = {r[1] for r in c.execute("PRAGMA table_info(posts)")}
    if "account" not in cols:
        c.execute("ALTER TABLE posts ADD COLUMN account TEXT")
    if "options" not in cols:
        c.execute("ALTER TABLE posts ADD COLUMN options TEXT NOT NULL DEFAULT '{}'")
    for col in ("trial", "variant", "reel_id", "external_id"):
        if col not in cols:
            c.execute(f"ALTER TABLE posts ADD COLUMN {col} TEXT")
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS insights (
          id INTEGER PRIMARY KEY AUTOINCREMENT, post_id TEXT NOT NULL, media_id TEXT, fetched_at TEXT NOT NULL,
          metrics TEXT NOT NULL DEFAULT '{}', errors TEXT NOT NULL DEFAULT '{}');
        CREATE INDEX IF NOT EXISTS ix_insights_post ON insights(post_id, fetched_at);
        CREATE INDEX IF NOT EXISTS ix_posts_reel ON posts(reel_id);
        """
    )
    return c


def content_hash(p: dict) -> str:
    parts = [p["platform"], p["caption"], p["media"], p["scheduled_at"]]
    # account/options join the hash only when set, so posts approved before they existed stay valid
    # (and setting either on an approved post resets its approval, like any other content edit).
    if p.get("account") or p.get("options"):
        parts += [p.get("account"), p.get("options") or {}]
    if (p.get("trial") or "off") != "off":  # who sees it is part of what was approved
        parts += ["trial", p["trial"]]
    blob = json.dumps(parts, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["media"] = json.loads(d["media"] or "[]")
    d["options"] = json.loads(d.get("options") or "{}")
    d["approval_valid"] = bool(d["approved_hash"]) and d["approved_hash"] == content_hash(d)
    d["char_limit"] = LIMITS.get(d["platform"])
    return d


def _log(c, post_id, actor, kind, detail=""):
    c.execute("INSERT INTO events(post_id, ts, actor, kind, detail) VALUES (?,?,?,?,?)",
              (post_id, _now(), actor, kind, detail))


def _norm_when(v):
    if v in (None, ""):
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError as e:
        raise PipelineError(f"scheduled_at must be ISO 8601, got {v!r}") from e
    if dt.tzinfo is None:
        raise PipelineError("scheduled_at needs a timezone offset (e.g. 2026-12-03T09:00:00-05:00)")
    return dt.astimezone(timezone.utc).isoformat()


def _validate(platform, caption, media):
    if platform not in PLATFORMS:
        raise PipelineError(f"platform must be one of {PLATFORMS}")
    if len(caption) > LIMITS[platform]:
        raise PipelineError(f"{platform} caption is {len(caption)} chars; limit is {LIMITS[platform]}")
    if platform == "instagram" and not media:
        raise PipelineError("instagram posts need at least one media item (image/video path or URL)")
    if not isinstance(media, list) or not all(isinstance(m, str) for m in media):
        raise PipelineError("media must be a list of path/URL strings")


def _check_account(platform, account):
    if account in (None, ""):
        return None
    if platform != "instagram":
        raise PipelineError("account only applies to instagram posts")
    if account not in ACCOUNTS:
        raise PipelineError(f"account must be one of {ACCOUNTS}")
    return account


def _check_trial(platform, trial):
    if trial in (None, "", "off"):
        return None
    if platform != "instagram":
        raise PipelineError("trial only applies to instagram reels")
    if trial not in TRIALS:
        raise PipelineError(f"trial must be one of {TRIALS}")
    return trial


def _check_variant(variant):
    if variant in (None, ""):
        return None
    if variant not in VARIANTS:
        raise PipelineError(f"variant must be one of {VARIANTS}")
    return variant


def _check_reel_id(reel_id):
    if reel_id in (None, ""):
        return None
    reel_id = str(reel_id).strip()
    if len(reel_id) > 64 or not all(ch.isalnum() or ch in "-_." for ch in reel_id):
        raise PipelineError("reel_id: up to 64 letters, digits, '-', '_' or '.'")
    return reel_id


def _check_options(options):
    options = options or {}
    if not isinstance(options, dict):
        raise PipelineError("options must be an object")
    for k, v in options.items():
        if k not in OPTION_KEYS:
            raise PipelineError(f"unknown option {k!r}; allowed: {sorted(OPTION_KEYS)}")
        if v is not None and v not in OPTION_KEYS[k]:
            raise PipelineError(f"option {k} must be one of {OPTION_KEYS[k]}")
    return {k: v for k, v in options.items() if v is not None}


def list_posts(start=None, end=None, platform=None, status=None) -> list[dict]:
    q, a = "SELECT * FROM posts WHERE 1=1", []
    if platform:
        q += " AND platform=?"; a.append(platform)
    if status:
        q += " AND status=?"; a.append(status)
    if start:
        q += " AND (scheduled_at IS NULL OR scheduled_at>=?)"; a.append(_norm_when(start))
    if end:
        q += " AND (scheduled_at IS NULL OR scheduled_at<?)"; a.append(_norm_when(end))
    q += " ORDER BY scheduled_at IS NULL, scheduled_at, created_at"
    with _lock, _conn() as c:
        return [_row(r) for r in c.execute(q, a)]


def get_post(post_id: str, with_events=True) -> dict:
    with _lock, _conn() as c:
        r = c.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        if not r:
            raise PipelineError(f"no post {post_id}")
        d = _row(r)
        if with_events:
            d["events"] = [dict(e) for e in c.execute(
                "SELECT ts, actor, kind, detail FROM events WHERE post_id=? ORDER BY id DESC", (post_id,))]
        return d


def create_post(platform, caption="", media=None, scheduled_at=None, notes="", actor="agent", account=None, options=None,
                trial=None, variant=None, reel_id=None) -> dict:
    media = media or []
    when = _norm_when(scheduled_at)
    # Drafts may be incomplete; full validation runs on submit. Only reject impossible input.
    if platform not in PLATFORMS:
        raise PipelineError(f"platform must be one of {PLATFORMS}")
    if len(caption) > LIMITS[platform]:
        raise PipelineError(f"{platform} caption is {len(caption)} chars; limit is {LIMITS[platform]}")
    account, options = _check_account(platform, account), _check_options(options)
    trial, variant, reel_id = _check_trial(platform, trial), _check_variant(variant), _check_reel_id(reel_id)
    pid, now = uuid.uuid4().hex[:10], _now()
    with _lock, _conn() as c:
        c.execute("INSERT INTO posts(id,platform,status,caption,media,scheduled_at,notes,account,options,trial,variant,reel_id,"
                  "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (pid, platform, "draft", caption, json.dumps(media), when, notes, account, json.dumps(options),
                   trial, variant, reel_id, now, now))
        _log(c, pid, actor, "created")
    return get_post(pid)


def update_post(post_id, actor="agent", **fields) -> dict:
    allowed = set(CONTENT_FIELDS) | set(META_FIELDS)
    bad = set(fields) - allowed
    if bad:
        raise PipelineError(f"cannot edit {sorted(bad)}")
    with _lock, _conn() as c:
        cur = get_post(post_id, with_events=False)
        if cur["status"] in ("published", "cancelled", "publishing") and set(fields) - {"variant", "reel_id"}:
            raise PipelineError(f"post is {cur['status']}; only variant and reel_id can still change")
        new = dict(cur)
        for k, v in fields.items():
            if v is None and k not in ("scheduled_at", "account", "trial", "variant", "reel_id"):
                continue
            new[k] = _norm_when(v) if k == "scheduled_at" else v
        if "account" in fields:
            new["account"] = _check_account(new["platform"], fields["account"])
        if "options" in fields:
            new["options"] = _check_options(fields["options"])
        if "trial" in fields:
            new["trial"] = _check_trial(new["platform"], fields["trial"])
        if "variant" in fields:
            new["variant"] = _check_variant(fields["variant"])
        if "reel_id" in fields:
            new["reel_id"] = _check_reel_id(fields["reel_id"])
        if new["platform"] != "instagram":
            new["account"] = new["trial"] = None
        if len(new["caption"]) > LIMITS[new["platform"]]:
            raise PipelineError(f"{new['platform']} caption is {len(new['caption'])} chars; limit is {LIMITS[new['platform']]}")
        changed_content = any(new[k] != cur[k] for k in CONTENT_FIELDS)
        status = cur["status"]
        if changed_content and status in ("approved", "pending_approval", "rejected", "failed"):
            status = "draft"  # human must look at the new version
        c.execute("UPDATE posts SET platform=?, caption=?, media=?, scheduled_at=?, notes=?, account=?, options=?, trial=?,"
                  " variant=?, reel_id=?, status=?, approved_at=?, approved_hash=?, rejected_reason=?, error=?, updated_at=?"
                  " WHERE id=?",
                  (new["platform"], new["caption"], json.dumps(new["media"]), new["scheduled_at"], new["notes"],
                   new["account"], json.dumps(new["options"] or {}), new["trial"], new["variant"], new["reel_id"], status,
                   None if changed_content else cur["approved_at"], None if changed_content else cur["approved_hash"],
                   None if changed_content else cur["rejected_reason"], None if changed_content else cur["error"],
                   _now(), post_id))
        what = ", ".join(k for k in fields if new[k] != cur[k]) or "no changes"
        _log(c, post_id, actor, "edited", what + ("; approval reset" if changed_content and cur["status"] != status else ""))
    return get_post(post_id)


def submit(post_id, actor="agent") -> dict:
    p = get_post(post_id, with_events=False)
    if p["status"] not in ("draft", "rejected", "failed"):
        raise PipelineError(f"only draft/rejected/failed posts can be submitted (this one is {p['status']})")
    _validate(p["platform"], p["caption"], p["media"])
    if not p["scheduled_at"]:
        raise PipelineError("set scheduled_at before submitting for approval")
    if not p["caption"].strip():
        raise PipelineError("caption is empty")
    if p["platform"] == "instagram":
        if not p["account"]:
            raise PipelineError("set account (personal or business) before submitting an Instagram post")
        if len(p["media"]) > MAX_CAROUSEL:
            raise PipelineError(f"Instagram carousels take at most {MAX_CAROUSEL} items")
        if p["trial"] and not (len(p["media"]) == 1 and str(p["media"][0]).lower().split("?")[0].endswith((".mp4", ".mov", ".m4v"))):
            raise PipelineError("trial reels need exactly one video (.mp4/.mov)")
    with _lock, _conn() as c:
        c.execute("UPDATE posts SET status='pending_approval', rejected_reason=NULL, error=NULL, updated_at=? WHERE id=?", (_now(), post_id))
        _log(c, post_id, actor, "submitted", "awaiting approval")
    return get_post(post_id)


def approve(post_id, actor="user") -> dict:
    """Human approval. Called ONLY from the REST API."""
    p = get_post(post_id, with_events=False)
    if p["status"] != "pending_approval":
        raise PipelineError(f"only pending_approval posts can be approved (this one is {p['status']})")
    _validate(p["platform"], p["caption"], p["media"])
    with _lock, _conn() as c:
        c.execute("UPDATE posts SET status='approved', approved_at=?, approved_hash=?, updated_at=? WHERE id=?",
                  (_now(), content_hash(p), _now(), post_id))
        _log(c, post_id, actor, "approved")
    return get_post(post_id)


def reject(post_id, reason="", actor="user") -> dict:
    p = get_post(post_id, with_events=False)
    if p["status"] not in ("pending_approval", "approved"):
        raise PipelineError(f"can't reject a {p['status']} post")
    with _lock, _conn() as c:
        c.execute("UPDATE posts SET status='rejected', rejected_reason=?, approved_at=NULL, approved_hash=NULL, updated_at=? WHERE id=?",
                  (reason, _now(), post_id))
        _log(c, post_id, actor, "rejected", reason)
    return get_post(post_id)


def unapprove(post_id, actor="user") -> dict:
    p = get_post(post_id, with_events=False)
    if p["status"] != "approved":
        raise PipelineError("post is not approved")
    with _lock, _conn() as c:
        c.execute("UPDATE posts SET status='draft', approved_at=NULL, approved_hash=NULL, updated_at=? WHERE id=?", (_now(), post_id))
        _log(c, post_id, actor, "approval_revoked")
    return get_post(post_id)


def cancel(post_id, actor="agent") -> dict:
    p = get_post(post_id, with_events=False)
    if p["status"] == "published":
        raise PipelineError("already published")
    with _lock, _conn() as c:
        c.execute("UPDATE posts SET status='cancelled', approved_at=NULL, approved_hash=NULL, updated_at=? WHERE id=?", (_now(), post_id))
        _log(c, post_id, actor, "cancelled")
    return get_post(post_id)


def delete(post_id) -> None:
    with _lock, _conn() as c:
        c.execute("DELETE FROM posts WHERE id=?", (post_id,))
        c.execute("DELETE FROM events WHERE post_id=?", (post_id,))


# ---- publishing -----------------------------------------------------------------------------
class NotConfigured(RuntimeError):
    pass


# platform -> callable(post: dict, log) -> {"url", "media_id"?, "duplicate"?, "recovered"?}.
# Instagram is wired in __init__.py (publisher.py, via the Executor MCP). A publisher may also expose
# ``preflight(post)`` for read-only dry runs. Exceptions with ``blocked = True`` leave the post approved.
PUBLISHERS: dict = {}


def _claim(post_id) -> bool:
    """approved -> publishing, atomically. Only one caller can win."""
    with _lock, _conn() as c:
        cur = c.execute("UPDATE posts SET status='publishing', updated_at=? WHERE id=? AND status='approved'",
                        (_now(), post_id))
        if cur.rowcount == 1:
            _log(c, post_id, "system", "publishing")
            return True
        return False


def _finish(post_id, status, kind, detail, **cols):
    sets = ", ".join(f"{k}=?" for k in cols)
    with _lock, _conn() as c:
        c.execute(f"UPDATE posts SET status=?, {sets + ', ' if sets else ''}updated_at=? WHERE id=?",
                  (status, *cols.values(), _now(), post_id))
        _log(c, post_id, "system", kind, detail)


def mark_published(post_id, url=None, actor="agent", note="", media_id=None) -> dict:
    """Record a post that went live some other way (e.g. a manual run), so it is never published again."""
    p = get_post(post_id, with_events=False)
    if p["status"] not in ("approved", "publishing", "failed"):
        raise PipelineError(f"only approved/publishing/failed posts can be marked published (this one is {p['status']})")
    if url and not str(url).startswith("https://"):
        raise PipelineError("url must be the https permalink of the live post")
    with _lock, _conn() as c:
        c.execute("UPDATE posts SET status='published', published_at=?, external_url=?, external_id=?, error=NULL, updated_at=?"
                  " WHERE id=?", (_now(), url, media_id, _now(), post_id))
        _log(c, post_id, actor, "marked_published", " ".join(x for x in (url or "", note) if x))
    return get_post(post_id)


def publish_due(now=None, dry_run=False) -> list[dict]:
    """Publish approved posts whose time has come. Never touches anything unapproved or edited."""
    now = now or _now()
    out = []
    for p in list_posts(status="approved"):
        if not p["scheduled_at"] or p["scheduled_at"] > now:
            continue
        if not p["approval_valid"]:
            out.append({"id": p["id"], "result": "skipped", "reason": "approval no longer matches content"})
            continue
        fn = PUBLISHERS.get(p["platform"])
        if fn is None:
            out.append({"id": p["id"], "result": "blocked", "reason": f"no {p['platform']} publisher is configured"})
            continue
        if dry_run:
            pre = getattr(fn, "preflight", None)
            if pre is None:
                out.append({"id": p["id"], "result": "would_publish"})
                continue
            try:
                plan = pre(p)
                if plan.get("duplicate"):
                    out.append({"id": p["id"], "result": "would_mark_published", "reason": "already live", **plan})
                else:
                    out.append({"id": p["id"], "result": "would_publish", **plan})
            except Exception as e:  # noqa: BLE001
                out.append({"id": p["id"], "result": "blocked" if getattr(e, "blocked", False) else "would_fail",
                            "reason": str(e)})
            continue
        if not _claim(p["id"]):
            out.append({"id": p["id"], "result": "skipped", "reason": "another run is already publishing it"})
            continue

        def log(msg, _id=p["id"]):
            with _lock, _conn() as c:
                _log(c, _id, "system", "progress", msg)

        try:
            res = fn(p, log) or {}
        except Exception as e:  # noqa: BLE001
            if getattr(e, "blocked", False):
                _finish(p["id"], "approved", "publish_blocked", str(e))
                out.append({"id": p["id"], "result": "blocked", "reason": str(e)})
            else:
                _finish(p["id"], "failed", "failed", str(e), error=str(e))
                out.append({"id": p["id"], "result": "failed", "error": str(e)})
            continue
        kind = "published_duplicate_found" if res.get("duplicate") else (
            "published_recovered" if res.get("recovered") else "published")
        _finish(p["id"], "published", kind, res.get("url") or "", published_at=_now(), external_url=res.get("url"),
                external_id=res.get("media_id"), error=None)
        out.append({"id": p["id"], "result": "already_live" if res.get("duplicate") else "published", "url": res.get("url")})
    return out


# ---- insights ---------------------------------------------------------------------------------
def save_insights(post_id, media_id, metrics, errors=None, at=None) -> dict:
    with _lock, _conn() as c:
        c.execute("INSERT INTO insights(post_id, media_id, fetched_at, metrics, errors) VALUES (?,?,?,?,?)",
                  (post_id, media_id, at or _now(), json.dumps(metrics or {}), json.dumps(errors or {})))
        if media_id:
            c.execute("UPDATE posts SET external_id=COALESCE(external_id, ?) WHERE id=?", (media_id, post_id))
    return latest_insights(post_id)


def insight_history(post_id) -> list[dict]:
    with _lock, _conn() as c:
        rows = c.execute("SELECT fetched_at, media_id, metrics, errors FROM insights WHERE post_id=? ORDER BY fetched_at",
                         (post_id,)).fetchall()
    return [{"at": r["fetched_at"], "media_id": r["media_id"], "metrics": json.loads(r["metrics"]),
             "errors": json.loads(r["errors"])} for r in rows]


def latest_insights(post_id):
    h = insight_history(post_id)
    return h[-1] if h else None


def insight_targets(post_id=None, reel_id=None, days=None, now=None) -> list[dict]:
    """Published Instagram posts to fetch insights for."""
    if post_id:
        posts = [get_post(post_id, with_events=False)]
    else:
        posts = [p for p in list_posts(platform="instagram", status="published") if not reel_id or p["reel_id"] == reel_id]
    if days:
        cutoff = datetime.fromisoformat((now or _now())).timestamp() - days * 86400
        posts = [p for p in posts if p["published_at"] and datetime.fromisoformat(p["published_at"]).timestamp() >= cutoff]
    bad = [p["id"] for p in posts if p["platform"] != "instagram" or p["status"] != "published"]
    if post_id and bad:
        raise PipelineError("insights are only available for published Instagram posts")
    return [p for p in posts if p["id"] not in bad]


def refresh_insights(fetch, post_id=None, reel_id=None, days=None, min_age_hours=0.0, now=None) -> list[dict]:
    """fetch(post) -> {"media_id", "metrics", "errors"}. Stores one timestamped snapshot per post."""
    now = now or _now()
    out = []
    for p in insight_targets(post_id, reel_id, days, now):
        last = latest_insights(p["id"])
        if last and min_age_hours and (datetime.fromisoformat(now) - datetime.fromisoformat(last["at"])).total_seconds() < min_age_hours * 3600:
            out.append({"id": p["id"], "result": "fresh", "at": last["at"]})
            continue
        try:
            res = fetch(p)
        except Exception as e:  # noqa: BLE001
            out.append({"id": p["id"], "result": "blocked" if getattr(e, "blocked", False) else "error", "error": str(e)})
            continue
        snap = save_insights(p["id"], res.get("media_id"), res.get("metrics"), res.get("errors"), at=now)
        out.append({"id": p["id"], "result": "saved", "variant": p["variant"], "reel_id": p["reel_id"], **snap})
    return out


def reel_report(reel_id=None, weights=None, lead=None) -> list[dict]:
    """Per reel_id: variants side by side (latest snapshot), history for charts, and the hook winner."""
    import importlib.util
    import sys as _sys

    name = "hermes_content_pipeline_scoring"
    sc = _sys.modules.get(name)
    if sc is None:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("scoring.py"))
        sc = importlib.util.module_from_spec(spec)
        _sys.modules[name] = sc
        spec.loader.exec_module(sc)
    posts = [p for p in list_posts(platform="instagram") if p["reel_id"] and (not reel_id or p["reel_id"] == reel_id)]
    groups: dict = {}
    for p in posts:
        groups.setdefault(p["reel_id"], []).append(p)
    out = []
    for rid, ps in sorted(groups.items()):
        rows = []
        for p in sorted(ps, key=lambda x: (x["variant"] or "~", x["scheduled_at"] or "")):
            hist = insight_history(p["id"])
            last = hist[-1] if hist else None
            rows.append({"post_id": p["id"], "variant": p["variant"], "status": p["status"], "trial": p["trial"],
                         "url": p["external_url"], "published_at": p["published_at"],
                         "latest": last["metrics"] if last else None, "fetched_at": last["at"] if last else None,
                         "history": [{"at": h["at"], **sc.inputs_from_snapshot(h["metrics"])} for h in hist]})
        scored = {r["variant"]: sc.inputs_from_snapshot(r["latest"]) for r in rows
                  if r["variant"] in sc.SCORED_VARIANTS and r["latest"]}
        result = sc.score_variants(scored, weights, sc.DEFAULT_LEAD if lead is None else lead)
        out.append({"reel_id": rid, "variants": rows, "score": result})
    return out
