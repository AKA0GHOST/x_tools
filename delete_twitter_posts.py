#!/usr/bin/env python3
"""
delete_twitter_posts.py

Deletes every original post and repost (retweet) on an X (Twitter)
account except the pinned one. Replies are left untouched unless you pass
--include-replies.

Uses the `twifork` library (a maintained fork of `twikit` that still
imports as `twikit`), authenticating with your existing browser session
cookies (auth_token + ct0) instead of an API key, so no developer
account is needed.

------------------------------------------------------------------------
SETUP
------------------------------------------------------------------------
1. Install the dependency (the [impersonate] extra pulls in curl_cffi,
   which is needed so X's Cloudflare protection doesn't 403 the client --
   without it some endpoints return a Cloudflare "Attention Required"
   block page instead of real data):
       pip install "twifork[impersonate]"

2. Get your session cookies from a browser where you're logged into x.com:
       - Open x.com, make sure you're logged in as @samloveswydad
       - Open DevTools (F12) -> Application/Storage tab -> Cookies -> https://x.com
       - Copy the values of the "auth_token" and "ct0" cookies

3. Create a file called cookies.json next to this script:
       {
         "auth_token": "PASTE_AUTH_TOKEN_HERE",
         "ct0": "PASTE_CT0_HERE"
       }

   Keep this file private -- it's equivalent to your login session.

------------------------------------------------------------------------
USAGE
------------------------------------------------------------------------
    # 1. ALWAYS preview first -- lists what would be deleted, deletes nothing:
    python delete_twitter_posts.py --dry-run

    # 2. Then run for real:
    python delete_twitter_posts.py

    # Useful flags:
    #   --cookies cookies.json     path to your cookies file (default: cookies.json)
    #   --state-file progress.json where progress is tracked so you can safely
    #                              stop (Ctrl+C) and resume later (default: progress.json)
    #   --delay-min 3 --delay-max 7   seconds to randomly wait between deletions
    #                                  (keep this well above 0 to avoid tripping
    #                                  X's automation/rate-limit detection)
    #   --include-replies          also delete your replies (kept by default)
    #   --limit 20                 only process the first N posts (good for testing)

The script fetches your own "Tweets" timeline, then searches for older
posts (original posts and reposts -- replies only with --include-replies), skips your currently pinned post,
and deletes/unretweets everything else. It keeps a local progress file
so if it's interrupted
(Ctrl+C, rate limit, network issue) you can just re-run it and it will
pick up where it left off instead of re-processing posts it already
handled.
"""

import argparse
import re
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
    print("Missing dependency. Install it with:\n    pip install twikit")
    sys.exit(1)


def patch_curl_json_bug(client) -> None:
    """Work around a real bug in the currently-published twifork/twikit
    package (PyPI 2.3.5): when TLS impersonation (curl_cffi) is active,
    its internal Client._send() only forwards 'headers', 'params', 'data'
    and 'cookies' to the underlying request -- it silently drops 'json'.
    Every GraphQL mutation (DeleteTweet, DeleteRetweet, etc.) sends its
    payload via json=..., so those requests go out with an EMPTY body,
    which is why X's server replies "variable tweet_id must be defined".
    GET-only calls (fetching your profile/timeline) are unaffected, which
    is why login and browsing worked fine while deleting didn't.

    This monkeypatches just the request-forwarding to also include
    'json' (and 'timeout'), matching the fix already on twifork's GitHub
    main branch but not yet published to PyPI. Safe no-op if a future
    version of the library already fixes this itself.
    """
    if not hasattr(client, "_send") or not hasattr(client, "_curl_session"):
        return  # different library version/shape -- don't touch it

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


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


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


def rate_limit_wait(e) -> int:
    """Seconds until X lifts the rate limit (15 min if it doesn't say)."""
    reset = (getattr(e, "headers", None) or {}).get("x-rate-limit-reset")
    try:
        return max(60, int(reset) - int(time.time()) + 5)
    except (ValueError, TypeError):
        return 15 * 60


async def fetch_page(fetch):
    """Call fetch(), waiting out rate limits and retrying other errors twice."""
    failures = 0
    while True:
        try:
            return await fetch()
        except TooManyRequests as e:
            wait_s = rate_limit_wait(e)
            log(f"  Rate limited while scanning. Waiting {wait_s // 60} min, then continuing...")
            await asyncio.sleep(wait_s)
        except Exception as e:
            failures += 1
            if failures == 3:
                raise
            log(f"  Page failed ({type(e).__name__}: {e}), retrying...")
            await asyncio.sleep(10)


def id_at(timestamp: float) -> int:
    """The lowest tweet id X could have handed out at this unix time."""
    return (int(timestamp * 1000) - 1288834974657) << 22


MONTH = (30 * 24 * 60 * 60 * 1000) << 22  # 30 days, measured in tweet ids


async def collect_tweets(client: Client, me, keep, limit=None) -> dict:
    """Return {tweet_id: tweet_obj} for every tweet of this account that keep() accepts,
    stopping early once there are `limit` of them.

    X's profile timeline stops long before the end on big accounts, so older
    posts are then found through search, paging backwards by tweet id."""
    found = {}

    def enough():
        return limit and len(found) >= limit

    async def scan(label, fetch):
        """Page through one listing; return the oldest id seen, or None if empty."""
        oldest = None
        page = 0
        try:
            result = await fetch_page(fetch)
            while result:
                page += 1
                for t in result:
                    oldest = min(oldest or int(t.id), int(t.id))
                    # Never let a listing widen what gets deleted: own tweets only.
                    if t.user and t.user.id == me.id and keep(t):
                        found[t.id] = t
                log(f"  {label}: page {page}, {len(result)} posts "
                    f"({len(found)} to delete so far)")
                if enough():
                    break
                await asyncio.sleep(1)
                result = await fetch_page(result.next)
        except Exception as e:
            log(f"  WARNING: {label} scan stopped early ({type(e).__name__}: {e}). "
                "Some posts may be missing -- re-run later to pick them up.")
            return 0  # older than any tweet, so the caller stops
        return oldest

    log("Fetching 'Tweets' timeline...")
    await scan("Tweets", lambda: client.get_user_tweets(me.id, "Tweets", count=40))

    joined = id_at(me.created_at_datetime.timestamp())
    # No "-filter:replies" here: with it, X's search leaves out many older posts.
    for label, query in (
        ("Repost search", f"from:{me.screen_name} filter:nativeretweets include:nativeretweets"),
        ("Search", f"from:{me.screen_name}"),
    ):
        max_id = id_at(time.time())
        while max_id > joined and not enough():
            q = f"{query} max_id:{max_id}"
            oldest = await scan(label, lambda: client.search_tweet(q, "Latest", count=20))
            if oldest is None:
                max_id -= MONTH  # an empty answer can just be a gap, so look further back
            elif oldest > max_id:
                break  # X ignored max_id; don't loop forever
            else:
                max_id = oldest - 1

    return found


async def delete_one(tweet, dry_run: bool) -> str:
    """Delete (or unretweet) a single tweet. Returns 'deleted', 'unretweeted',
    or raises on failure."""
    original = getattr(tweet, "retweeted_tweet", None)
    is_retweet = original is not None
    if dry_run:
        return "unretweeted (dry-run)" if is_retweet else "deleted (dry-run)"
    if is_retweet:
        # X wants the ORIGINAL tweet's id. Given the repost's own id (which is what
        # tweet.delete_retweet() sends) it answers OK but removes nothing.
        await original.delete_retweet()
        return "unretweeted"
    else:
        await tweet.delete()
        return "deleted"


async def main_async(args):
    cookies = load_cookies(args.cookies)
    done_ids = load_state(args.state_file)

    try:
        # 'impersonate' gives the HTTP client a real Chrome TLS fingerprint
        # (via curl_cffi) instead of the default httpx one, which X's
        # Cloudflare protection otherwise rejects with a 403 block page.
        client = Client("en-US", impersonate="chrome124")
    except (TypeError, ModuleNotFoundError, ImportError):
        # Fallback if this twikit/twifork version doesn't support
        # 'impersonate', or curl_cffi isn't actually installed.
        log("Warning: 'curl_cffi' isn't installed, so running WITHOUT TLS "
            "impersonation. If you hit a Cloudflare 403 below, stop and run:")
        log("    pip install curl_cffi")
        log("(then re-run this script -- 'pip install \"twifork[impersonate]\"' "
            "should also do this, but installing curl_cffi directly is the "
            "reliable fallback if that extra didn't take.)")
        client = Client("en-US")
    client.set_cookies(cookies)
    patch_curl_json_bug(client)

    log("Verifying session and fetching your profile...")
    me = await client.user()
    log(f"Logged in as @{me.screen_name} (user_id={me.id})")

    pinned_ids = set(getattr(me, "pinned_tweet_ids", None) or [])
    excluded_ids = parse_exclude(args.exclude)
    if pinned_ids:
        log(f"Pinned tweet id(s) that will be kept: {', '.join(pinned_ids)}")
    else:
        log("No pinned tweet detected -- everything will be deleted.")

    if excluded_ids:
        log(f"Excluding {len(excluded_ids)} post(s) you listed: {', '.join(sorted(excluded_ids))}")
    log("Replies WILL be deleted too." if args.include_replies else "Replies will be kept.")

    def should_delete(t) -> bool:
        if t.id in pinned_ids or t.id in excluded_ids:
            return False
        if t.in_reply_to and not args.include_replies:
            return False
        # Older versions recorded reposts as done without removing them, so retry those.
        return t.id not in done_ids or t.retweeted_tweet is not None

    to_process = list((await collect_tweets(client, me, should_delete, args.limit)).values())
    log(f"{len(to_process)} posts left to delete ({len(pinned_ids)} pinned kept, "
        f"{len(done_ids)} already processed in a prior run). Your profile shows "
        f"{me.statuses_count} posts, replies included.")

    if args.limit:
        to_process = to_process[: args.limit]
        log(f"--limit set: only processing {len(to_process)} posts this run.")

    if args.dry_run:
        log("DRY RUN -- nothing will actually be deleted.")

    deleted_count = 0
    failed_count = 0

    for i, tweet in enumerate(to_process, 1):
        preview = (getattr(tweet, "text", "") or "").replace("\n", " ")[:60]
        try:
            action = await delete_one(tweet, args.dry_run)
            log(f"[{i}/{len(to_process)}] {action}: {tweet.id}  \"{preview}\"")
            if not args.dry_run:
                done_ids.add(tweet.id)
                save_state(args.state_file, done_ids)
            deleted_count += 1

        except TooManyRequests as e:
            wait_s = rate_limit_wait(e)
            log(f"Rate limited. Waiting {wait_s // 60} min before continuing...")
            await asyncio.sleep(wait_s)
            # retry this same tweet once more
            try:
                action = await delete_one(tweet, args.dry_run)
                log(f"[{i}/{len(to_process)}] {action} (after backoff): {tweet.id}")
                if not args.dry_run:
                    done_ids.add(tweet.id)
                    save_state(args.state_file, done_ids)
                deleted_count += 1
            except Exception as e2:
                log(f"[{i}/{len(to_process)}] FAILED again after backoff, skipping: {tweet.id} ({e2})")
                failed_count += 1

        except Exception as e:  # e.g. a network drop: skip this one, keep the run alive
            log(f"[{i}/{len(to_process)}] FAILED: {tweet.id} ({type(e).__name__}: {e})")
            failed_count += 1

        except KeyboardInterrupt:
            log("Interrupted by user. Progress has been saved -- re-run the "
                "script to resume.")
            save_state(args.state_file, done_ids)
            return

        delay = random.uniform(args.delay_min, args.delay_max)
        await asyncio.sleep(delay)

    log(f"Done. Processed: {deleted_count}, failed: {failed_count}, "
        f"kept pinned: {len(pinned_ids)}.")
    if args.dry_run:
        log("This was a dry run -- re-run without --dry-run to actually delete.")


def parse_exclude(text) -> set:
    """Pull tweet ids from links like x.com/u/status/123 or bare ids."""
    ids = set()
    for tok in re.split(r"[\s,]+", text or ""):
        m = re.search(r"status(?:es)?/(\d+)", tok) or re.fullmatch(r"(\d+)", tok)
        if m:
            ids.add(m.group(1))
    return ids


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cookies", default="cookies.json", help="Path to cookies JSON file (default: cookies.json)")
    p.add_argument("--state-file", default="progress.json", help="Path to progress tracking file (default: progress.json)")
    p.add_argument("--dry-run", action="store_true", help="Preview what would be deleted without deleting anything")
    p.add_argument("--delay-min", type=float, default=3.0, help="Minimum seconds between deletions (default: 3)")
    p.add_argument("--delay-max", type=float, default=7.0, help="Maximum seconds between deletions (default: 7)")
    p.add_argument("--exclude", default="", help="Tweet links or ids to keep (comma/space/newline separated)")
    p.add_argument("--include-replies", action="store_true", help="Also delete your replies (kept by default)")
    p.add_argument("--limit", type=int, default=None, help="Only process the first N posts (for testing)")
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        log("Interrupted.")
