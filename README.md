# GetSuno — download liked songs as WAV

Bulk-download **liked** tracks from [Suno](https://suno.com/) as `.wav` files using your logged-in session.

**Requirements**

- Python 3.10+
- A Suno account with songs you have **liked** (heart) on [your library](https://suno.com/me?tab=liked)
- **Suno Pro** (or another plan that includes WAV download) — WAV is not available on the free tier

## Quick start

```powershell
cd c:\Repos\_AI\GetSuno
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
python get_suno.py --login
python get_suno.py
```

1. `--login` opens Chromium. Sign in, wait until you see your library, then **press Enter in the terminal** (not in the browser).
2. The next run downloads all liked songs to `./liked_wavs/`.

If `--login` never finishes, use manual token paste instead:

```powershell
python get_suno.py --paste-token
```

In DevTools (F12) → Network → filter `feed` → click POST `feed/v3` → copy the JWT after `Bearer ` in **Authorization**.

Downloads run **newest first** (by creation date). Already-downloaded files are skipped, so you can stop when you reach older tracks you already have.

The first run saves your liked-song list to `liked_library_cache.json` (~5 min for large libraries). Later runs load that file instantly. Use `--rescan` when you have new likes on Suno.

```powershell
python get_suno.py              # use cache, download WAVs
python get_suno.py --rescan       # refresh list from Suno, then download
python get_suno.py --scan-only    # only refresh the saved index
```

## Options

| Flag | Description |
|------|-------------|
| `--login` | Save session token via browser |
| `-o path` | Output directory (default `./liked_wavs`) |
| `-t TOKEN` | Bearer token instead of saved session |
| `--dry-run` | List liked songs without downloading |

Token from DevTools: Network → any `studio-api.prod.suno.com` request → `Authorization: Bearer ey...`

```powershell
$env:SUNO_TOKEN = "ey..."
python get_suno.py
```

## Notes

- Uses Suno’s **unofficial** studio API (same as the website). Endpoints can change.
- WAV flow: request conversion → poll for `wav_file_url` → register download with billing → fetch from CDN. Direct CDN URLs without that flow return **403**.
- Rate limits apply; the script waits between songs.
- This project is not affiliated with Suno, Inc.
