"""Self-check for tweet collection and cookie handling, no network needed: python test_collect.py"""
import asyncio
import re
from types import SimpleNamespace as NS

import httpx
from curl_cffi.requests.cookies import Cookies

import delete_twitter_dms
import delete_twitter_posts as m

ME = NS(id="1", screen_name="me")


def tweet(i, user="1", reply=None):
    return NS(id=str(i), user=NS(id=user), in_reply_to=reply)


class Page(list):
    def __init__(self, items, rest, client):
        super().__init__(items)
        self.rest, self.client = rest, client

    async def next(self):
        return self.client.page(self.rest)


class FakeX:
    """9000 posts; every listing is cut off (timeline 200, search 500)."""

    def __init__(self, broken_after=None):
        self.posts = [tweet(i) for i in range(10000, 1000, -1)]
        self.posts.insert(5000, tweet(500, user="2"))
        self.posts.insert(5000, tweet(501, reply="9"))
        self.posts.sort(key=lambda t: -int(t.id))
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
        top = re.search(r"max_id:(\d+)", q)
        top = int(top.group(1)) if top else 10**9
        return self.page([t for t in self.posts if int(t.id) <= top][:500])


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

found = asyncio.run(m.collect_all_tweets(FakeX(), ME))
assert len(found) == 9000, len(found)
assert "500" not in found and "501" not in found  # someone else's post, a reply
assert any("Rate limited" in x for x in lines)

lines.clear()
found = asyncio.run(m.collect_all_tweets(FakeX(broken_after=5), ME))
assert len(found) == 100, len(found)  # keeps what it had, and says it stopped
assert any("WARNING" in x for x in lines)
print("ok")
