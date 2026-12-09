"""Metadata and original media retrieval for explicitly submitted web posts."""

import asyncio
import base64
import ipaddress
import json
import os
import re
import socket
import stat
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import aiohttp

from .portal_auth import check_git_exclusions


def _decode(value):
    return base64.b64decode(value).decode("ascii")


BOARD_SITE = _decode("aHlwbm9odWI=")
BOARD_HOST = _decode("aHlwbm9odWIubmV0")


class IngestError(ValueError):
    pass


def pixiv_headers():
    headers = {"Referer": "https://www.pixiv.net/"}
    try:
        fd = os.open("canalave-web-credentials.json", os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return headers
    try:
        with os.fdopen(fd, "rb") as file:
            try:
                check_git_exclusions(Path.cwd(), ("canalave-web-credentials.json",))
            except RuntimeError as exc:
                raise IngestError(
                    "Web credentials must be ignored and untracked."
                ) from exc
            info = os.fstat(file.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077
                or info.st_size > 4096
            ):
                raise IngestError(
                    "Web credentials must be private and owner-controlled."
                )
            data = json.load(file)
        token = data.get("pixiv_session")
        if not isinstance(token, str) or not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,512}", token
        ):
            raise IngestError("Pixiv credentials are invalid.")
        headers["Cookie"] = f"PHPSESSID={token}"
        return headers
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        if isinstance(exc, IngestError):
            raise
        raise IngestError("Web credentials could not be read.") from exc


def source_url(url):
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
        ):
            return None
        host = (parsed.hostname or "").lower()
        if host in {BOARD_HOST, f"www.{BOARD_HOST}"}:
            query = parse_qs(parsed.query)
            ids = query.get("id", [])
            if (
                parsed.path == "/index.php"
                and query.get("page") == ["post"]
                and query.get("s") == ["view"]
                and len(ids) == 1
                and re.fullmatch(r"[0-9]{1,20}", ids[0])
            ):
                return BOARD_SITE, ids[0]
        if host in {"pixiv.net", "www.pixiv.net", "phixiv.net", "www.phixiv.net"}:
            match = re.fullmatch(
                r"/(?:[a-z]{2}/)?artworks/([0-9]{1,20})/?", parsed.path
            )
            if match:
                return "pixiv", match.group(1)
        if host == "bsky.app":
            match = re.fullmatch(
                r"/profile/([a-zA-Z0-9.:-]{1,253})/post/([a-zA-Z0-9]{1,64})/?",
                parsed.path,
            )
            if match:
                return "bluesky", match.groups()
    except ValueError:
        pass
    return None


class PublicResolver(aiohttp.abc.AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        records = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=family, type=socket.SOCK_STREAM
        )
        resolved = []
        for af, _, proto, _, address in records:
            ip = ipaddress.ip_address(address[0])
            if not ip.is_global:
                raise IngestError("Source resolved to a non-public address.")
            resolved.append(
                {
                    "hostname": host,
                    "host": str(ip),
                    "port": port,
                    "family": af,
                    "proto": proto,
                    "flags": socket.AI_NUMERICHOST,
                }
            )
        if not resolved:
            raise IngestError("Source address could not be resolved.")
        return resolved

    async def close(self):
        pass


def valid_target(url, hosts):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or not parsed.hostname
        or parsed.hostname.lower() not in hosts
    ):
        raise IngestError("Source returned an unsupported media address.")
    if aiohttp.helpers.is_ip_address(parsed.hostname):
        raise IngestError("IP addresses are not supported.")


class Client:
    def __init__(self):
        self.session = None

    async def __aenter__(self):
        connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
        self.session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=120, connect=15),
            headers={"User-Agent": "CyLibrarian/1.0"},
            trust_env=False,
        )
        return self

    async def __aexit__(self, *args):
        await self.session.close()

    async def read(self, url, hosts, limit, headers=None, media=False):
        valid_target(url, hosts)
        try:
            async with self.session.get(
                url, headers=headers, allow_redirects=False
            ) as response:
                if response.status != 200:
                    raise IngestError(f"Source returned HTTP {response.status}.")
                mime = response.content_type.lower()
                if media and mime not in {
                    "image/jpeg",
                    "image/png",
                    "image/gif",
                    "image/webp",
                    "video/mp4",
                    "video/webm",
                    "video/quicktime",
                }:
                    raise IngestError("Source returned an unsupported media type.")
                if (
                    response.content_length is not None
                    and response.content_length > limit
                ):
                    raise IngestError("Source response exceeds the size limit.")
                data = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > limit:
                        raise IngestError("Source response exceeds the size limit.")
                return bytes(data), mime
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise IngestError("Source request failed or timed out.") from exc

    async def json(self, url, hosts, headers=None):
        data, _ = await self.read(url, hosts, 4 * 1024 * 1024, headers=headers)
        try:
            return json.loads(data)
        except (ValueError, UnicodeError) as exc:
            raise IngestError("Source returned invalid metadata.") from exc


class PostHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.text = []
        self.link = None
        self.source = None
        self.artists = []
        self.artist = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "a":
            self.link = [attributes.get("href", ""), ""]
        elif tag == "input" and attributes.get("name") == "source":
            self.source = attributes.get("value")
        elif tag == "li" and "tag-type-artist" in attributes.get("class", "").split():
            self.artist = True

    def handle_data(self, data):
        self.text.append(data)
        if self.link is not None:
            self.link[1] += data

    def handle_endtag(self, tag):
        if tag == "a" and self.link is not None:
            self.links.append(self.link)
            if self.artist and "page=post" in self.link[0]:
                self.artists.append(self.link[1].strip())
            self.link = None
        elif tag == "li":
            self.artist = False


async def describe(client, url):
    match = source_url(url)
    if not match:
        raise IngestError("Unsupported source URL.")
    site, identifier = match
    if site == BOARD_SITE:
        canonical = f"https://{BOARD_HOST}/index.php?page=post&s=view&id={identifier}"
        api = f"https://{BOARD_HOST}/index.php?page=dapi&s=post&q=index&id={identifier}&json=1"
        records = await client.json(api, {BOARD_HOST})
        if not isinstance(records, list) or len(records) != 1:
            raise IngestError("Post is unavailable or restricted.")
        record = records[0]
        html, _ = await client.read(canonical, {BOARD_HOST}, 4 * 1024 * 1024)
        page = PostHTML()
        page.feed(html.decode("utf-8", "replace"))
        original = next(
            (
                urljoin(canonical, href)
                for href, text in page.links
                if text.strip().casefold() == "original image"
            ),
            record.get("file_url"),
        )
        text = " ".join(" ".join(page.text).split())
        posted = re.search(r"\bPosted:\s*(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", text)
        return {
            "site": site,
            "url": canonical,
            "nsfw": True,
            "tags": str(record.get("tags", "")).split(),
            "metadata": {
                "uploader": record.get("owner"),
                "upload_date": posted.group(1) if posted else None,
                "original_source": page.source or None,
                "artists": page.artists,
            },
            "media": [(original, {BOARD_HOST, f"www.{BOARD_HOST}"}, {})],
        }
    if site == "pixiv":
        canonical = f"https://www.pixiv.net/artworks/{identifier}"
        headers = pixiv_headers()
        base = f"https://www.pixiv.net/ajax/illust/{identifier}"
        result = await client.json(base, {"www.pixiv.net"}, headers)
        pages = await client.json(base + "/pages", {"www.pixiv.net"}, headers)
        if result.get("error") or pages.get("error"):
            raise IngestError(
                "Pixiv artwork is unavailable or requires authentication."
            )
        data = result.get("body")
        entries = pages.get("body")
        if not isinstance(data, dict) or not isinstance(entries, list):
            raise IngestError("Pixiv artwork metadata is unavailable.")
        if data.get("illustType") == 2:
            raise IngestError("Pixiv animated artwork is not supported.")
        tags = data.get("tags", {}).get("tags", [])
        return {
            "site": site,
            "url": canonical,
            "nsfw": True,
            "tags": [
                entry["tag"]
                for entry in tags
                if isinstance(entry, dict) and isinstance(entry.get("tag"), str)
            ],
            "metadata": {
                "author": data.get("userName"),
                "author_id": data.get("userId"),
                "title": data.get("title"),
                "upload_date": data.get("uploadDate"),
            },
            "media": [
                (
                    entry.get("urls", {}).get("original"),
                    {"i.pximg.net"},
                    {"Referer": "https://www.pixiv.net/"},
                )
                for entry in entries
                if isinstance(entry, dict)
            ],
        }
    actor, post_id = identifier
    hosts = {"public.api.bsky.app"}
    if actor.startswith("did:plc:"):
        did = actor
    elif ":" not in actor:
        resolved = await client.json(
            "https://public.api.bsky.app/xrpc/com.atproto.identity.resolveHandle?"
            + urlencode({"handle": actor}),
            hosts,
        )
        did = resolved.get("did")
    else:
        raise IngestError("Bluesky identity is unsupported.")
    if not isinstance(did, str) or not re.fullmatch(r"did:plc:[a-z2-7]{24}", did):
        raise IngestError("Bluesky identity is unavailable or unsupported.")
    uri = f"at://{did}/app.bsky.feed.post/{post_id}"
    result = await client.json(
        "https://public.api.bsky.app/xrpc/app.bsky.feed.getPosts?"
        + urlencode({"uris": uri}),
        hosts,
    )
    posts = result.get("posts", [])
    if len(posts) != 1 or posts[0].get("uri") != uri:
        raise IngestError("Bluesky post is unavailable or restricted.")
    post = posts[0]
    record = post.get("record", {})
    document = await client.json(f"https://plc.directory/{did}", {"plc.directory"})
    services = document.get("service", []) if document.get("id") == did else []
    pds = next(
        (s.get("serviceEndpoint") for s in services if s.get("id") == "#atproto_pds"),
        None,
    )
    if not isinstance(pds, str):
        raise IngestError("Bluesky media server is unavailable.")
    parsed = urlsplit(pds)
    if (
        parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or not parsed.hostname
    ):
        raise IngestError("Bluesky media server is invalid.")
    if parsed.hostname != "bsky.social" and not parsed.hostname.endswith(
        ".host.bsky.network"
    ):
        raise IngestError("This Bluesky media server is not supported.")
    pds_hosts = {parsed.hostname.lower()}
    valid_target(pds, pds_hosts)
    embed = record.get("embed", {})
    if embed.get("$type") == "app.bsky.embed.recordWithMedia":
        embed = embed.get("media", {})
    blobs = []
    if embed.get("$type") == "app.bsky.embed.images":
        blobs = [entry.get("image", {}) for entry in embed.get("images", [])]
    elif embed.get("$type") == "app.bsky.embed.video":
        blobs = [embed.get("video", {})]
    media = []
    for blob in blobs:
        cid = blob.get("ref", {}).get("$link")
        if not isinstance(cid, str) or not re.fullmatch(r"[a-z0-9]{20,128}", cid):
            raise IngestError("Bluesky media reference is invalid.")
        media.append(
            (
                pds.rstrip("/")
                + "/xrpc/com.atproto.sync.getBlob?"
                + urlencode({"did": did, "cid": cid}),
                pds_hosts,
                {},
            )
        )
    tags = list(record.get("tags", []))
    for facet in record.get("facets", []):
        tags.extend(
            feature.get("tag")
            for feature in facet.get("features", [])
            if feature.get("$type") == "app.bsky.richtext.facet#tag"
        )
    labels = [label.get("val") for label in post.get("labels", [])]
    return {
        "site": site,
        "url": f"https://bsky.app/profile/{actor}/post/{post_id}",
        "nsfw": any(
            label in {"porn", "sexual", "nudity", "graphic-media"} for label in labels
        ),
        "tags": tags,
        "metadata": {
            "author": post.get("author", {}).get("handle"),
            "author_id": did,
            "text": record.get("text"),
            "upload_date": record.get("createdAt"),
        },
        "media": media,
    }
