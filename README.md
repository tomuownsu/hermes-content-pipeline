# content-pipeline
Hermes plugin: Instagram + LinkedIn content calendar with a human approval gate. Shared across all profiles (`~/.hermes/content-pipeline/posts.db`).
Only the desktop UI can approve; any edit resets approval.
Install: `hermes plugins install Snoe0/content-pipeline` (server) and the desktop app via Settings → Capabilities → Plugins → Install from Git (check "Desktop").

## Publishing to Instagram
`content_publish_due` publishes approved, due, unedited posts through the **Executor MCP** (`mcp__executor__execute`), so it must run in a profile where Executor is connected (e.g. a cron job in `somed`). LinkedIn still reports `blocked`.

- **Account is explicit.** Instagram posts need `account: personal | business` (yurikorolevonline / @quantivizedsystems) before they can be submitted. Posts without one are never published (`blocked`), so nothing is guessed. Setting or changing the account resets approval.
- **Order of a run:** claim the post (`approved → publishing`, atomic, so two runs can't both publish) → `getLimit` quota → `media.list` duplicate check (same caption already live → marked `published` with that permalink, nothing posted) → stage media → `createContainer` (carousel items in order, then the carousel / reel / image) → wait for `FINISHED` → `publish` **once** → `media.get` permalink + media id.
- **`publish` is never retried.** If it errors, `media.list` decides: live → `published`; not live → `failed` with the error (a human re-submits).
- **Results:** `published`, `already_live`, `blocked` (stays approved and is tried next run: no account, quota, Executor not connected, no media host, trial not confirmed), `failed` (needs a human), `skipped`. A post stuck in `publishing` means a run died mid-publish: check Instagram, then `content_mark_published` or cancel it.
- **`dry_run`** only runs the read-only checks (quota, duplicates, account, media types).
- **`content_mark_published`** records a post that went live some other way, so it is never published again.

## Reels, trial reels and variants
- A single `.mp4/.mov` posts as `REELS` (`options.share_to_feed`, default true).
- **`trial`: `off` | `manual` | `auto`.** Sends Meta's `trial_params.graduation_strategy` (`MANUAL` / `SS_PERFORMANCE`); trial reels are shown to non-followers first. Single-video reels only. The trial setting is part of what gets approved.
- **Trial safety.** Instagram doesn't let you read a container's trial setting back, and Executor's `createContainer` signature doesn't list it, so a silently dropped setting would post to all followers. Before every trial publish the plugin **proves** the setting reaches Instagram. It creates a probe container with an *invalid* `graduation_strategy`; Instagram must reject it with a trial-related error, at creation or while processing. It tries `trial_params` then `trialParams` and uses the spelling that was proven. If nothing is proven, the post is `blocked` and nothing is published. Probe containers are never published and expire in 24h.
- **Trial reels are off until you turn them on:** `CONTENT_PIPELINE_TRIAL_REELS=1`. First run **`content_trial_check(account, video, trial)`** once with a test video. It runs the probe, builds a real trial container, waits until it's ready, and **never publishes**. Read its `probe_evidence` before turning trials on.
- **`variant`** (`hookA`, `hookB`, `hookC`, `winner-feed`, `zoom-speed-trial`, `rerun-feed`) and **`reel_id`** group a reel's posts for analytics. They aren't posted, editing them keeps approval, and they can still be changed after publishing.

## Analytics
- **`content_fetch_insights(post_id | reel_id)`** fetches now and stores a timestamped snapshot per published post.
- **`content_refresh_insights(days=30, min_age_hours=6)`** does the same for every recent published post. Run it from a cron job, e.g. every 6 hours, in a profile with Executor.
- **Metrics:**
  - Reels: `views, reach, likes, comments, shares, saved, total_interactions, ig_reels_avg_watch_time, ig_reels_video_view_total_time, reels_skip_rate`.
  - Feed posts: the first seven.
  - If Instagram rejects one metric, the rest are fetched one by one and the failure is recorded per metric.
- **No retention curve:** Meta's API has none, only average/total watch time and skip rate. The **Reels** view on the Content page shows instead:
  - hookA/B/C side by side (views, avg watch time, comments, reach, shares, score);
  - views and average watch time over time, per hook.
- **Winner score** (`scoring.py`, pure):
  - Each metric is divided by the best hook's value, then the metrics are weighted and averaged, giving a score from 0 to 1.
  - The top hook wins only with a ≥ 30% lead over the runner-up; otherwise "no clear winner".
  - Only hookA/B/C compete.
  - Settings: `CONTENT_PIPELINE_SCORE_WEIGHTS=views=1,avg_watch=1,comments=1` and `CONTENT_PIPELINE_WINNER_LEAD=0.30`, or the `weights` / `lead` arguments of `content_reel_report`.

## Public media hosting
Instagram downloads media from public URLs. Media that are already `https://` URLs are used as is. Meta documents **JPEG** as the supported image format; PNG has worked in a live container test (Dec 2026), but prefer `.jpg` for slides. Local files need a host, chosen with `CONTENT_PIPELINE_MEDIA_HOST`:

| Host | Settings | Notes |
|---|---|---|
| `r2` (**default**) | `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`; optional `R2_URL_TTL_SECONDS` (default 3600) | Uploads to a **private** Cloudflare R2 bucket, gives Instagram 1-hour presigned HTTPS links, deletes the objects after the attempt (success or failure). Uploads carry a signed `Content-Type` from the file suffix (`image/jpeg`, `image/png`, `video/mp4`, `video/quicktime`). Instagram accepted these presigned URLs in a live container test. No open ports. Missing keys → local files are `blocked`; public URLs still work. |
| `ephemeral` | `CONTENT_PIPELINE_PUBLIC_BASE` (e.g. `http://50.6.205.114:8765`), optional `CONTENT_PIPELINE_PUBLIC_PORT`, `CONTENT_PIPELINE_UFW=0` to skip ufw | Serves copies under a random path from this machine for one publish, `ufw allow` only while it runs, all closed/removed in `finally`. Plain HTTP on the VPS IP. |
| `none` | none | Public URLs only; local files → `blocked`. |

### R2 setup
1. Cloudflare dashboard → **R2 Object Storage** → enable R2 (free tier is enough).
2. **Create bucket** `muntin-ig-staging`. Leave it **private**: no public access, no custom domain, no r2.dev URL.
3. R2 → **Manage API tokens** → **Create API token**: permission **Object Read & Write**, **Apply to specific buckets only** → `muntin-ig-staging`; TTL as you like. Copy the *Access Key ID* and *Secret Access Key* (shown once).
4. Note the **Account ID** (R2 overview page, or in the S3 endpoint `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`).
5. Add these to the server's `~/.hermes/.env` (or the profile's `.env` that runs publishing), then restart the gateway:
   ```
   CONTENT_PIPELINE_MEDIA_HOST=r2
   R2_ACCOUNT_ID=...
   R2_ACCESS_KEY_ID=...
   R2_SECRET_ACCESS_KEY=...
   R2_BUCKET=muntin-ig-staging
   ```

## Tests
`cd tests && python -m unittest` (stdlib only; the Executor is faked, nothing reaches Instagram).
