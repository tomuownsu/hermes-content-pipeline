"""Content Pipeline: agent tools for drafting/scheduling Instagram + LinkedIn posts.

The agent can create, edit, schedule and SUBMIT posts. It cannot approve them: approval exists
only as a REST route used by the desktop UI (see dashboard/plugin_api.py and store.py).
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

_NAME = "hermes_content_pipeline_store"
_PUB_NAME = "hermes_content_pipeline_publisher"
_CTX = None  # plugin context; its dispatch_tool reaches the Executor MCP


def _load(name, file):
    mod = sys.modules.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return mod


def _store():
    mod = _load(_NAME, "store.py")
    if "instagram" not in mod.PUBLISHERS and _CTX is not None and hasattr(_CTX, "dispatch_tool"):
        mod.PUBLISHERS["instagram"] = _load(_PUB_NAME, "publisher.py").build(_CTX.dispatch_tool)
    return mod


def _notify():
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event

        broadcast_plugin_event("content-pipeline", "changed", {})
    except Exception:
        pass


def _wrap(fn, notify=True):
    def handler(params, **kwargs):
        del kwargs
        s = _store()
        try:
            res = fn(s, params or {})
            if notify:
                _notify()
            return json.dumps({"success": True, **({"post": res} if isinstance(res, dict) and "id" in res else {"result": res})}, default=str)
        except s.PipelineError as e:
            return json.dumps({"success": False, "error": str(e)})
        except Exception as e:  # noqa: BLE001 - publisher/Executor errors from trial checks and insights
            return json.dumps({"success": False, "blocked": bool(getattr(e, "blocked", False)), "error": str(e)})
    return handler


_POST_ID = {"type": "string", "description": "Post id from content_list/content_create"}
_WHEN = {"type": "string", "description": "ISO 8601 WITH timezone offset, e.g. 2026-12-03T09:00:00-05:00 (Yuri is in America/New_York)"}
_PLAT = {"type": "string", "enum": ["instagram", "linkedin", "tiktok"]}
_ACCOUNT = {"type": "string", "enum": ["personal", "business"],
            "description": "Instagram account: personal = yurikorolevonline, business = @quantivizedsystems (verified before use). Required before submitting an Instagram post; never guessed."}
_OPTIONS = {"type": "object", "description": "Instagram options: share_to_feed (bool, non-trial reels; default true)",
            "properties": {"share_to_feed": {"type": "boolean"}}}
_TRIAL = {"type": "string", "enum": ["off", "manual", "auto"],
          "description": "Trial reel (shown to non-followers first): manual = graduate by hand in the app, auto = Instagram graduates it if it performs (SS_PERFORMANCE). Single-video reels only. Part of what gets approved."}
_VARIANT = {"type": "string", "enum": ["hookA", "hookB", "hookC", "winner-feed", "zoom-speed-trial", "rerun-feed"],
            "description": "Variant label for analytics (not posted; editing it keeps approval)"}
_REEL_ID = {"type": "string", "description": "Shared id grouping the variants of one reel, e.g. 2026-12-why-portals (not posted)"}
_SCORING = {"weights": {"type": "string", "description": "Optional override, e.g. 'views=1,avg_watch=1,comments=1'"},
            "lead": {"type": "number", "description": "Optional override of the winner's required lead (0.30 = 30%)"}}


def _publisher(s):
    pub = s.PUBLISHERS.get("instagram")
    if pub is None or not hasattr(pub, "insights"):
        raise s.PipelineError("the Instagram publisher isn't available in this process (Executor MCP needed)")
    return pub


def _fetch_insights(s, p):
    if not (p.get("post_id") or p.get("reel_id")):
        raise s.PipelineError("give post_id or reel_id")
    return {"results": s.refresh_insights(_publisher(s).insights, post_id=p.get("post_id"), reel_id=p.get("reel_id"))}


def _scoring_args(p):
    sc = _load("hermes_content_pipeline_scoring", "scoring.py")
    try:
        w = sc.parse_weights(p.get("weights") if p.get("weights") is not None else os.environ.get("CONTENT_PIPELINE_SCORE_WEIGHTS"))
        lead = float(p["lead"]) if p.get("lead") is not None else float(os.environ.get("CONTENT_PIPELINE_WINNER_LEAD") or sc.DEFAULT_LEAD)
    except ValueError as e:
        raise _store().PipelineError(str(e)) from e
    return w, lead


def register(ctx) -> None:
    global _CTX
    _CTX = ctx
    sys.modules.pop(_NAME, None)  # reload store.py / publisher.py on plugin reload
    sys.modules.pop(_PUB_NAME, None)
    def reg(name, desc, props, required, fn, notify=True):
        ctx.register_tool(
            name=name, toolset="content_pipeline",
            schema={"name": name, "description": desc, "parameters": {"type": "object", "properties": props, "required": required}},
            handler=_wrap(fn, notify),
        )

    reg("content_list",
        "List posts in the content pipeline (Instagram/LinkedIn calendar). Optional filters by date range, platform, status "
        "(draft, pending_approval, approved, rejected, published, failed, cancelled).",
        {"start": _WHEN, "end": _WHEN, "platform": _PLAT, "status": {"type": "string"}}, [],
        lambda s, p: {"posts": s.list_posts(p.get("start"), p.get("end"), p.get("platform"), p.get("status"))}, notify=False)

    reg("content_get", "Get one post with its full history of events.", {"post_id": _POST_ID}, ["post_id"],
        lambda s, p: s.get_post(p["post_id"]), notify=False)

    reg("content_create",
        "Create a DRAFT post. Instagram needs media (paths/URLs) before it can be submitted. Nothing is published: a human must approve in the Content Pipeline page first.",
        {"platform": _PLAT, "caption": {"type": "string"}, "media": {"type": "array", "items": {"type": "string"}},
         "scheduled_at": _WHEN, "notes": {"type": "string", "description": "Internal notes, never posted"},
         "account": _ACCOUNT, "options": _OPTIONS, "trial": _TRIAL, "variant": _VARIANT, "reel_id": _REEL_ID},
        ["platform"],
        lambda s, p: s.create_post(p["platform"], p.get("caption", ""), p.get("media"), p.get("scheduled_at"), p.get("notes", ""),
                                   account=p.get("account"), options=p.get("options"), trial=p.get("trial"),
                                   variant=p.get("variant"), reel_id=p.get("reel_id")))

    reg("content_update",
        "Edit a post's caption, media, platform, schedule, account, options, trial, notes, variant or reel_id. Editing anything but notes/variant/reel_id on a post that was pending or approved resets it to draft; it must be re-submitted and re-approved. Published posts: only variant and reel_id.",
        {"post_id": _POST_ID, "caption": {"type": "string"}, "media": {"type": "array", "items": {"type": "string"}},
         "platform": _PLAT, "scheduled_at": _WHEN, "notes": {"type": "string"}, "account": _ACCOUNT, "options": _OPTIONS,
         "trial": _TRIAL, "variant": _VARIANT, "reel_id": _REEL_ID}, ["post_id"],
        lambda s, p: s.update_post(p["post_id"], **{k: v for k, v in p.items() if k != "post_id"}))

    reg("content_submit",
        "Submit a draft for human approval (moves it to pending_approval). You cannot approve posts; tell Yuri it is waiting in the Content Pipeline page.",
        {"post_id": _POST_ID}, ["post_id"], lambda s, p: s.submit(p["post_id"]))

    reg("content_cancel", "Cancel a post so it will never be published.", {"post_id": _POST_ID}, ["post_id"],
        lambda s, p: s.cancel(p["post_id"]))

    reg("content_publish_due",
        "Publish approved posts whose scheduled time has passed (for a cron job). Only approved, unedited posts are eligible. "
        "Instagram goes through the Executor MCP: explicit account required, quota and duplicate checks first, publish never retried. "
        "Results: published, already_live (found on Instagram; marked published), blocked (stays approved, e.g. no account, quota, "
        "no media host), failed (needs a human), skipped. dry_run runs only the read-only checks.",
        {"dry_run": {"type": "boolean"}}, [], lambda s, p: {"results": s.publish_due(dry_run=bool(p.get("dry_run")))})

    reg("content_mark_published",
        "Record that an approved post already went live some other way (e.g. a one-off manual publish), with its https permalink, "
        "so the pipeline never publishes it again. Does not post anything.",
        {"post_id": _POST_ID, "url": {"type": "string", "description": "https permalink of the live post"},
         "note": {"type": "string"}}, ["post_id"],
        lambda s, p: s.mark_published(p["post_id"], p.get("url"), note=p.get("note", ""), media_id=p.get("media_id")))

    reg("content_trial_check",
        "SAFE TEST, never publishes: prove that trial reels reach Instagram as trials. Probes with an invalid trial value "
        "(Instagram must reject it), then builds a real trial container from the video and waits until it is ready, leaving "
        "it unpublished (expires in 24h). Run once with a test video before setting CONTENT_PIPELINE_TRIAL_REELS=1. "
        "Uses one or two container creations, no publishes.",
        {"account": _ACCOUNT, "video": {"type": "string", "description": "Test video: local path (staged via the media host) or https URL"},
         "trial": {"type": "string", "enum": ["manual", "auto"]}}, ["account", "video"],
        lambda s, p: _publisher(s).trial_check(p["account"], p["video"], p.get("trial") or "manual"), notify=False)

    reg("content_fetch_insights",
        "Fetch Instagram insights now for one published post (post_id) or every published variant of a reel (reel_id), "
        "store a timestamped snapshot each, and return them. Reels: views, reach, likes, comments, shares, saved, "
        "total_interactions, ig_reels_avg_watch_time (ms), ig_reels_video_view_total_time (ms), reels_skip_rate.",
        {"post_id": _POST_ID, "reel_id": _REEL_ID}, [],
        _fetch_insights)

    reg("content_refresh_insights",
        "Refresh job (for a cron): snapshot insights for every published Instagram post from the last `days` days (default 30), "
        "skipping posts snapshotted less than `min_age_hours` ago (default 6).",
        {"days": {"type": "number"}, "min_age_hours": {"type": "number"}}, [],
        lambda s, p: {"results": s.refresh_insights(_publisher(s).insights, days=float(p.get("days") or 30),
                                                    min_age_hours=float(6 if p.get("min_age_hours") is None else p["min_age_hours"]))})

    reg("content_reel_report",
        "Compare a reel's hook variants (hookA/B/C) on views, avg watch time and comments from the latest snapshots, with the "
        "winner score: each metric normalised to the best variant, weighted average; a winner needs a >= lead (default 30%) "
        "over the runner-up, else 'no clear winner'. Also returns snapshot history for charts.",
        {"reel_id": _REEL_ID, **_SCORING}, [],
        lambda s, p: {"reels": s.reel_report(p.get("reel_id"), *_scoring_args(p))}, notify=False)
