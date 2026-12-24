# X Tools

A local web control panel for `delete_twitter_posts.py` and `delete_twitter_dms.py`.
Runs entirely on your machine at http://127.0.0.1:8765 — nothing is sent
anywhere except the X/Twitter API calls the scripts already make.

## Run it

**Windows:** double-click `run.bat`. It installs Flask (if missing) and opens
the app in your browser.

**Any OS:**
```
pip install -r requirements.txt
python app.py
```

## First time setup

1. Open the app. In the **Cookies** card, paste your `auth_token` and `ct0`
   values (from x.com → DevTools → Application → Cookies) and click **Save**.
2. Click **Install dependencies** if the status badge shows the automation
   libraries (`twifork`, `curl_cffi`) aren't installed yet.
3. Always run **Dry run** first on a tool before running it for real —
   it previews what would be deleted without touching anything.
4. **Delete for real** requires an extra confirmation, since both actions
   are irreversible.

## Notes

- Replies are kept unless you tick **also delete replies**.
- Finding every post on a big account is slow: X limits how often you can
  search, so a scan of thousands of posts can take a couple of hours. Set a
  **limit** to stop scanning as soon as that many are found.
- Progress is tracked in `progress.json` (posts) and `dm_progress.json`
  (DMs) so a stopped or rate-limited run can just be re-run — it picks up
  where it left off. Use **Reset progress** if you want a tool to
  re-scan from scratch (safe: already-deleted items just won't be found
  again).
- `cookies.json` holds your session cookies — treat it like a password.
  Don't share this folder or commit it anywhere public.
