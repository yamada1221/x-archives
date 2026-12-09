"""Daily self-check for x-archives.

Reads the repository data, the recent git history and the GitHub Actions run
list, and reports anything that looks like a bug or needs the owner's action.
Findings are posted to a single GitHub Issue that is updated every day and
closed automatically once everything is healthy again.

Run locally without GitHub access:  python scripts/health_check.py --dry-run
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

ARTISTS = Path("data/artists.json")
JOBS = Path("data/archive_jobs.json")
MARKER = "<!-- x-archives-self-check -->"
TITLE = "自己点検"
TERMINAL = {"succeeded", "canceled", "skipped"}
IN_FLIGHT = {"processing", "verifying", "submission_unknown", "submitting"}
# Fields that legitimately change on their own; a commit that changes nothing
# else is noise (it rebuilds Pages and can race with real writers).
VOLATILE = {"next_attempt_at", "updated_at", "verification_checked_at"}
UNKNOWN_RECEIPT_ERRORS = {
    "受付結果が不明です。保存先の画面または検索結果で確認してください",
    "受付URLを確認できません。保存先の画面で確認してください",
    "受付URLを確認できません。保存先の検索結果から結果URLを指定してください",
}
PROTECTED_WAIT = "非公開アカウントのため保存を待機しています"
PAGES_WORKFLOWS = {"pages-build-deployment", "pages build and deployment"}
IMPORTANT_WORKFLOWS = {"Monitor X accounts", "Fetch Artist Profile", "Fetch Threads Profile", "Refresh Threads profiles"}
SIZE_WARN = 4 * 1024 * 1024  # the extension refuses GitHub responses over 8 MB (about 5.8 MB of JSON)
NOOP_COMMIT_LIMIT = 5


def parse_time(value) -> dt.datetime | None:
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(value / 1000, dt.timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def hours(now: dt.datetime, value) -> float:
    t = parse_time(value)
    return (now - t).total_seconds() / 3600 if t else float("inf")


def last_activity(job: dict):
    """Latest moment the job is known to have moved (updated_at is not bumped when a send starts)."""
    times = [parse_time(job.get(k)) for k in ("updated_at", "submission_started_at", "receipt_recovery_started_at")]
    times = [t for t in times if t]
    return max(times).isoformat() if times else None


def finding(severity: str, title: str, lines: list[str] | None = None) -> dict:
    return {"severity": severity, "title": title, "lines": lines or []}


def unreachable(artist: dict) -> bool:
    m = artist.get("monitoring") or {}
    return m.get("status") == "unavailable" and m.get("confirmed_reason") in ("suspended", "deleted")


# ---------------------------------------------------------------- data checks
def check_data(artists_doc: dict, jobs_doc: dict, now: dt.datetime) -> list[dict]:
    out: list[dict] = []
    artists = artists_doc.get("artists", [])
    jobs = jobs_doc.get("jobs", [])
    by_id = {a.get("id"): a for a in artists}

    for key, label in (("id", "ID"), ("x_user_id", "Xの数字ID")):
        dup = [k for k, n in Counter(a.get(key) for a in artists if a.get(key)).items() if n > 1]
        if dup:
            out.append(finding("error", f"{label}が重複している登録があります", [f"`{d}`" for d in dup[:10]]))
    handles = [k for k, n in Counter((a.get("x_account") or "").lower() for a in artists if a.get("x_account")).items() if n > 1]
    if handles:
        out.append(finding("error", "同じXアカウントが重複して登録されています", [f"@{h}" for h in handles[:10]]))

    active = [j for j in jobs if j.get("state") not in TERMINAL]
    orphans = [j for j in active if j.get("artist_id") not in by_id and j.get("kind") != "connection_test"]
    if orphans:
        out.append(finding("error", "登録が消えたのに残っている保存依頼があります",
                           [f"@{j.get('registered_handle')}（{j.get('state')}）" for j in orphans[:10]]))

    missing = []
    for j in jobs:
        a = by_id.get(j.get("artist_id"))
        if j.get("state") == "succeeded" and j.get("receipt") and a:
            urls = {e.get("url") for e in a.get("archives", [])} | {a.get("archive_url")}
            if j["receipt"] not in urls:
                missing.append(f"@{j.get('registered_handle')}: {j['receipt']}")
    if missing:
        out.append(finding("error", "保存完了なのにトラッカーに記録されていない保存結果があります", missing[:10]))

    gone = [j for j in active if j.get("kind") != "connection_test" and not j.get("receipt")
            and not j.get("submission_started_at") and unreachable(by_id.get(j.get("artist_id"), {}))
            and hours(now, last_activity(j)) > 12]
    if gone:
        out.append(finding("error", "凍結・削除が確定したアカウントの未送信の依頼が残っています",
                           [f"@{j.get('registered_handle')}（{j.get('target_kind', 'profile')}・{j.get('state')}）" for j in gone[:10]]))

    stuck = [j for j in active if j.get("state") in IN_FLIGHT and hours(now, last_activity(j)) > 72]
    if stuck:
        out.append(finding("error", "保存結果の確認が3日以上進んでいない依頼があります",
                           [f"@{j.get('registered_handle')}（{j.get('state')}）{j.get('last_error') or ''}" for j in stuck[:10]]))

    repeating = [j for j in active if j.get("state") == "retry_wait" and int(j.get("preflight_failures") or 0) >= 3]
    # A protected account cannot be saved until its owner makes it public; the
    # extension keeps retrying once a day. That is expected, not a malfunction.
    protected = [j for j in repeating if j.get("last_error") == PROTECTED_WAIT]
    failing = [j for j in repeating if j not in protected]
    if failing:
        out.append(finding("warn", "同じ失敗を繰り返している依頼があります",
                           [f"@{j.get('registered_handle')}: {j.get('last_error') or ''}" for j in failing[:10]]))
    if protected:
        out.append(finding("info", f"非公開のため公開を待っているアカウント {len({j.get('artist_id') for j in protected})}件",
                           [f"@{j.get('registered_handle')}（{j.get('target_kind') or 'profile'}）" for j in protected[:10]]))

    runnable = [j for j in active if j.get("state") != "needs_review"]
    if runnable:
        done = [parse_time(j.get("updated_at")) for j in jobs if j.get("state") == "succeeded"]
        latest = max((t for t in done if t), default=None)
        if not latest or (now - latest).total_seconds() > 3 * 86400:
            out.append(finding("error", "保存待ちがあるのに3日以上1件も保存が完了していません",
                               [f"保存待ち {len(runnable)}件、最後の完了: {latest.isoformat() if latest else 'なし'}"]))

    # Same rule as the extension's submissionHold: while one of these exists for a
    # provider, no new save is sent there, so the whole queue waits on the owner.
    holds = [j for j in active if j.get("access_wait") or j.get("receipt_recovery_required") or (
        j.get("state") == "needs_review" and j.get("submission_started_at") and not j.get("receipt")
        and j.get("last_error") in UNKNOWN_RECEIPT_ERRORS)]
    waiting = [j for j in runnable if j not in holds and j.get("state") in ("queued", "opening")]
    if holds and waiting:
        out.append(finding("warn", f"確認待ちの依頼があるため、新しい保存 {len(waiting)}件が止まっています（拡張機能の「保存先で確認」から対応してください）",
                           [f"@{j.get('registered_handle')}（{j.get('target_kind') or 'profile'}・{j.get('provider')}）: {j.get('last_error') or ''}" for j in holds[:10]]))

    waits = [j for j in active if j.get("access_wait") and hours(now, j.get("updated_at")) > 24
             and not (waiting and j in holds)]
    if waits:
        out.append(finding("warn", "保存先での人間確認が1日以上待たれています（拡張機能の「保存先で確認」から対応してください）",
                           [f"@{j.get('registered_handle')}（{j.get('target_kind', 'profile')}）" for j in waits[:10]]))

    review = [j for j in jobs if j.get("state") == "needs_review"]
    if review:
        out.append(finding("info", f"手動確認待ちの依頼 {len(review)}件",
                           [f"@{j.get('registered_handle')}: {j.get('last_error') or ''}" for j in review[:10]]))

    old_pending = []
    for a in artists:
        if a.get("tracking_mode") != "record":
            continue
        for e in a.get("archives", []):
            if e.get("status") == "pending" and hours(now, e.get("saved_at")) > 14 * 24:
                old_pending.append(f"@{a.get('x_account')}: {e.get('url')}")
    if old_pending:
        out.append(finding("info", f"2週間以上確認待ちの保存記録 {len(old_pending)}件", old_pending[:10]))

    checked = [parse_time((a.get("monitoring") or {}).get("last_checked_at")) for a in artists]
    latest_check = max((t for t in checked if t), default=None)
    if artists and (not latest_check or (now - latest_check).total_seconds() > 36 * 3600):
        out.append(finding("error", "アカウント監視が36時間以上実行されていません",
                           [f"最後の監視: {latest_check.isoformat() if latest_check else 'なし'}"]))
    return out


def check_sizes(paths: list[Path]) -> list[dict]:
    big = [f"{p}: {p.stat().st_size / 1024 / 1024:.1f}MB" for p in paths if p.exists() and p.stat().st_size > SIZE_WARN]
    return [finding("warn", "データファイルが大きくなっています（分割を検討してください）", big)] if big else []


# -------------------------------------------------------------- commit checks
def _strip(value):
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def is_noop(before: str | None, after: str | None) -> bool:
    """True when a data commit changes nothing but formatting or volatile timestamps."""
    if before is None or after is None:
        return False
    try:
        return _strip(json.loads(before)) == _strip(json.loads(after))
    except ValueError:
        return False


def git(*args: str) -> str | None:
    r = subprocess.run(["git", *args], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def check_commits(since: str = "24 hours ago") -> list[dict]:
    log = git("log", "--format=%H\t%s", f"--since={since}", "--", "data/artists.json", "data/archive_jobs.json") or ""
    noop, subjects = 0, Counter()
    for line in log.splitlines():
        sha, subject = line.split("\t", 1)
        files = [f for f in (git("show", "--name-only", "--format=", sha) or "").split() if f.startswith("data/") and f.endswith(".json")]
        if files and all(is_noop(git("show", f"{sha}~1:{f}"), git("show", f"{sha}:{f}")) for f in files):
            noop += 1
            subjects[subject] += 1
    if noop >= NOOP_COMMIT_LIMIT:
        return [finding("error", f"中身の変わらないコミットが24時間で{noop}回あります",
                        [f"{s}: {n}回" for s, n in subjects.most_common(5)])]
    return []


# ------------------------------------------------------------- workflow runs
def check_runs(runs: list[dict], now: dt.datetime) -> list[dict]:
    out = []
    recent = [r for r in runs if hours(now, r.get("created_at")) <= 24]
    failed = [r for r in recent if r.get("conclusion") in ("failure", "timed_out", "startup_failure")]
    # A workflow whose newest finished run succeeded has recovered (for example
    # after a GitHub-side outage); only a workflow still failing is a problem.
    latest: dict[str, dict] = {}
    for r in sorted(runs, key=lambda r: r.get("created_at") or ""):
        if r.get("status", "completed") == "completed" and r.get("conclusion") not in ("cancelled", "skipped", None):
            latest[r.get("name")] = r
    still = [r for r in failed if latest.get(r.get("name"), r).get("conclusion") != "success"]
    recovered = [r for r in failed if r not in still]
    if still:
        out.append(finding("error", f"失敗が続いている自動処理があります（{len({r.get('name') for r in still})}種類）",
                           [f"[{r.get('name')}]({r.get('html_url')}) {r.get('created_at')}" for r in still[:10]]))
    if recovered:
        names = Counter(r.get("name") for r in recovered)
        out.append(finding("info", f"一時的に失敗したがその後回復した自動処理 {len(recovered)}件（GitHub側の障害など）",
                           [f"{n}: {c}回" for n, c in names.most_common()]))
    cancelled = [r for r in recent if r.get("conclusion") == "cancelled" and r.get("name") in IMPORTANT_WORKFLOWS
                 and r.get("name") not in PAGES_WORKFLOWS]
    if cancelled:
        out.append(finding("error", "中止された重要な自動処理があります",
                           [f"[{r.get('name')}]({r.get('html_url')}) {r.get('created_at')}" for r in cancelled[:10]]))
    return out


def github(method: str, path: str, body: dict | None = None):
    repo, token = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "x-archives-self-check"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read() or b"null")


# ------------------------------------------------------------------- report
ICON = {"error": "🔴", "warn": "🟡", "info": "ℹ️"}


def render(findings: list[dict], now: dt.datetime) -> str:
    jst = now.astimezone(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")
    problems = [f for f in findings if f["severity"] != "info"]
    lines = [MARKER, f"最終点検: {jst} JST", "",
             f"**要確認 {len(problems)}件**" if problems else "**問題は見つかりませんでした**", ""]
    for f in sorted(findings, key=lambda f: ["error", "warn", "info"].index(f["severity"])):
        lines.append(f"### {ICON[f['severity']]} {f['title']}")
        lines += [f"- {line}" for line in f["lines"]]
        lines.append("")
    lines.append("この Issue は毎日の自己点検で自動更新され、問題がなくなると自動で閉じます。")
    return "\n".join(lines)


def publish(findings: list[dict], now: dt.datetime) -> None:
    problems = [f for f in findings if f["severity"] != "info"]
    issues = github("GET", "/issues?state=open&per_page=100") or []
    current = next((i for i in issues if MARKER in (i.get("body") or "") and "pull_request" not in i), None)
    body = render(findings, now)
    if problems:
        title = f"{TITLE}: 要確認 {len(problems)}件"
        if current:
            github("PATCH", f"/issues/{current['number']}", {"title": title, "body": body})
        else:
            github("POST", "/issues", {"title": title, "body": body})
    elif current:
        github("POST", f"/issues/{current['number']}/comments", {"body": "問題がなくなったため閉じます。\n\n" + body})
        github("PATCH", f"/issues/{current['number']}", {"state": "closed", "state_reason": "completed", "body": body})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="print the report instead of updating the Issue")
    args = parser.parse_args()
    now = dt.datetime.now(dt.timezone.utc)
    findings = check_data(json.loads(ARTISTS.read_text(encoding="utf-8")), json.loads(JOBS.read_text(encoding="utf-8")), now)
    findings += check_sizes([ARTISTS, JOBS])
    findings += check_commits()
    if os.environ.get("GITHUB_TOKEN") and os.environ.get("GITHUB_REPOSITORY"):
        try:
            findings += check_runs(github("GET", "/actions/runs?per_page=100").get("workflow_runs", []), now)
        except urllib.error.URLError as error:
            findings.append(finding("warn", "自動処理の実行履歴を取得できませんでした", [str(error)]))
    if args.dry_run or not os.environ.get("GITHUB_TOKEN"):
        print(render(findings, now))
    else:
        publish(findings, now)
        print(render(findings, now))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
