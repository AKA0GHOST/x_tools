#!/usr/bin/env python3
"""
delete_twitter_dms.py

Deletes every direct message YOU SENT, across every DM conversation
(one-to-one and group) on your X (Twitter) account. Messages other
people sent to you are left untouched.

IMPORTANT -- what "delete" actually does on X: this only removes the
message from YOUR side of the conversation. The other participant(s)
still have their own copy and can still see it -- X does not support a
true "unsend" / delete-for-everyone. There is no way around this; it's
how X's DM deletion has always worked.

Uses the `twifork` library (a maintained fork of `twikit` that still
imports as `twikit`), authenticating with your existing browser session
cookies (auth_token + ct0) instead of an API key -- the same cookies.json
used by delete_twitter_posts.py works here too.

------------------------------------------------------------------------
SETUP
------------------------------------------------------------------------
1. Install dependencies (same as the posts-deleter script):
       pip install "twifork[impersonate]"
       pip install curl_cffi

2. Reuse the same cookies.json you already made for
   delete_twitter_posts.py (auth_token + ct0). If you don't have one:
       {
         "auth_token": "PASTE_AUTH_TOKEN_HERE",
         "ct0": "PASTE_CT0_HERE"
       }

------------------------------------------------------------------------
USAGE
------------------------------------------------------------------------
    # 1. ALWAYS preview first -- lists what would be deleted, deletes nothing:
    python delete_twitter_dms.py --dry-run

    # 2. Then run for real:
    python delete_twitter_dms.py

    # Useful flags:
    #   --cookies cookies.json       path to your cookies file (default: cookies.json)
    #   --state-file dm_progress.json  progress tracking file, so Ctrl+C / crashes
    #                                   are safe to resume (default: dm_progress.json)
    #   --delay-min 3 --delay-max 7    seconds to randomly wait between deletions
    #   --limit 20                     only process the first N messages (for testing)

The script walks your entire DM inbox (every one-to-one and group
conversation), pages through each conversation's full history, and
deletes every message where you were the sender. It keeps a local
progress file so if it's interrupted (Ctrl+C, rate limit, network
issue) you can just re-run it and it will pick up where it left off.
"""

import argparse
import asyncio
import json
import os
import random
import sys
import time
from datetime import datetime

# twikit only needs js2py for password login/captchas (we use cookies), and it crashes on Python 3.15.
sys.modules["js2py_"] = type(sys)("js2py_")

try:
    import httpx
    from twikit import Client
    from twikit.errors import TooManyRequests
except ImportError:
    print("Missing dependency. Install it with:\n    pip install twifork")
    sys.exit(1)


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def patch_curl_json_bug(client) -> None:
    """Work around a real bug in the currently-published twifork/twikit
    package (PyPI 2.3.5): when TLS impersonation (curl_cffi) is active,
    its internal Client._send() only forwards 'headers', 'params', 'data'
    and 'cookies' to the underlying request -- it silently drops 'json'.
    Every GraphQL mutation (including deleting a DM) sends its payload
    via json=..., so those requests go out with an EMPTY body. This
    monkeypatches the forwarding to also include 'json' (and 'timeout'),
    matching the fix already on twifork's GitHub main branch but not yet
    published to PyPI. Safe no-op if a future version already fixes this.
    """
    if not hasattr(client, "_send") or not hasattr(client, "_curl_session"):
        return

    async def _patched_send(self, method, url, **kwargs):
        if self._curl_session is None:
            return await self.http.request(method, url, **kwargs)
        # dict(self.http.cookies) raises httpx.CookieConflict once X has set
        # the same cookie name (e.g. auth_token) for more than one
        # domain/path -- which it does in practice. Walk the raw jar instead
        # and keep the last value per name, which sidesteps the ambiguity
        # httpx's own dict-conversion refuses to guess at.
        cookies = {}
        for c in self.http.cookies.jar:
            cookies[c.name] = c.value
        forwarded = {
            k: kwargs[k] for k in ("headers", "params", "data", "json", "timeout")
            if k in kwargs
        }
        r = await self._curl_session.request(
            method, url, cookies=cookies, **forwarded
        )
        # Same ambiguity here: r.cookies.items() raises when x.com and
        # twimg.com both set __cf_bm. Only x.com's cookies matter to us.
        for c in r.cookies.jar:
            if not c.domain.endswith("twimg.com"):
                self.http.cookies.set(c.name, c.value)
        resp_headers = {
            k: v for k, v in r.headers.items()
            if k.lower() not in ("content-encoding", "content-length")
        }
        return httpx.Response(
            status_code=r.status_code,
            headers=resp_headers,
            content=r.content,
            request=httpx.Request(method, url),
        )

    client._send = _patched_send.__get__(client, type(client))


def load_cookies(path: str) -> dict:
    if not os.path.exists(path):
        log(f"Cookie file '{path}' not found. See the SETUP instructions at the "
            f"top of this script.")
        sys.exit(1)
    with open(path, "r") as f:
        cookies = json.load(f)
    missing = [k for k in ("auth_token", "ct0") if k not in cookies or not cookies[k]]
    if missing:
        log(f"Cookie file is missing: {', '.join(missing)}")
        sys.exit(1)
    return cookies


def load_state(path: str) -> set:
    if os.path.exists(path):
        with open(path, "r") as f:
            try:
                return set(json.load(f))
            except json.JSONDecodeError:
                return set()
    return set()


def save_state(path: str, done_ids: set) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(sorted(done_ids), f)
    os.replace(tmp, path)


async def collect_own_messages(client: Client, my_id: str, limit: int | None) -> list:
    """Walk the entire DM inbox and return every Message the logged-in
    user sent, across every conversation (one-to-one and group)."""
    own_messages = []

    log("Fetching DM inbox (list of conversations)...")
    conversations = []
    result = await client.get_dm_inbox()
    page = 0
    while True:
        page += 1
        batch = list(result)
        if not batch:
            break
        conversations.extend(batch)
        log(f"  Inbox page {page}: {len(batch)} conversations "
            f"({len(conversations)} total so far)")
        try:
            result = await result.next()
        except Exception:
            break
        if not result:
            break

    log(f"Found {len(conversations)} conversation(s). Scanning each for "
        f"messages you sent...")

    for i, convo in enumerate(conversations, 1):
        label = convo.name if (convo.is_group and convo.name) else convo.id
        kind = "group" if convo.is_group else "1:1"
        count_before = len(own_messages)

        max_id = None
        while True:
            try:
                result = await convo.get_history(max_id)
            except Exception as e:
                log(f"  [{i}/{len(conversations)}] ({kind}) {label}: "
                    f"couldn't fetch history ({e}), skipping")
                break
            batch = list(result)
            if not batch:
                break
            for m in batch:
                if m.sender_id == my_id:
                    own_messages.append(m)
            max_id = batch[-1].id
            if limit and len(own_messages) >= limit:
                break

        found = len(own_messages) - count_before
        log(f"  [{i}/{len(conversations)}] ({kind}) {label}: "
            f"{found} message(s) you sent")

        if limit and len(own_messages) >= limit:
            log(f"--limit reached ({limit}), stopping inbox scan early.")
            break

    return own_messages


async def main_async(args):
    cookies = load_cookies(args.cookies)
    done_ids = load_state(args.state_file)

    try:
        client = Client("en-US", impersonate="chrome124")
    except (TypeError, ModuleNotFoundError, ImportError):
        log("Warning: 'curl_cffi' isn't installed, so running WITHOUT TLS "
            "impersonation. If you hit a Cloudflare 403 below, stop and run:")
        log("    pip install curl_cffi")
        client = Client("en-US")
    client.set_cookies(cookies)
    patch_curl_json_bug(client)

    log("Verifying session and fetching your profile...")
    me = await client.user()
    log(f"Logged in as @{me.screen_name} (user_id={me.id})")

    own_messages = await collect_own_messages(client, me.id, args.limit)
    log(f"Found {len(own_messages)} message(s) you sent, across all conversations.")

    to_process = [m for m in own_messages if m.id not in done_ids]
    log(f"{len(to_process)} left to delete "
        f"({len(done_ids)} already processed in a prior run).")

    if args.dry_run:
        log("DRY RUN -- nothing will actually be deleted.")

    deleted_count = 0
    failed_count = 0

    for i, message in enumerate(to_process, 1):
        preview = (message.text or "[media/no text]").replace("\n", " ")[:60]
        try:
            if not args.dry_run:
                await message.delete()
                done_ids.add(message.id)
                save_state(args.state_file, done_ids)
            log(f"[{i}/{len(to_process)}] "
                f"{'deleted (dry-run)' if args.dry_run else 'deleted'}: "
                f"{message.id}  \"{preview}\"")
            deleted_count += 1

        except TooManyRequests as e:
            wait_s = 15 * 60
            reset = getattr(e, "headers", {}).get("x-rate-limit-reset") if hasattr(e, "headers") else None
            if reset:
                try:
                    wait_s = max(60, int(reset) - int(time.time()) + 5)
                except (ValueError, TypeError):
                    pass
            log(f"Rate limited. Waiting {wait_s // 60} min before continuing...")
            await asyncio.sleep(wait_s)
            try:
                if not args.dry_run:
                    await message.delete()
                    done_ids.add(message.id)
                    save_state(args.state_file, done_ids)
                log(f"[{i}/{len(to_process)}] deleted (after backoff): {message.id}")
                deleted_count += 1
            except Exception as e2:
                log(f"[{i}/{len(to_process)}] FAILED again after backoff, skipping: "
                    f"{message.id} ({e2})")
                failed_count += 1

        except Exception as e:  # e.g. a network drop: skip this one, keep the run alive
            log(f"[{i}/{len(to_process)}] FAILED: {message.id} ({type(e).__name__}: {e})")
            failed_count += 1

        except KeyboardInterrupt:
            log("Interrupted by user. Progress has been saved -- re-run the "
                "script to resume.")
            save_state(args.state_file, done_ids)
            return

        delay = random.uniform(args.delay_min, args.delay_max)
        await asyncio.sleep(delay)

    log(f"Done. Processed: {deleted_count}, failed: {failed_count}.")
    if args.dry_run:
        log("This was a dry run -- re-run without --dry-run to actually delete.")


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cookies", default="cookies.json", help="Path to cookies JSON file (default: cookies.json)")
    p.add_argument("--state-file", default="dm_progress.json", help="Path to progress tracking file (default: dm_progress.json)")
    p.add_argument("--dry-run", action="store_true", help="Preview what would be deleted without deleting anything")
    p.add_argument("--delay-min", type=float, default=3.0, help="Minimum seconds between deletions (default: 3)")
    p.add_argument("--delay-max", type=float, default=7.0, help="Maximum seconds between deletions (default: 7)")
    p.add_argument("--limit", type=int, default=None, help="Only process the first N messages (for testing)")
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        log("Interrupted.")
