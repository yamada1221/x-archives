"""
fetch_artist.py
- 環境変数 ARTIST_ID, X_ACCOUNT を受け取る
- 公開エンドポイントを使ってXプロフィール（表示名・アイコンURL）を取得
- syndication API → XプロフィールHTML → Unavatar の順にフォールバックする
- data/artists.json の該当アカウントを更新する
"""

from __future__ import annotations

import asyncio
import datetime as dt
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

try:
    from fxtwitter import probe_profile
except ModuleNotFoundError:
    from scripts.fxtwitter import probe_profile

DATA_PATH = Path("data/artists.json")
PROFILE_BODY_LIMIT = 1024 * 1024
USER_AGENT = "Mozilla/5.0 (compatible; x-archives/1.0; +https://github.com/yamada1221/x-archives)"


class ProfileMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, str] = {}
        self.in_title = False
        self.title_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "meta":
            key = (attrs_dict.get("property") or attrs_dict.get("name") or "").lower()
            content = attrs_dict.get("content", "")
            if key and content:
                self.meta[key] = content
        elif tag.lower() == "title":
            self.in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)

    @property
    def title(self) -> str:
        return "".join(self.title_parts).strip()


def load_artists() -> dict:
    if DATA_PATH.exists():
        with open(DATA_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {"artists": []}


def save_artists(data: dict) -> None:
    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")  # same format as every other writer; avoids no-op commits


def find_artist(data: dict, artist_id: str, x_account: str) -> tuple[dict | None, str]:
    """Match the requested account as well as its ID; reject edited records."""
    artists = data.get("artists", [])
    normalized = x_account.strip().lstrip("@").lower()
    artist = next((a for a in artists if str(a.get("id", "")) == artist_id), None)
    if artist is not None:
        if str(artist.get("x_account", "")).strip().lstrip("@").lower() != normalized:
            return None, "account_changed"
        return artist, "id"

    artist = next(
        (
            a
            for a in artists
            if str(a.get("x_account", "")).strip().lstrip("@").lower() == normalized
        ),
        None,
    )
    return (artist, "x_account") if artist is not None else (None, "none")


def request(url: str, timeout: int = 15):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
            "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
        },
    )
    return urllib.request.urlopen(req, timeout=timeout)


def normalize_avatar(url: str) -> str:
    return url.replace("_normal.", "_400x400.").replace("_normal", "_400x400").replace("\\/", "/")


def clean_display_name(value: str, username: str) -> str:
    value = html.unescape(value).strip()
    localized_patterns = [
        rf"^Xユーザーの(?P<name>.+?)（@{re.escape(username)}）さん$",
        rf"^Xユーザーの(?P<name>.+?)\s*\(@{re.escape(username)}\)さん$",
    ]
    for pattern in localized_patterns:
        match = re.match(pattern, value, flags=re.I)
        if match:
            cleaned = match.group("name").strip()
            return cleaned or username
    for suffix in [f" (@{username}) / X", f" (@{username}) on X", f" (@{username}) / Twitter"]:
        if value.lower().endswith(suffix.lower()):
            value = value[: -len(suffix)].strip()
            break
    return value or username


def is_profile_avatar(url: str, verified_title: bool) -> bool:
    normalized = normalize_avatar(url)
    if "pbs.twimg.com/profile_images/" in normalized:
        return True
    if verified_title and "abs.twimg.com/sticky/default_profile_images/" in normalized:
        return True
    return False


def extract_profile_from_html(raw: bytes, username: str) -> dict | None:
    text = raw.decode("utf-8", errors="replace")
    decoded = html.unescape(text).replace("\\/", "/")
    parser = ProfileMetaParser()
    try:
        parser.feed(text)
    except Exception:
        pass
    name_candidates = [parser.meta.get("og:title", ""), parser.meta.get("twitter:title", ""), parser.title]
    image_candidates = [parser.meta.get("og:image", ""), parser.meta.get("twitter:image", "")]
    marker_patterns = [
        re.compile(r'"screen_name"\s*:\s*"' + re.escape(username) + r'"', re.I),
        re.compile(r'\\"screen_name\\"\s*:\s*\\"' + re.escape(username) + r'\\"', re.I),
    ]
    for source in (text, decoded):
        for marker_pattern in marker_patterns:
            match = marker_pattern.search(source)
            if not match:
                continue
            window = source[max(0, match.start() - 10000):min(len(source), match.end() + 10000)].replace("\\/", "/")
            name_match = re.search(r'"name"\s*:\s*"((?:\\.|[^"\\])*)"', window)
            if name_match:
                try:
                    name_candidates.append(json.loads('"' + name_match.group(1) + '"'))
                except Exception:
                    name_candidates.append(name_match.group(1))
            image_match = re.search(r'"profile_image_url_https"\s*:\s*"((?:\\.|[^"\\])*)"', window)
            if image_match:
                try:
                    image_candidates.append(json.loads('"' + image_match.group(1) + '"'))
                except Exception:
                    image_candidates.append(image_match.group(1))
            break
    if not any(image_candidates):
        image_match = re.search(r'https://pbs\.twimg\.com/profile_images/[^"\'<>\\ ]+', decoded)
        if image_match:
            image_candidates.append(image_match.group(0))
    verified_name = next((c for c in name_candidates if c and username.lower() in c.lower()), "")
    display_name = clean_display_name(verified_name, username) if verified_name else ""
    if not display_name:
        display_name = next((clean_display_name(c, username) for c in name_candidates if c), username)
    avatar_url = next((normalize_avatar(c) for c in image_candidates if c and is_profile_avatar(c, bool(verified_name))), "")
    if avatar_url:
        return {"display_name": display_name, "avatar_url": avatar_url, "source": "x_html"}
    return None


async def fetch_x_profile(username: str, user_id: str = "") -> dict | None:
    evidence = await asyncio.to_thread(probe_profile, username, user_id) if user_id else await asyncio.to_thread(probe_profile, username)
    if evidence["status"] == "active" and any(key in evidence for key in ("bio", "display_name", "avatar_url")):
        # Keep FxTwitter's verified numeric ID: without it a later deletion or
        # rename can never be told apart, and the account stays undecidable.
        return {key: evidence[key] for key in ("bio", "display_name", "avatar_url", "source", "user_id") if key in evidence}
    if user_id:
        return None  # Do not copy another account's profile from a reused handle.
    profile = await fetch_x_profile_syndication(username)
    if profile:
        return profile
    profile = await fetch_x_profile_html(username)
    if profile:
        return profile
    return await fetch_x_profile_unavatar(username)


async def fetch_x_profile_syndication(username: str) -> dict | None:
    url = "https://cdn.syndication.twimg.com/widgets/followbutton/info.json?" + urllib.parse.urlencode({"screen_names": username})
    try:
        with request(url, timeout=10) as response:
            raw = response.read()
        data = json.loads(raw)
        if isinstance(data, list) and data and isinstance(data[0], dict):
            user = data[0]
            # Never copy another account's name and icon onto this registration
            # (the monitor treats the same mismatch as "different account").
            if str(user.get("screen_name", "")).lower() != username.lower():
                print(f"[syndication] returned @{user.get('screen_name')!s} instead of @{username}; ignored", file=sys.stderr)
                return None
            return {
                "display_name": user.get("name", username),
                "avatar_url": normalize_avatar(user.get("profile_image_url_https", "")),
                "source": "syndication",
            }
    except Exception as exc:
        print(f"[syndication] error: {type(exc).__name__}: {exc}", file=sys.stderr)
    return None


async def fetch_x_profile_html(username: str) -> dict | None:
    url = f"https://x.com/{urllib.parse.quote(username, safe='')}"
    try:
        with request(url, timeout=15) as response:
            status = getattr(response, "status", 200)
            raw = response.read(PROFILE_BODY_LIMIT)
        print(f"[html] HTTP {status}; bytes={len(raw)}", file=sys.stderr)
        if status == 200:
            profile = extract_profile_from_html(raw, username)
            if profile:
                print(f"[html] extracted display_name={profile['display_name']!r}; avatar={'yes' if profile['avatar_url'] else 'no'}", file=sys.stderr)
                return profile
    except urllib.error.HTTPError as exc:
        print(f"[html] HTTPError {exc.code}", file=sys.stderr)
    except Exception as exc:
        print(f"[html] error: {type(exc).__name__}: {exc}", file=sys.stderr)
    return None


async def fetch_x_profile_unavatar(username: str) -> dict | None:
    """Resolve an X avatar through Unavatar without accepting its generic fallback image."""
    encoded_username = urllib.parse.quote(username, safe="")
    url = f"https://unavatar.io/x/{encoded_username}?fallback=false"
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "image/*,*/*;q=0.8",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as response:
            status = getattr(response, "status", 200)
            content_type = (response.headers.get("Content-Type") or "").lower()
            if status == 200 and content_type.startswith("image/"):
                print(f"[unavatar] resolved avatar for @{username}; content-type={content_type}", file=sys.stderr)
                return {"display_name": None, "avatar_url": url, "source": "unavatar"}
            print(f"[unavatar] unexpected response: HTTP {status}; content-type={content_type}", file=sys.stderr)
    except urllib.error.HTTPError as exc:
        print(f"[unavatar] HTTPError {exc.code}", file=sys.stderr)
    except Exception as exc:
        print(f"[unavatar] error: {type(exc).__name__}: {exc}", file=sys.stderr)
    return None


def update_artist_from_profile(artist: dict, profile: dict | None) -> bool:
    """Apply only fetched fields; partial/failed responses must not erase data."""
    display_name = profile.get("display_name") if profile else None
    avatar_url = profile.get("avatar_url") if profile else None
    bio = profile.get("bio") if profile else None
    if not display_name and not avatar_url and not isinstance(bio, str):
        artist["fetch_status"] = "error"
        return False

    if display_name:
        artist["name"] = display_name
    if avatar_url:
        artist["avatar_url"] = avatar_url
    if isinstance(bio, str):
        artist["x_bio"] = bio
        artist["x_bio_fetched_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        artist["x_bio_source"] = profile.get("source", "unknown")
    user_id = profile.get("user_id")
    if not artist.get("x_user_id") and isinstance(user_id, str) and user_id.isascii() and user_id.isdigit():
        # Only fill a missing ID. A stored ID is never replaced from a handle.
        artist["x_user_id"] = user_id
    artist["profile_fetched_at"] = dt.date.today().isoformat()
    artist["fetch_status"] = "done"
    artist["profile_source"] = profile.get("source", "unknown")
    return True


def main() -> None:
    artist_id = os.environ.get("ARTIST_ID", "").strip()
    x_account = os.environ.get("X_ACCOUNT", "").strip().lstrip("@")
    if not artist_id or not x_account:
        print("ERROR: ARTIST_ID and X_ACCOUNT are required", file=sys.stderr)
        sys.exit(1)
    data = load_artists()
    artist, matched_by = find_artist(data, artist_id, x_account)
    if artist is None:
        print(f"Skipping stale profile request for {artist_id} / @{x_account}: {matched_by}")
        return
    if matched_by == "x_account":
        print(f"Artist id {artist_id} was stale; matched @{x_account} by x_account", file=sys.stderr)
    print(f"Fetching profile for @{x_account} (id={artist['id']})")
    profile = asyncio.run(fetch_x_profile(x_account, artist["x_user_id"]) if artist.get("x_user_id") else fetch_x_profile(x_account))
    if update_artist_from_profile(artist, profile):
        print(f"Updated: {artist.get('name', x_account)} / {artist.get('avatar_url', '')} ({artist['profile_source']})")
    else:
        print("Could not fetch profile, keeping existing data", file=sys.stderr)
    save_artists(data)
    print("artists.json saved.")


if __name__ == "__main__":
    main()
