"""Instagram with just a user name or link: the followers, the number of posts and the latest posts of any Business or Creator account, through
Meta's official Business Discovery. Nobody signs in: the question is asked as RAPTOR'S own Instagram account, so the server needs
  META_PUBLIC_IG_ID      the id of Raptor's own Instagram professional account
  META_PUBLIC_IG_TOKEN   a long-lasting access token for it (instagram_basic, instagram_manage_insights, pages_read_engagement)
Until both are set the form says it is not switched on. Messages, comments and replies need the account's owner: meta.py (sign in).

Personal and private accounts cannot be read this way (Meta's rule). Never run against the real Meta yet."""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

from .meta import graph
from .registry import ConnectResult, Connector, ConnectorError, Field, Signal, register

_NAME = re.compile(r"^[a-z0-9_](?:[a-z0-9._]{0,28}[a-z0-9_])?$")
_NOT_ACCOUNTS = {"p", "reel", "reels", "stories", "explore", "tv", "accounts", "direct"}
FIELDS = ("username,name,followers_count,follows_count,media_count,"
          "media.limit(10){id,caption,like_count,comments_count,timestamp,permalink,media_type}")


class OurSide(ConnectorError):
    """Raptor's own sign-in, Meta's limit or the network: nothing the customer can repair, so it never marks their connection as broken."""


def username_of(text: str) -> str:
    """'@name', 'name' or any link to the account -> name."""
    text = (text or "").strip()
    if re.match(r"^(https?://)?(www\.|m\.)?instagram\.com/", text, re.I):
        parts = [p for p in urlparse(text if "://" in text else "https://" + text).path.split("/") if p]
        text = parts[0] if parts else ""
        if text.lower() in _NOT_ACCOUNTS:
            raise ConnectorError("That link opens a post. Paste the link of the account itself, or its @name.")
    name = text.lstrip("@").lower()
    if not _NAME.match(name) or ".." in name:
        raise ConnectorError("Type the Instagram name, for example @yourcompany, or paste the link of the account.")
    return name


def look_up(name: str) -> dict:
    try:
        out = graph("GET", os.environ["META_PUBLIC_IG_ID"], os.environ["META_PUBLIC_IG_TOKEN"], {"fields": "business_discovery.username(%s){%s}" % (name, FIELDS)})
    except ConnectorError as err:
        # Whatever is wrong with OUR sign-in reads like the customer's own ("sign in again"): say what they can do instead.
        if re.search(r"expired|sign in|permission|limit was reached|could not reach", str(err), re.I):
            raise OurSide("Instagram lookups are not working on Raptor's side right now. Try again later.")
        raise ConnectorError("Instagram did not show @%s. Check the name. It must be a Business or Creator account: personal accounts cannot be read." % name)
    found = out.get("business_discovery") if isinstance(out, dict) else None
    if not found:
        raise ConnectorError("Instagram did not show @%s. Check the name. It must be a Business or Creator account: personal accounts cannot be read." % name)
    return found


class InstagramPublic(Connector):
    provider = "instagram_public"
    channel = "instagram"
    title = "Instagram (public numbers)"
    description = "Followers, posts, likes and comment counts of your account. Only its name is needed, nobody signs in."
    category = "channel"
    server_env = ("META_PUBLIC_IG_ID", "META_PUBLIC_IG_TOKEN")
    min_sync_interval = 6 * 3600          # every customer shares one allowance at Meta
    fields = [Field("account", "Instagram name or link", "for example: @yourcompany", "It must be a Business or Creator account. Personal accounts cannot be read.")]
    help = ["Type your Instagram name or paste the link of your account, and press Connect.",
            "To read and answer messages and comments, connect “Instagram (sign in)” too."]

    def connect(self, inputs: dict) -> ConnectResult:
        name = username_of(inputs.get("account") or "")
        found = look_up(name)
        return ConnectResult(external_id=name, label="@" + str(found.get("username") or name)[:99], config={"username": name})

    def sync(self, connection: dict, secret: Optional[str]) -> list:
        name = connection["external_id"]
        try:
            info = look_up(name)
        except OurSide:
            return []                        # the numbers already read stay; the next round goes on
        now = datetime.now(timezone.utc)
        day, out = now.strftime("%Y-%m-%d"), []
        for metric, key in (("ig_followers", "followers_count"), ("ig_following", "follows_count"), ("ig_posts", "media_count")):
            if isinstance(info.get(key), (int, float)):
                out.append(Signal("metric", metric, float(info[key]), entity={"username": name}, occurred_at=now, dedupe_key=f"{metric}:{day}"))
        for item in (info.get("media") or {}).get("data") or []:
            entity = {"media_id": item.get("id"), "title": (item.get("caption") or "")[:90], "url": item.get("permalink", ""), "type": item.get("media_type", "")}
            for metric, key in (("ig_post_likes", "like_count"), ("ig_post_comments", "comments_count")):
                if isinstance(item.get(key), (int, float)):      # an account can hide its likes
                    out.append(Signal("metric", metric, float(item[key]), entity=entity, occurred_at=now, dedupe_key=f"{metric}:{item.get('id')}:{day}"))
        return out


register(InstagramPublic())
