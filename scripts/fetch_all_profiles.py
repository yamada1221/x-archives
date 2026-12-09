from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

try:
    from fetch_artist import fetch_x_profile, update_artist_from_profile
except ModuleNotFoundError:
    from scripts.fetch_artist import fetch_x_profile, update_artist_from_profile

DATA_PATH = Path("data/artists.json")


def load_data() -> dict:
    with DATA_PATH.open(encoding="utf-8") as f:
        return json.load(f)


def save_data(data: dict) -> None:
    with DATA_PATH.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")  # same format as every other writer; avoids no-op commits


def normalize_x_account(value: object) -> str:
    return str(value or "").strip().lstrip("@").lower()


def _empty(value: object) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _threads_account(artist: dict) -> str:
    return str(artist.get("threads_account") or "").strip().lstrip("@").lower()


def _conflicting(kept: dict, other: dict, value) -> bool:
    """Both entries hold a value for this identity, and the values differ."""
    a, b = value(kept), value(other)
    return bool(a and b and a != b)


def merge_duplicate_artist(target: dict, duplicate: dict) -> None:
    """Fold a duplicate registration into ``target`` without losing its records.

    The duplicate entry is deleted afterwards, so anything only it holds
    (archive results, numeric ID, monitoring, Threads, mute observations…)
    must be carried over; ``target`` keeps its own values where it has them.
    """
    if target.get("tracking_mode") != "record" and duplicate.get("tracking_mode") == "record":
        target["tracking_mode"] = "record"

    archives = target.get("archives") if isinstance(target.get("archives"), list) else []
    known_urls = {entry.get("url") for entry in archives if isinstance(entry, dict)}
    for entry in duplicate.get("archives") or []:
        if isinstance(entry, dict) and entry.get("url") not in known_urls:
            archives.append(entry)
            known_urls.add(entry.get("url"))
    if archives:
        target["archives"] = archives
    if target.get("archive_status") != "done" and duplicate.get("archive_status") == "done" and duplicate.get("archive_url"):
        for field in ("archive_status", "archive_url", "archive_provider", "archive_target_url", "archive_checked_at"):
            if field in duplicate:
                target[field] = duplicate[field]

    observations = duplicate.get("x_mute_observations")
    if isinstance(observations, dict) and observations:
        target["x_mute_observations"] = {**observations, **(target.get("x_mute_observations") or {})}
    if duplicate.get("x_muted"):
        target["x_muted"] = True

    existing_works = target.setdefault("works", [])
    seen = {(item.get("url"), item.get("saved_at"), item.get("memo")) for item in existing_works if isinstance(item, dict)}
    for work in duplicate.get("works", []) or []:
        if not isinstance(work, dict):
            continue
        key = (work.get("url"), work.get("saved_at"), work.get("memo"))
        if key not in seen:
            existing_works.append(work)
            seen.add(key)

    for field in ("note", "pixiv_user", "avatar_url", "profile_fetched_at"):
        if not target.get(field) and duplicate.get(field):
            target[field] = duplicate[field]

    if target.get("fetch_status") != "done" and duplicate.get("fetch_status") == "done":
        target["fetch_status"] = "done"
        if duplicate.get("name"):
            target["name"] = duplicate["name"]

    # Threads data belongs to its Threads account: when only the duplicate has
    # one, take its Threads identity and data together, never field by field
    # (deduplicate_artists keeps both entries when the two accounts differ).
    if not _threads_account(target) and _threads_account(duplicate):
        for field in [f for f in target if f.startswith("threads_")]:
            del target[field]
        target.update({f: v for f, v in duplicate.items() if f.startswith("threads_")})

    # Fill every other field the kept entry lacks (numeric ID, monitoring,
    # status history, bio, auto-archive settings, …). Threads fields are filled
    # only when both entries refer to the same Threads account (or neither has one).
    same_threads = _threads_account(target) == _threads_account(duplicate)
    for field, value in duplicate.items():
        if field == "id" or (field.startswith("threads_") and not same_threads):
            continue
        if _empty(target.get(field)) and not _empty(value):
            target[field] = value


def deduplicate_artists(artists: list[dict]) -> tuple[list[dict], int]:
    result: list[dict] = []
    by_x: dict[str, dict] = {}
    removed = 0

    for artist in artists:
        username = normalize_x_account(artist.get("x_account"))
        if not username:
            result.append(artist)
            continue

        existing = by_x.get(username)
        if existing is None:
            by_x[username] = artist
            result.append(artist)
            continue

        if _conflicting(existing, artist, lambda a: str(a.get("x_user_id") or "")):
            # Same handle, different people (the handle was released and reused).
            # Merging would mix two accounts' records; keep both for the owner.
            print(f"dedupe: kept @{username} twice: numeric IDs {existing.get('x_user_id')} and {artist.get('x_user_id')} differ")
            result.append(artist)
            continue
        if _conflicting(existing, artist, _threads_account) or \
                _conflicting(existing, artist, lambda a: str(a.get("threads_share_url") or "")):
            # Different Threads accounts: one entry cannot hold both, and copying
            # one account's posts under the other would mix their histories.
            print(f"dedupe: kept @{username} twice: Threads accounts differ")
            result.append(artist)
            continue

        merge_duplicate_artist(existing, artist)
        removed += 1
        print(f"dedupe: merged duplicate @{username} (kept id={existing.get('id')})")

    return result, removed


def already_fetched(artist: dict) -> bool:
    return (
        artist.get("fetch_status") == "done"
        and bool(artist.get("avatar_url"))
        and bool(artist.get("profile_fetched_at"))
    )


def main() -> None:
    mode = os.environ.get("FETCH_MODE", "missing_only").strip()
    if mode not in {"missing_only", "all"}:
        raise SystemExit(f"Unsupported FETCH_MODE: {mode}")

    delay_seconds = float(os.environ.get("FETCH_DELAY_SECONDS", "3"))
    data = load_data()

    success = 0
    failed = 0
    skipped = 0

    artists, duplicates_removed = deduplicate_artists(data.get("artists", []))
    data["artists"] = artists
    if duplicates_removed:
        save_data(data)

    print(f"Bulk profile fetch: mode={mode}; artists={len(artists)}; duplicates_removed={duplicates_removed}")

    for index, artist in enumerate(artists, start=1):
        username = str(artist.get("x_account", "")).strip().lstrip("@")
        if not username:
            print(f"[{index}/{len(artists)}] skip: no x_account")
            skipped += 1
            continue

        if mode == "missing_only" and already_fetched(artist):
            print(f"[{index}/{len(artists)}] skip @{username}: already fetched")
            skipped += 1
            continue

        print(f"[{index}/{len(artists)}] fetch @{username}")
        try:
            profile = asyncio.run(fetch_x_profile(username, artist["x_user_id"]) if artist.get("x_user_id") else fetch_x_profile(username))
        except Exception as exc:
            profile = None
            print(f"  error: {type(exc).__name__}: {exc}")

        if update_artist_from_profile(artist, profile):
            success += 1
            print(f"  done: {artist.get('name', username)}")
        else:
            failed += 1
            print("  failed: keeping existing profile data")

        save_data(data)

        if index < len(artists) and delay_seconds > 0:
            time.sleep(delay_seconds)

    print(
        f"Summary: success={success}; failed={failed}; skipped={skipped}; "
        f"duplicates_removed={duplicates_removed}"
    )
    save_data(data)


if __name__ == "__main__":
    main()
