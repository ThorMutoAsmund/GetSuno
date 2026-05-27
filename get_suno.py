#!/usr/bin/env python3
"""
Download liked Suno songs as WAV files.

Uses Suno's studio API (same as the web app). WAV export requires a Pro plan.
Authentication: --login (browser) or --token / SUNO_TOKEN env var.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests
from tqdm import tqdm

API_BASE = "https://studio-api.prod.suno.com"
CDN_BASE = "https://cdn1.suno.ai"
FEED_URL = f"{API_BASE}/api/feed/v3"

PAGE_SIZE = 20
MAX_RETRIES = 6
MAX_BACKOFF = 120
WAV_POLL_RETRIES = 14
WAV_POLL_WAIT = (4.0, 7.0)
DELAY_BETWEEN_SONGS = 6.0

SESSION_DIR = Path(__file__).resolve().parent / "suno_session"
TOKEN_FILE = Path(__file__).resolve().parent / ".suno_token.json"
LIBRARY_CACHE = Path(__file__).resolve().parent / "liked_library_cache.json"

_api = requests.Session()
_cdn = requests.Session()


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[\\/*?:"<>|]', "", name or "")
    name = name.strip().strip(".")
    return name[:100] if name else "untitled"


def backoff_wait(attempt: int, label: str = "") -> None:
    wait = min(2**attempt, MAX_BACKOFF)
    print(f"\n  Waiting {wait}s ({label}, attempt {attempt + 1}/{MAX_RETRIES})...")
    time.sleep(wait)


def save_token_data(data: dict) -> None:
    TOKEN_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def load_token_data() -> dict | None:
    if not TOKEN_FILE.exists():
        return None
    try:
        return json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def headers_from_token(token: str, extra: dict | None = None) -> dict:
    h = _base_browser_headers()
    h["Authorization"] = f"Bearer {token.removeprefix('Bearer ').strip()}"
    if extra:
        h.update(extra)
    return h


def headers_from_saved(saved: dict) -> dict:
    auth = saved.get("authorization") or saved.get("Authorization")
    if auth and not auth.lower().startswith("bearer "):
        auth = f"Bearer {auth}"
    token = saved.get("token") or saved.get("access_token")
    if not auth and token:
        auth = f"Bearer {token}"
    if not auth:
        if saved.get("cookie"):
            h = _base_browser_headers()
            h["Cookie"] = saved["cookie"]
            return h
        raise ValueError("No authorization in saved session")
    h = _base_browser_headers()
    h["Authorization"] = auth
    if saved.get("browser-token"):
        h["browser-token"] = saved["browser-token"]
    if saved.get("cookie"):
        h["Cookie"] = saved["cookie"]
    return h


def _base_browser_headers() -> dict:
    return {
        "Content-Type": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        ),
        "Referer": "https://suno.com/",
        "Origin": "https://suno.com",
    }


_device_id: str | None = None


def fresh_api_headers(base: dict) -> dict:
    global _device_id
    out = dict(base)
    try:
        inner = json.dumps({"timestamp": int(time.time() * 1000)})
        out["browser-token"] = json.dumps(
            {"token": base64.standard_b64encode(inner.encode()).decode()}
        )
    except Exception:
        pass
    if _device_id is None:
        _device_id = str(uuid.uuid4())
    out["device-id"] = _device_id
    return out


def api_post(url: str, hdrs: dict, payload: dict) -> dict | None:
    for attempt in range(MAX_RETRIES):
        try:
            r = _api.post(url, headers=hdrs, json=payload, timeout=60)
            if r.status_code in (401, 403):
                print(f"\nAuth error HTTP {r.status_code}. Re-run with --login.")
                return None
            if r.status_code == 429:
                retry_after = int(r.headers.get("Retry-After", 0))
                time.sleep(retry_after + 2 if retry_after else 0)
                if not retry_after:
                    backoff_wait(attempt, "rate limited")
                continue
            if r.status_code in (500, 502, 503, 504):
                backoff_wait(attempt, f"HTTP {r.status_code}")
                continue
            r.raise_for_status()
            return r.json()
        except requests.RequestException:
            backoff_wait(attempt, "request failed")
    return None


def fetch_all_clips(hdrs: dict, *, use_liked_filter: bool = False) -> list[dict]:
    clips: list[dict] = []
    cursor = None

    while True:
        filters: dict = {
            "disliked": "False",
            "trashed": "False",
            "stem": {"presence": "False"},
            "fromStudioProject": {"presence": "False"},
        }
        if use_liked_filter:
            filters["liked"] = {"presence": "True"}

        payload = {"cursor": cursor, "limit": PAGE_SIZE, "filters": filters}
        data = api_post(FEED_URL, hdrs, payload)
        if data is None:
            break

        batch = data.get("clips") or []
        clips.extend(batch)
        print(f"  Loaded {len(clips)} songs...", end="\r")

        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
        if not cursor:
            break
        time.sleep(0.4)

    print()
    return clips


def filter_liked(clips: list[dict]) -> list[dict]:
    liked = [c for c in clips if c.get("is_liked") is True]
    if liked:
        return liked
    # reaction field sometimes used
    return [c for c in clips if str(c.get("reaction", "")).lower() in ("like", "liked")]


def sort_newest_first(clips: list[dict]) -> list[dict]:
    """Newest created_at first so you can stop when you hit older already-downloaded files."""
    return sorted(clips, key=lambda c: c.get("created_at") or "", reverse=True)


def save_library_cache(liked: list[dict]) -> None:
    payload = {
        "fetched_at": time.time(),
        "fetched_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "count": len(liked),
        "clips": liked,
    }
    LIBRARY_CACHE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_library_cache() -> tuple[list[dict], str] | None:
    """Return (liked clips newest-first, age label) or None if missing/invalid."""
    if not LIBRARY_CACHE.exists():
        return None
    try:
        data = json.loads(LIBRARY_CACHE.read_text(encoding="utf-8"))
        clips = data.get("clips")
        if not isinstance(clips, list):
            return None
        age = data.get("fetched_at_utc")
        if not age and data.get("fetched_at"):
            ts = float(data["fetched_at"])
            age = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return sort_newest_first(clips), age or "unknown time"
    except (json.JSONDecodeError, OSError, TypeError, ValueError):
        return None


def fetch_liked_library(hdrs: dict) -> list[dict]:
    print("Fetching your Suno library from the API...")
    liked = filter_liked(fetch_all_clips(hdrs, use_liked_filter=True))
    if not liked:
        print("Scanning full library for liked songs...")
        liked = filter_liked(fetch_all_clips(hdrs, use_liked_filter=False))
    return sort_newest_first(liked)


def _extract_wav_url(data: object) -> str | None:
    """Parse wav_file API JSON (wav_file_url, nested clip fields, etc.)."""
    if isinstance(data, str) and data.strip().startswith("http"):
        return data.strip()
    if not isinstance(data, dict):
        return None
    for key in (
        "wav_file_url",
        "url",
        "download_url",
        "file_url",
        "file",
        "wav_url",
    ):
        val = data.get(key)
        if isinstance(val, str) and val.strip().startswith("http"):
            return val.strip()
    for nest in ("clip", "data", "result", "song"):
        found = _extract_wav_url(data.get(nest))
        if found:
            return found
    return None


def billing_prepare_download(song_id: str, hdrs: dict) -> bool:
    """Register download with Suno billing so CDN URLs are allowed (avoids 403)."""
    try:
        r = _api.post(
            f"{API_BASE}/api/billing/clips/{song_id}/download/",
            headers=fresh_api_headers(hdrs),
            timeout=30,
        )
        if r.status_code == 429:
            time.sleep(20)
        return r.status_code in (200, 201, 202, 204, 409)
    except requests.RequestException:
        return False


def wav_convert(song_id: str, hdrs: dict) -> bool:
    try:
        r = _api.post(
            f"{API_BASE}/api/gen/{song_id}/convert_wav/",
            headers=fresh_api_headers(hdrs),
            timeout=30,
        )
        if r.status_code == 429:
            time.sleep(20)
            return False
        if r.status_code not in (200, 201, 202, 204):
            tqdm.write(f"    convert_wav HTTP {r.status_code} (WAV needs Pro on suno.com)")
            return False
        return True
    except requests.RequestException as e:
        tqdm.write(f"    convert_wav failed: {e}")
        return False


def wav_poll(song_id: str, hdrs: dict) -> tuple[str | None, bytes | None]:
    """Poll until wav_file returns a URL or audio bytes."""
    url = f"{API_BASE}/api/gen/{song_id}/wav_file/"
    lo, hi = WAV_POLL_WAIT
    for i in range(WAV_POLL_RETRIES):
        try:
            r = _api.get(url, headers=fresh_api_headers(hdrs), timeout=90)
            if r.status_code in (200, 202):
                ct = (r.headers.get("content-type") or "").lower()
                if "audio" in ct or "octet-stream" in ct:
                    return None, r.content
                if ct.startswith("application/json") or r.text[:1] in ("{", "["):
                    wav_url = _extract_wav_url(r.json())
                    if wav_url:
                        return wav_url, None
                elif len(r.content) > 10_000:
                    return None, r.content
                wait = lo + (hi - lo) * (i / max(WAV_POLL_RETRIES - 1, 1))
                time.sleep(wait)
                continue
            if r.status_code == 404:
                time.sleep(lo)
                continue
            tqdm.write(f"    wav_file HTTP {r.status_code}")
            return None, None
        except requests.RequestException:
            time.sleep(lo)
    return None, None


def _cdn_download_headers() -> dict:
    return {
        "accept": "*/*",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        ),
        "Referer": "https://suno.com/",
        "Origin": "https://suno.com",
    }


def download_url(url: str, dest: Path, song_id: str, hdrs: dict) -> bool:
    billing_prepare_download(song_id, hdrs)
    time.sleep(1.0)
    try:
        r = _cdn.get(url, headers=_cdn_download_headers(), stream=True, timeout=120)
        r.raise_for_status()
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".wav.tmp")
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 17):
                f.write(chunk)
        tmp.rename(dest)
        return True
    except requests.RequestException as e:
        tqdm.write(f"    Download failed: {e}")
        return False


def download_wav(song_id: str, title: str, hdrs: dict, out_dir: Path) -> bool:
    safe = sanitize_filename(title)
    dest = out_dir / f"{safe}__{song_id[:8]}.wav"
    if dest.exists() and dest.stat().st_size > 0:
        return True

    if not wav_convert(song_id, hdrs):
        return False

    time.sleep(2.0)
    wav_url, body = wav_poll(song_id, hdrs)
    if body and len(body) > 1000:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body)
        return True
    if wav_url:
        return download_url(wav_url, dest, song_id, hdrs)

    tqdm.write(
        f"    WAV not ready for {title[:40]} — conversion may still be processing or "
        "requires Pro. Try downloading this track once on suno.com, then re-run."
    )
    return False


def _header_get(headers: dict, name: str) -> str | None:
    lower = name.lower()
    for key, value in headers.items():
        if key.lower() == lower:
            return value
    return None


def _cookies_to_header(cookies: list[dict]) -> str:
    parts = []
    for c in cookies:
        domain = c.get("domain", "")
        if "suno.com" not in domain and "suno.ai" not in domain:
            continue
        parts.append(f"{c['name']}={c['value']}")
    return "; ".join(parts)


async def _clerk_jwt_from_page(page) -> str | None:
    """Read JWT via Suno's Clerk session (most reliable after login)."""
    return await page.evaluate(
        """async () => {
            const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
            for (let i = 0; i < 90; i++) {
                const clerk = window.Clerk;
                if (clerk?.loaded && clerk?.session) {
                    try {
                        const token = await clerk.session.getToken();
                        if (token) return token;
                    } catch (e) {}
                }
                await sleep(500);
            }
            return null;
        }"""
    )


async def _capture_from_network(context, captured: dict) -> None:
    def on_request(req):
        url = req.url
        if "studio-api" not in url and "suno.com/api" not in url:
            return
        h = req.headers
        auth = _header_get(h, "authorization")
        if auth and auth.lower().startswith("bearer "):
            captured["authorization"] = auth
        bt = _header_get(h, "browser-token")
        if bt:
            captured["browser-token"] = bt

    context.on("request", on_request)


async def _trigger_library_load(page) -> None:
    for url in (
        "https://suno.com/create",
        "https://suno.com/me",
        "https://suno.com/me?tab=liked",
    ):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=90_000)
            await page.wait_for_timeout(2_000)
            for _ in range(4):
                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                await page.wait_for_timeout(800)
        except Exception:
            continue


def paste_token_interactive() -> dict:
    print(
        "\nGet your token from Chrome/Edge on suno.com:\n"
        "  1. F12 → Network tab → reload the page\n"
        "  2. Filter: feed\n"
        "  3. Click the POST request to .../api/feed/v3\n"
        "  4. Request Headers → copy the value after 'Bearer ' in Authorization\n"
    )
    raw = input("Paste token here: ").strip()
    if not raw:
        print("No token entered.")
        sys.exit(1)
    token = raw.removeprefix("Bearer ").strip()
    data = {"authorization": f"Bearer {token}", "_saved_at": time.time()}
    save_token_data(data)
    print(f"Session saved to {TOKEN_FILE}")
    return data


async def login_and_save_token() -> dict:
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("Install dependencies: pip install -r requirements.txt && playwright install chromium")
        sys.exit(1)

    captured: dict = {}
    SESSION_DIR.mkdir(parents=True, exist_ok=True)

    print(
        "\n=== Suno login ===\n"
        "A browser window will open.\n"
        "  1. Log in to Suno if you are not already.\n"
        "  2. Wait until you see the Create page or your song library.\n"
        "  3. Return here and press Enter.\n"
    )

    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            user_data_dir=str(SESSION_DIR),
            headless=False,
            viewport={"width": 1280, "height": 860},
        )
        await _capture_from_network(context, captured)
        page = context.pages[0] if context.pages else await context.new_page()

        await page.goto("https://suno.com/create", wait_until="domcontentloaded", timeout=90_000)

        await asyncio.get_event_loop().run_in_executor(
            None, input, "\nPress Enter here when you are logged in and Suno has loaded... "
        )

        print("Capturing session...")
        await _trigger_library_load(page)

        jwt = await _clerk_jwt_from_page(page)
        if jwt:
            captured["authorization"] = f"Bearer {jwt}"

        if not captured.get("authorization"):
            cookies = await context.cookies()
            cookie_hdr = _cookies_to_header(cookies)
            if cookie_hdr:
                captured["cookie"] = cookie_hdr

        await context.close()

    if not captured.get("authorization") and not captured.get("cookie"):
        print(
            "\nCould not capture a session automatically.\n"
            "Try:  python get_suno.py --paste-token\n"
        )
        sys.exit(1)

    captured["_saved_at"] = time.time()
    save_token_data(captured)
    print(f"\nSession saved to {TOKEN_FILE}")
    print("You can now run:  python get_suno.py")
    return captured


def resolve_headers(args: argparse.Namespace) -> dict:
    if args.token:
        return headers_from_token(args.token.strip().removeprefix("Bearer ").strip())

    env = os.environ.get("SUNO_TOKEN", "").strip()
    if env:
        return headers_from_token(env.removeprefix("Bearer ").strip())

    saved = load_token_data()
    if saved:
        return headers_from_saved(saved)

    print("No token found. Run: python get_suno.py --login")
    sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download your liked Suno songs as WAV files."
    )
    parser.add_argument(
        "-o", "--output",
        default="./liked_wavs",
        help="Output folder (default: ./liked_wavs)",
    )
    parser.add_argument("-t", "--token", help="Bearer token from browser DevTools")
    parser.add_argument(
        "--login",
        action="store_true",
        help="Open browser to log in and save session",
    )
    parser.add_argument(
        "--paste-token",
        action="store_true",
        help="Paste Bearer token from browser DevTools (no browser automation)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List liked songs only, do not download",
    )
    parser.add_argument(
        "--rescan",
        action="store_true",
        help="Re-fetch the full library from Suno (ignore saved index)",
    )
    parser.add_argument(
        "--scan-only",
        action="store_true",
        help="Only refresh the saved library index, do not download",
    )
    args = parser.parse_args()

    if args.paste_token:
        paste_token_interactive()
        return

    if args.login:
        asyncio.run(login_and_save_token())
        if len(sys.argv) == 2:
            return

    hdrs = resolve_headers(args)
    out_dir = Path(args.output).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    liked: list[dict] | None = None
    if not args.rescan:
        cached = load_library_cache()
        if cached:
            liked, age = cached
            print(
                f"Using saved library index: {len(liked)} liked song(s) "
                f"(from {age})."
            )
            print(f"  Cache file: {LIBRARY_CACHE}")
            print("  Use --rescan to fetch a fresh list from Suno.")

    if liked is None:
        liked = fetch_liked_library(hdrs)
        save_library_cache(liked)
        print(f"Saved library index ({len(liked)} songs) to {LIBRARY_CACHE}")

    print(f"Ready: {len(liked)} liked song(s), newest first.")
    if not liked:
        print("Nothing to download. Like songs on suno.com/me?tab=liked and try again.")
        return

    if args.dry_run or args.scan_only:
        for c in liked:
            t = c.get("title") or c.get("display_name") or c.get("id")
            when = (c.get("created_at") or "")[:10]
            print(f"  - {when}  {t} ({c.get('id', '')[:8]}...)")
        if args.scan_only:
            print("\nIndex updated. Run without --scan-only to download WAVs.")
        return

    ok = fail = skip = 0
    for clip in tqdm(liked, desc="WAV downloads", unit="song"):
        sid = clip.get("id")
        title = clip.get("title") or clip.get("display_name") or sid
        dest = out_dir / f"{sanitize_filename(title)}__{sid[:8]}.wav"
        if dest.exists() and dest.stat().st_size > 0:
            skip += 1
            continue
        if download_wav(sid, title, hdrs, out_dir):
            ok += 1
        else:
            fail += 1
        time.sleep(DELAY_BETWEEN_SONGS)

    print(f"\nDone. Downloaded: {ok}, skipped (existing): {skip}, failed: {fail}")
    print(f"Files: {out_dir}")


if __name__ == "__main__":
    main()
