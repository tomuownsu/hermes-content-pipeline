import json
import sqlite3
import threading
import unittest

from helpers import FakeExecutor, fresh_store, load

pub = load("cp_test_publisher", "publisher.py")

CAP = "Most architecture firms aren't short on software. They're short on time."
WHEN = "2026-12-04T17:00:00+00:00"
PAST = "2026-12-05T00:00:00+00:00"
IMGS = ["https://cdn.example.com/a.png", "https://cdn.example.com/b.png"]


def approved(s, **kw):
    args = dict(platform="instagram", caption=CAP, media=IMGS, scheduled_at=WHEN, account="business")
    args.update(kw)
    p = s.create_post(args.pop("platform"), args.pop("caption"), args.pop("media"), args.pop("scheduled_at"),
                      account=args.pop("account"), options=args.pop("options", None), trial=args.pop("trial", None),
                      variant=args.pop("variant", None), reel_id=args.pop("reel_id", None))
    s.submit(p["id"])
    return s.approve(p["id"])


def wire(s, ex, **kw):
    s.PUBLISHERS["instagram"] = pub.InstagramPublisher(pub.Executor(ex.dispatch), sleep=lambda _: None, **kw)


class LegacyCompat(unittest.TestCase):
    def test_posts_approved_before_accounts_keep_their_approval(self):
        """The live 'About us' post (no account) must stay approval_valid after upgrading."""
        s = fresh_store()
        p = s.create_post("instagram", CAP, IMGS, WHEN)
        with sqlite3.connect(s._db_path()) as c:  # approve the old way: old hash formula, as v0.4 did
            old = json.dumps(["instagram", CAP, IMGS, WHEN], sort_keys=True)
            import hashlib
            c.execute("UPDATE posts SET status='approved', approved_hash=? WHERE id=?",
                      (hashlib.sha256(old.encode()).hexdigest(), p["id"]))
        self.assertTrue(s.get_post(p["id"])["approval_valid"])

    def test_old_database_gets_the_new_columns(self):
        s = fresh_store()
        with sqlite3.connect(s._db_path()) as c:
            c.execute("CREATE TABLE posts (id TEXT PRIMARY KEY, platform TEXT NOT NULL, status TEXT NOT NULL,"
                      " caption TEXT NOT NULL DEFAULT '', media TEXT NOT NULL DEFAULT '[]', scheduled_at TEXT,"
                      " notes TEXT NOT NULL DEFAULT '', approved_at TEXT, approved_hash TEXT, rejected_reason TEXT,"
                      " published_at TEXT, external_url TEXT, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
            c.execute("INSERT INTO posts(id,platform,status,caption,media,created_at,updated_at) VALUES"
                      " ('old1','instagram','draft','hi','[]','x','x')")
        p = s.get_post("old1")
        self.assertIsNone(p["account"])
        self.assertEqual(p["options"], {})


class AccountRules(unittest.TestCase):
    def test_submit_requires_an_account_for_instagram(self):
        s = fresh_store()
        p = s.create_post("instagram", CAP, IMGS, WHEN)
        with self.assertRaisesRegex(s.PipelineError, "account"):
            s.submit(p["id"])

    def test_unknown_account_rejected(self):
        s = fresh_store()
        with self.assertRaises(s.PipelineError):
            s.create_post("instagram", CAP, IMGS, WHEN, account="muntin")

    def test_setting_account_on_an_approved_post_resets_approval(self):
        s = fresh_store()
        p = approved(s, account="personal")
        p = s.update_post(p["id"], account="business")
        self.assertEqual(p["status"], "draft")
        self.assertFalse(p["approval_valid"])

    def test_notes_edit_keeps_approval(self):
        s = fresh_store()
        p = approved(s)
        p = s.update_post(p["id"], notes="hello")
        self.assertEqual(p["status"], "approved")
        self.assertTrue(p["approval_valid"])

    def test_more_than_ten_items_rejected_at_submit(self):
        s = fresh_store()
        p = s.create_post("instagram", CAP, [f"https://x/{i}.png" for i in range(11)], WHEN, account="business")
        with self.assertRaisesRegex(s.PipelineError, "at most 10"):
            s.submit(p["id"])


class Publishing(unittest.TestCase):
    def test_carousel_children_in_order_then_publish(self):
        s = fresh_store()
        ex = FakeExecutor()
        wire(s, ex)
        p = approved(s, media=["https://x/1.png", "https://x/2.mp4", "https://x/3.png"])
        [r] = s.publish_due(now=PAST)
        self.assertEqual(r["result"], "published", r)
        self.assertEqual(r["url"], "https://www.instagram.com/p/LIVE1/")
        creates = [p_["input"] for path, p_ in ex.calls if path.endswith("createContainer")]
        self.assertEqual(creates[0], {"isCarouselItem": True, "imageUrl": "https://x/1.png"})
        self.assertEqual(creates[1], {"isCarouselItem": True, "videoUrl": "https://x/2.mp4", "mediaType": "VIDEO"})
        self.assertEqual(creates[2], {"isCarouselItem": True, "imageUrl": "https://x/3.png"})
        self.assertEqual(creates[3], {"mediaType": "CAROUSEL", "children": ["c1", "c2", "c3"], "caption": CAP})
        self.assertNotIn("caption", creates[0])
        self.assertEqual(ex.paths().count("publishing.publish"), 1)
        # quota + duplicate check happen before anything is created
        self.assertEqual(ex.paths()[:3], ["profile.get", "publishing.getLimit", "media.list"])
        got = s.get_post(p["id"])
        self.assertEqual(got["status"], "published")
        self.assertEqual(got["external_url"], "https://www.instagram.com/p/LIVE1/")
        self.assertTrue(got["published_at"])
        self.assertTrue(all(acc == pub.ACCOUNTS["business"] for acc in
                            (json.loads(json.dumps(p_))["accountId"] for _, p_ in ex.calls)))

    def test_single_image(self):
        s = fresh_store()
        ex = FakeExecutor()
        wire(s, ex)
        approved(s, media=["https://x/1.jpg"], account="personal")
        [r] = s.publish_due(now=PAST)
        self.assertEqual(r["result"], "published")
        create = [p_ for path, p_ in ex.calls if path.endswith("createContainer")][0]
        self.assertEqual(create["input"], {"imageUrl": "https://x/1.jpg", "caption": CAP})
        self.assertEqual(create["accountId"], pub.ACCOUNTS["personal"])

    def test_reel_waits_for_processing(self):
        s = fresh_store()
        ex = FakeExecutor(status_seq=["IN_PROGRESS", "IN_PROGRESS", "FINISHED"])
        wire(s, ex)
        approved(s, media=["https://x/reel.mp4"], options={"share_to_feed": False})
        [r] = s.publish_due(now=PAST)
        self.assertEqual(r["result"], "published")
        create = [p_["input"] for path, p_ in ex.calls if path.endswith("createContainer")][0]
        self.assertEqual(create, {"mediaType": "REELS", "videoUrl": "https://x/reel.mp4", "caption": CAP, "shareToFeed": False})
        self.assertEqual(ex.paths().count("publishing.getContainerStatus"), 3)

    def test_container_error_fails_without_publishing(self):
        s = fresh_store()
        ex = FakeExecutor(status_seq=["ERROR"])
        wire(s, ex)
        p = approved(s, media=["https://x/reel.mp4"])
        [r] = s.publish_due(now=PAST)
        self.assertEqual(r["result"], "failed")
        self.assertNotIn("publishing.publish", ex.paths())
        self.assertEqual(s.get_post(p["id"])["status"], "failed")

    def test_trial_reel_blocked_unless_enabled(self):
        s = fresh_store()
        ex = FakeExecutor()
        wire(s, ex)
        p = approved(s, media=["https://x/reel.mp4"], trial="manual")
        [r] = s.publish_due(now=PAST)
        self.assertEqual(r["result"], "blocked")
        self.assertIn("CONTENT_PIPELINE_TRIAL_REELS", r["reason"])
        self.assertEqual(ex.paths(), ["profile.get"])
        self.assertEqual(s.get_post(p["id"])["status"], "approved")


class Safety(unittest.TestCase):
    def test_no_account_is_blocked_and_nothing_is_called(self):
        """Posts approved before accounts existed (like 'About us') are never published by the plugin."""
        s = fresh_store()
        ex = FakeExecutor()
        wire(s, ex)
        p = s.create_post("instagram", CAP, IMGS, WHEN)
        with sqlite3.connect(s._db_path()) as c:
            c.execute("UPDATE posts SET status='approved', approved_hash=? WHERE id=?", (s.content_hash(p), p["id"]))
        [r] = s.publish_due(now=PAST)
        self.assertEqual(r["result"], "blocked")
        self.assertIn("no Instagram account", r["reason"])
        self.assertEqual(ex.calls, [])
        self.assertEqual(s.get_post(p["id"])["status"], "approved")

    def test_already_live_is_marked_published_not_reposted(self):
        s = fresh_store()
        ex = FakeExecutor(recent=[{"id": "m0", "caption": "  " + CAP.replace(" ", "\n", 1), "permalink": "https://www.instagram.com/p/OLD/"}])
        wire(s, ex)
        p = approved(s)
        [r] = s.publish_due(now=PAST)
        self.assertEqual(r["result"], "already_live")
        self.assertNotIn("publishing.createContainer", ex.paths())
        got = s.get_post(p["id"])
        self.assertEqual(got["status"], "published")
        self.assertEqual(got["external_url"], "https://www.instagram.com/p/OLD/")

    def test_captions_missing_from_media_list_blocks(self):
        s = fresh_store()
        ex = FakeExecutor(recent=[{"id": "m0"}, {"id": "m9"}])
        wire(s, ex)
        approved(s)
        [r] = s.publish_due(now=PAST)
        self.assertEqual(r["result"], "blocked")
        self.assertNotIn("publishing.createContainer", ex.paths())

    def test_quota_exhausted_blocks(self):
        s = fresh_store()
        ex = FakeExecutor(quota_used=100)
        wire(s, ex)
        p = approved(s)
        [r] = s.publish_due(now=PAST)
        self.assertEqual(r["result"], "blocked")
        self.assertIn("quota", r["reason"])
        self.assertEqual(s.get_post(p["id"])["status"], "approved")

    def test_publish_error_not_live_is_failed_and_not_retried(self):
        s = fresh_store()
        ex = FakeExecutor(publish="error")
        wire(s, ex)
        p = approved(s)
        [r] = s.publish_due(now=PAST)
        self.assertEqual(r["result"], "failed")
        self.assertIn("Not retried", r["error"])
        self.assertEqual(ex.paths().count("publishing.publish"), 1)
        self.assertEqual(s.get_post(p["id"])["status"], "failed")
        self.assertEqual(s.publish_due(now=PAST), [])  # failed posts are not picked up again

    def test_publish_error_but_live_is_recovered(self):
        s = fresh_store()
        ex = FakeExecutor(publish="error_but_live")
        wire(s, ex)
        p = approved(s)
        [r] = s.publish_due(now=PAST)
        self.assertEqual(r["result"], "published")
        self.assertEqual(ex.paths().count("publishing.publish"), 1)
        self.assertEqual(s.get_post(p["id"])["external_url"], "https://www.instagram.com/p/LIVE1/")

    def test_second_run_does_not_publish_again(self):
        s = fresh_store()
        ex = FakeExecutor()
        wire(s, ex)
        approved(s)
        s.publish_due(now=PAST)
        self.assertEqual(s.publish_due(now=PAST), [])
        self.assertEqual(ex.paths().count("publishing.publish"), 1)

    def test_concurrent_runs_publish_once(self):
        s = fresh_store()
        ex = FakeExecutor()
        gate = threading.Event()
        real = ex.dispatch

        def slow(tool, args):
            gate.wait(2)
            return real(tool, args)
        s.PUBLISHERS["instagram"] = pub.InstagramPublisher(pub.Executor(slow), sleep=lambda _: None)
        approved(s)
        results = []
        ts = [threading.Thread(target=lambda: results.extend(s.publish_due(now=PAST))) for _ in range(2)]
        for t in ts:
            t.start()
        gate.set()
        for t in ts:
            t.join()
        # The loser either sees the claim ("skipped") or no longer sees an approved post at all.
        self.assertEqual([r["result"] for r in results if r["result"] != "skipped"], ["published"])
        self.assertEqual(ex.paths().count("publishing.publish"), 1)

    def test_unapproved_and_edited_posts_are_untouched(self):
        s = fresh_store()
        ex = FakeExecutor()
        wire(s, ex)
        d = s.create_post("instagram", CAP, IMGS, WHEN, account="business")
        s.submit(d["id"])  # pending only
        e = approved(s)
        with sqlite3.connect(s._db_path()) as c:  # content changed behind the API's back
            c.execute("UPDATE posts SET caption='changed' WHERE id=?", (e["id"],))
        out = s.publish_due(now=PAST)
        self.assertEqual([r["result"] for r in out], ["skipped"])
        self.assertEqual(ex.calls, [])

    def test_not_due_yet(self):
        s = fresh_store()
        ex = FakeExecutor()
        wire(s, ex)
        approved(s)
        self.assertEqual(s.publish_due(now="2026-12-04T16:59:00+00:00"), [])

    def test_dry_run_is_read_only(self):
        s = fresh_store()
        ex = FakeExecutor()
        wire(s, ex)
        p = approved(s)
        [r] = s.publish_due(now=PAST, dry_run=True)
        self.assertEqual(r["result"], "would_publish")
        self.assertEqual(r["kind"], "carousel")
        self.assertEqual(set(ex.paths()), {"profile.get", "publishing.getLimit", "media.list"})
        self.assertEqual(s.get_post(p["id"])["status"], "approved")

    def test_local_files_without_media_host_are_blocked(self):
        s = fresh_store()
        ex = FakeExecutor()
        wire(s, ex)
        p = approved(s, media=["/root/slide1.png"])
        [r] = s.publish_due(now=PAST)
        self.assertEqual(r["result"], "blocked")
        self.assertIn("media host", r["reason"])
        self.assertNotIn("publishing.createContainer", ex.paths())
        self.assertEqual(s.get_post(p["id"])["status"], "approved")

    def test_executor_missing_is_blocked(self):
        s = fresh_store()
        s.PUBLISHERS["instagram"] = pub.InstagramPublisher(
            pub.Executor(lambda t, a: json.dumps({"error": "Unknown tool: mcp__executor__execute"})))
        p = approved(s)
        [r] = s.publish_due(now=PAST)
        self.assertEqual(r["result"], "blocked")
        self.assertIn("Executor", r["reason"])
        self.assertEqual(s.get_post(p["id"])["status"], "approved")

    def test_mark_published(self):
        s = fresh_store()
        p = approved(s)
        p = s.mark_published(p["id"], "https://www.instagram.com/p/X/", note="cron 19f7d4ec2345")
        self.assertEqual(p["status"], "published")
        with self.assertRaises(s.PipelineError):
            s.mark_published(p["id"], "https://www.instagram.com/p/X/")
        q = approved(s, caption="other")
        with self.assertRaises(s.PipelineError):
            s.mark_published(q["id"], "javascript:alert(1)")


if __name__ == "__main__":
    unittest.main()
