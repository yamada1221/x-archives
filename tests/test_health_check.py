import datetime as dt
import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("health_check", Path("scripts/health_check.py"))
hc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hc)

NOW = dt.datetime(2026, 12, 7, 0, 0, tzinfo=dt.timezone.utc)


def ago(hours):
    return (NOW - dt.timedelta(hours=hours)).isoformat()


def artist(i="a1", handle="Example", **extra):
    return {"id": i, "x_account": handle, "x_user_id": i + "0", "tracking_mode": "record",
            "monitoring": {"status": "active", "last_checked_at": ago(2)}, **extra}


def job(**extra):
    return {"job_id": "j", "artist_id": "a1", "registered_handle": "Example", "state": "queued",
            "updated_at": ago(1), **extra}


def titles(findings, severity=None):
    return [f["title"] for f in findings if severity in (None, f["severity"])]


class HealthCheckTests(unittest.TestCase):
    def check(self, artists, jobs):
        return hc.check_data({"artists": artists}, {"jobs": jobs}, NOW)

    def test_healthy_data_has_no_problems(self):
        done = job(job_id="d", state="succeeded", receipt="https://archive.li/Ab123", updated_at=ago(5))
        a = artist(archives=[{"url": "https://archive.li/Ab123", "status": "done"}])
        self.assertEqual(titles(self.check([a], [done, job()])), [])

    def test_duplicates_orphans_and_unrecorded_success(self):
        a, b = artist(), artist("a2", "example")
        jobs = [job(artist_id="gone"), job(job_id="s", state="succeeded", receipt="https://archive.li/Zz999", updated_at=ago(1))]
        got = titles(self.check([a, b], jobs), "error")
        self.assertIn("同じXアカウントが重複して登録されています", got)
        self.assertIn("登録が消えたのに残っている保存依頼があります", got)
        self.assertIn("保存完了なのにトラッカーに記録されていない保存結果があります", got)

    def test_unsent_job_of_suspended_account_is_reported_after_twelve_hours(self):
        a = artist(monitoring={"status": "unavailable", "confirmed_reason": "suspended", "last_checked_at": ago(1)})
        done = job(job_id="d", state="succeeded", updated_at=ago(1))
        self.assertEqual(titles(self.check([a], [job(updated_at=ago(2)), done]), "error"), [])
        got = titles(self.check([a], [job(updated_at=ago(13)), done]), "error")
        self.assertIn("凍結・削除が確定したアカウントの未送信の依頼が残っています", got)
        sent = job(updated_at=ago(13), receipt="https://archive.li/Ab123")
        self.assertEqual(titles(self.check([a], [sent, done]), "error"), [])

    def test_stalled_queue_stuck_verification_and_old_monitoring(self):
        a = artist(monitoring={"status": "active", "last_checked_at": ago(40)})
        got = titles(self.check([a], [job(state="processing", updated_at=ago(80))]), "error")
        self.assertIn("保存結果の確認が3日以上進んでいない依頼があります", got)
        self.assertIn("保存待ちがあるのに3日以上1件も保存が完了していません", got)
        self.assertIn("アカウント監視が36時間以上実行されていません", got)

    def test_a_send_that_just_started_is_not_stuck(self):
        done = job(job_id="d", state="succeeded", updated_at=ago(1))
        fresh = job(state="submitting", updated_at=ago(24 * 26), submission_started_at=ago(1))
        self.assertEqual(titles(self.check([artist()], [fresh, done]), "error"), [])

    def test_a_hold_that_stops_the_queue_is_reported(self):
        done = job(job_id="d", state="succeeded", updated_at=ago(1))
        hold = job(job_id="h", state="needs_review", provider="archive.today", submission_started_at=ago(5),
                   receipt_recovery_required=True, last_error="送信済みの保存先タブを特定できません")
        waiting = job(job_id="w", state="opening", provider="archive.today")
        got = self.check([artist()], [hold, waiting, done])
        self.assertTrue(any("新しい保存 1件が止まっています" in t for t in titles(got, "warn")))
        self.assertFalse(any("止まっています" in t for t in titles(self.check([artist()], [hold, done]))))

    def test_owner_actions_are_reported_without_counting_review_as_a_bug(self):
        done = job(job_id="d", state="succeeded", updated_at=ago(1))
        jobs = [job(access_wait="human", updated_at=ago(30)), job(job_id="r", state="needs_review", last_error="x"), done]
        found = self.check([artist()], jobs)
        self.assertIn("手動確認待ちの依頼 1件", titles(found, "info"))
        self.assertTrue(any("人間確認" in t for t in titles(found, "warn")))

    def test_repeated_failures_warn_but_a_protected_account_waiting_is_informational(self):
        done = job(job_id="d", state="succeeded", updated_at=ago(1))
        failing = job(job_id="f", state="retry_wait", preflight_failures=4, last_error="プロフィール取得は判定不能です")
        protected = job(job_id="p", artist_id="a2", registered_handle="Locked", state="retry_wait", preflight_failures=3,
                        last_error="非公開アカウントのため保存を待機しています")
        found = self.check([artist(), artist("a2", "Locked")], [failing, protected, done])
        self.assertIn("同じ失敗を繰り返している依頼があります", titles(found, "warn"))
        self.assertIn("非公開のため公開を待っているアカウント 1件", titles(found, "info"))
        only_protected = self.check([artist(), artist("a2", "Locked")], [protected, done])
        self.assertEqual(titles(only_protected, "warn") + titles(only_protected, "error"), [])

    def test_noop_detection_ignores_formatting_and_volatile_timestamps(self):
        before = {"jobs": [{"id": 1, "updated_at": "a", "next_attempt_at": 1}], "x": {"verification_checked_at": "a"}}
        after = {"jobs": [{"id": 1, "updated_at": "b", "next_attempt_at": 2}], "x": {"verification_checked_at": "b"}}
        self.assertTrue(hc.is_noop(json.dumps(before, indent=2), json.dumps(after) + "\n"))
        after["jobs"][0]["state"] = "processing"
        self.assertFalse(hc.is_noop(json.dumps(before), json.dumps(after)))
        self.assertFalse(hc.is_noop(None, "{}"))

    def test_failed_and_cancelled_important_runs(self):
        runs = [{"name": "Monitor X accounts", "conclusion": "cancelled", "created_at": ago(3), "html_url": "u"},
                {"name": "Fetch All X Profiles", "conclusion": "cancelled", "created_at": ago(3), "html_url": "u"},
                {"name": "Verify saved Gyotaku profiles", "conclusion": "failure", "created_at": ago(3), "html_url": "u"},
                {"name": "Fetch Artist Profile", "conclusion": "failure", "created_at": ago(30), "html_url": "u"},
                {"name": "pages-build-deployment", "conclusion": "failure", "created_at": ago(1), "html_url": "u"}]
        got = hc.check_runs(runs, NOW)
        self.assertEqual([f["title"] for f in got][:2], ["失敗が続いている自動処理があります（2種類）", "中止された重要な自動処理があります"])
        self.assertEqual(len(got[1]["lines"]), 1)

    def test_failures_that_recovered_are_informational(self):
        runs = [{"name": "pages build and deployment", "conclusion": "startup_failure", "created_at": ago(5), "html_url": "u"},
                {"name": "pages build and deployment", "conclusion": "success", "created_at": ago(4), "html_url": "u"},
                {"name": "Fetch All X Profiles", "conclusion": "startup_failure", "created_at": ago(5), "html_url": "u"},
                {"name": "Fetch All X Profiles", "conclusion": "cancelled", "created_at": ago(3), "html_url": "u"},
                {"name": "Fetch All X Profiles", "conclusion": "success", "created_at": ago(4), "html_url": "u"}]
        got = hc.check_runs(runs, NOW)
        self.assertEqual([f["severity"] for f in got], ["info"])
        self.assertIn("回復", got[0]["title"])

    def test_issue_is_created_updated_and_closed(self):
        calls = []
        def fake(method, path, body=None):
            calls.append((method, path, body))
            return existing if method == "GET" else {}
        problem = [hc.finding("error", "x")]
        existing = []
        with patch.object(hc, "github", fake):
            hc.publish(problem, NOW)
        self.assertEqual(calls[-1][:2], ("POST", "/issues"))
        existing, calls = [{"number": 7, "body": hc.MARKER}], []
        with patch.object(hc, "github", fake):
            hc.publish(problem, NOW)
        self.assertEqual(calls[-1][:2], ("PATCH", "/issues/7"))
        calls = []
        with patch.object(hc, "github", fake):
            hc.publish([hc.finding("info", "only info")], NOW)
        self.assertEqual([c[:2] for c in calls[1:]], [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")])
        self.assertEqual(calls[-1][2]["state"], "closed")
        existing, calls = [], []
        with patch.object(hc, "github", fake):
            hc.publish([], NOW)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
