"""Self-check for tweet collection and cookie handling, no network needed: python test_collect.py"""
import asyncio
import re
import time
from datetime import datetime
from types import SimpleNamespace as NS

import httpx
from curl_cffi.requests.cookies import Cookies

import delete_twitter_dms
import delete_twitter_posts as m

NOW = m.id_at(time.time())
DAY = m.MONTH // 30
ME = NS(id="1", screen_name="me", statuses_count=0, pinned_tweet_ids=["PIN"],
        created_at_datetime=datetime.fromtimestamp(time.time() - 400 * 86400))


def tweet(i, user="1", reply=None, original=None):
    return NS(id=str(i), user=NS(id=user), in_reply_to=reply, retweeted_tweet=original, text="")


class Page(list):
    def __init__(self, items, rest, client):
        super().__init__(items)
        self.rest, self.client = rest, client

    async def next(self):
        return self.client.page(self.rest)


class FakeX:
    """3000 posts + 3000 replies over a year, with a 100-day silence in the middle.
    Every listing is cut off (timeline 200, search 500)."""

    def __init__(self, broken_after=None):
        self.posts = []
        for n in range(3000):
            day = n / 3000 * 260
            i = NOW - int((day + (100 if day > 130 else 0) + 1) * DAY)
            self.posts += [tweet(i), tweet(i - 1, reply="9")]
        self.posts.insert(4000, tweet(int(self.posts[4000].id) + 1, user="2"))
        self.calls, self.broken_after = 0, broken_after

    def page(self, items):
        self.calls += 1
        if self.broken_after and self.calls > self.broken_after:
            raise RuntimeError("boom")
        if self.calls % 50 == 0:
            raise m.TooManyRequests("slow down")
        return Page(items[:20], items[20:], self)

    async def get_user_tweets(self, *a, **k):
        return self.page(self.posts[:200])

    async def search_tweet(self, q, *a, **k):
        top = int(re.search(r"max_id:(\d+)", q).group(1))
        hits = [t for t in self.posts if int(t.id) <= top and "nativeretweets" not in q]
        if hits and top - int(hits[0].id) > m.MONTH:
            hits = []  # X's search can come back empty although older posts exist
        return self.page(hits[:500])


async def no_sleep(_):
    pass


# X answers with the same cookie name for two domains; that must not raise.
reply_cookies = Cookies()
reply_cookies.set("__cf_bm", "good", domain=".x.com")
reply_cookies.set("__cf_bm", "wrong", domain="abs.twimg.com")


async def fake_request(*a, **k):
    return NS(cookies=reply_cookies, headers={}, status_code=200, content=b"{}")


for script in (m, delete_twitter_dms):
    client = NS(_send=None, _curl_session=NS(request=fake_request),
                http=NS(cookies=httpx.Cookies()))
    script.patch_curl_json_bug(client)
    assert asyncio.run(client._send("POST", "https://x.com/")).status_code == 200
    assert client.http.cookies["__cf_bm"] == "good"

# Unreposting must target the original tweet, not the repost.
calls = []


def deletable(i, original=None):
    async def delete():
        calls.append(("delete", i))

    async def delete_retweet():
        calls.append(("unretweet", i))

    return NS(id=i, retweeted_tweet=original, delete=delete, delete_retweet=delete_retweet)


asyncio.run(m.delete_one(deletable("7", deletable("3")), dry_run=False))
asyncio.run(m.delete_one(deletable("8"), dry_run=False))
asyncio.run(m.delete_one(deletable("9", deletable("4")), dry_run=True))
assert calls == [("unretweet", "3"), ("delete", "8")], calls

lines = []
m.log = lines.append
m.asyncio = NS(sleep=no_sleep)

posts_only = lambda t: not t.in_reply_to
found = asyncio.run(m.collect_tweets(FakeX(), ME, posts_only))
assert len(found) == 3000, len(found)  # no replies, nobody else's post
assert any("Rate limited" in x for x in lines)

found = asyncio.run(m.collect_tweets(FakeX(), ME, lambda t: True))
assert len(found) == 6000, len(found)
assert all(t.user.id == "1" for t in found.values())

x = FakeX()
assert len(asyncio.run(m.collect_tweets(x, ME, posts_only, limit=5))) >= 5
assert x.calls == 1  # a small limit must not trigger a full scan

lines.clear()
found = asyncio.run(m.collect_tweets(FakeX(broken_after=5), ME, posts_only))
assert len(found) == 50, len(found)  # keeps what it had, and says it stopped
assert any("WARNING" in x for x in lines)

# What main_async hands over for deletion, with and without --include-replies.
listing = [tweet("PIN"), tweet("11"), tweet("12", reply="9"), tweet("13"), tweet("14"),
           tweet("15", original=tweet("3")), tweet("16", reply="9")]


async def fake_collect(client, me, keep, limit):
    return {t.id: t for t in listing if keep(t)}


async def fake_user():
    return ME


async def fake_delete(t, dry_run):
    picked.append(t.id)
    return "deleted"


m.collect_tweets, m.delete_one = fake_collect, fake_delete
m.Client = lambda *a, **k: NS(set_cookies=lambda c: None, user=fake_user)
m.load_cookies = lambda p: {}
m.load_state = lambda p: {"14", "15"}  # 14 really gone; 15 is a repost that never was
for flag, want in ((False, ["11", "15"]), (True, ["11", "12", "15"])):
    picked = []
    asyncio.run(m.main_async(NS(cookies="", state_file="", exclude="13 https://x.com/me/status/16",
                                include_replies=flag, limit=None, dry_run=True, delay_min=0, delay_max=0)))
    assert picked == want, picked
print("ok")
