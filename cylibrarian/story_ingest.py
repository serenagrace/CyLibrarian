"""Extraction helpers for supported text archives."""

import base64
import re
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin, urlsplit

from .web_ingest import IngestError

_ARCHIVE_HOST = base64.b64decode("bWNzdG9yaWVzLmNvbQ==").decode("ascii")
_ARCHIVE_SITE = base64.b64decode("bWNzdG9yaWVz").decode("ascii")
_LEGACY_HOST = base64.b64decode("YXNzdHItbWlycm9yLm9yZw==").decode("ascii")
_LEGACY_ORIGINAL_HOST = base64.b64decode("YXNzdHIub3Jn").decode("ascii")
_LEGACY_SITE = base64.b64decode("YXNzdHI=").decode("ascii")
_SLUG = r"[A-Za-z0-9][A-Za-z0-9_-]{0,149}"
_CHAPTER = re.compile(rf"^/({_SLUG})/({_SLUG})\.html$")
_DIRECTORY = re.compile(rf"^/({_SLUG})/?$")
_RESERVED = {"authors", "tags", "titles", "faq", "index", "whatsnew"}
_VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}


def archive_directory(url):
    """Return a canonical story directory for a supported source URL."""
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or (parsed.hostname or "").lower()
            not in {_ARCHIVE_HOST, "www." + _ARCHIVE_HOST}
            or parsed.query
            or parsed.fragment
        ):
            return None
        match = _DIRECTORY.fullmatch(parsed.path) or _CHAPTER.fullmatch(parsed.path)
        if not match or match.group(1).lower() in _RESERVED:
            return None
        return f"https://{_ARCHIVE_HOST}/{match.group(1)}/"
    except ValueError:
        return None


def legacy_url(url):
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        path = unquote(parsed.path)
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or host
            not in {
                _LEGACY_HOST,
                "www." + _LEGACY_HOST,
                _LEGACY_ORIGINAL_HOST,
                "www." + _LEGACY_ORIGINAL_HOST,
            }
            or parsed.query
            or parsed.fragment
            or any(part in {".", ".."} for part in path.split("/"))
            or "\\" in path
            or any(ord(char) < 32 for char in path)
            or not re.search(r"\.(?:html?|txt)$", path, re.I)
        ):
            return None
        return url
    except ValueError:
        return None


def story_source(url):
    return archive_directory(url) or legacy_url(url)


class _Index(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.chapters = []
        self.next = None
        self.title = ""
        self._stack = []
        self._title_parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if tag == "meta" and attrs.get("name"):
            self.meta[attrs["name"].casefold()] = attrs.get("content", "")
        elif tag == "link" and "next" in attrs.get("rel", "").split():
            self.next = attrs.get("href")
        elif tag == "a" and any("chapter" in entry for entry in self._stack):
            self.chapters.append(attrs.get("href", ""))
        if tag not in _VOID:
            self._stack.append(classes)

    def handle_endtag(self, tag):
        if tag not in _VOID and self._stack:
            if tag == "h3" and "title" in self._stack[-1]:
                self.title = "".join(self._title_parts).strip()
            self._stack.pop()

    def handle_data(self, data):
        if self._stack and "title" in self._stack[-1]:
            self._title_parts.append(data)


class _Article(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.skip = 0
        self.found = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if not self.depth:
            if tag == "article" and attrs.get("id") == _ARCHIVE_SITE:
                self.depth = 1
                self.found = True
            return
        if tag in {"header", "nav", "script", "style", "footer"}:
            self.skip += 1
        if tag not in _VOID:
            self.depth += 1
        if self.skip:
            return
        if tag in {"p", "section", "div", "h2", "h3", "h4", "blockquote"}:
            self.parts.append("\n\n")
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "hr":
            self.parts.append("\n\n* * *\n\n")

    def handle_endtag(self, tag):
        if not self.depth or tag in _VOID:
            return
        if tag in {"header", "nav", "script", "style", "footer"} and self.skip:
            self.skip -= 1
        self.depth -= 1
        if not self.skip and tag in {
            "p",
            "section",
            "div",
            "h2",
            "h3",
            "h4",
            "blockquote",
        }:
            self.parts.append("\n\n")

    def handle_data(self, data):
        if self.depth and not self.skip:
            self.parts.append(data)

    def text(self):
        lines = [
            re.sub(r"[ \t\r\f\v]+", " ", line).strip()
            for line in "".join(self.parts).split("\n")
        ]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


class _Legacy(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_body = False
        self.skip = []
        self.in_title = False
        self.title = []
        self.meta = {}
        self.parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title":
            self.in_title = True
        elif tag == "meta" and attrs.get("name"):
            self.meta[attrs["name"].casefold()] = attrs.get("content", "")
        elif tag == "body":
            self.in_body = True
        if not self.in_body:
            return
        if self.skip:
            if tag not in _VOID:
                self.skip.append(tag)
            return
        if tag in {
            "script",
            "style",
            "nav",
            "footer",
            "form",
            "iframe",
            "noscript",
            "table",
        }:
            self.skip.append(tag)
        elif tag in {"p", "section", "div", "h1", "h2", "h3", "blockquote"}:
            self.parts.append("\n\n")
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "hr":
            self.parts.append("\n\n* * *\n\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if self.skip:
            if tag in self.skip:
                while self.skip:
                    if self.skip.pop() == tag:
                        break
            return
        if tag == "body":
            self.in_body = False
        elif self.in_body and tag in {
            "p",
            "section",
            "div",
            "h1",
            "h2",
            "h3",
            "blockquote",
        }:
            self.parts.append("\n\n")

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data)
        elif self.in_body and not self.skip:
            self.parts.append(data)

    def text(self):
        lines = [
            re.sub(r"[ \t\r\f\v]+", " ", line).strip()
            for line in "".join(self.parts).split("\n")
        ]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


async def _html(client, url, limit=4 * 1024 * 1024):
    data, mime = await client.read(url, {_ARCHIVE_HOST}, limit)
    if mime not in {"text/html", "application/xhtml+xml"}:
        raise IngestError("Story source returned an unsupported document.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise IngestError("Story source returned invalid text encoding.") from exc


async def describe_archive_story(client, url):
    directory = archive_directory(url)
    if not directory:
        raise IngestError("Unsupported story URL.")
    index = _Index()
    index.feed(await _html(client, directory))
    title = index.title.strip()
    author = index.meta.get("dcterms.creator", "").strip()
    if not title or not author:
        raise IngestError("Story metadata is incomplete.")
    references = index.chapters or ([index.next] if index.next else [])
    pages = []
    seen = set()
    for reference in references:
        address = urljoin(directory, reference)
        if archive_directory(address) != directory:
            raise IngestError("Story contains an unsupported page address.")
        if not _CHAPTER.fullmatch(urlsplit(address).path):
            raise IngestError("Story contains an unsupported page address.")
        if address not in seen:
            pages.append(address)
            seen.add(address)
    if not pages or len(pages) > 200:
        raise IngestError("Story has no supported pages or exceeds the page limit.")
    tags = []
    codes = index.meta.get("dcterms.subject", "").split()
    if len(codes) > 64:
        raise IngestError("Story exceeds the category limit.")
    for code in codes:
        if not re.fullmatch(r"[a-z0-9]{1,32}", code):
            raise IngestError("Story contains an unsupported category.")
        category = _Index()
        category.feed(await _html(client, f"https://{_ARCHIVE_HOST}/Tags/{code}.html"))
        match = re.fullmatch(
            rf"Category:\s*{re.escape(code)}\s*-\s*(.+)", category.title, re.I
        )
        if not match:
            raise IngestError("Story category meaning is unavailable.")
        tags.append(match.group(1).strip())
    contents = []
    size = 0
    for page in pages:
        article = _Article()
        article.feed(await _html(client, page))
        text = article.text()
        if not article.found or not text:
            raise IngestError("Story page content is unavailable.")
        size += len(text.encode("utf-8"))
        if size > 32 * 1024 * 1024:
            raise IngestError("Story exceeds the total size limit.")
        contents.append({"url": page, "content": text})
    return {
        "site": _ARCHIVE_SITE,
        "url": directory,
        "title": title,
        "author": author,
        "date": index.meta.get("dcterms.date", "").strip(),
        "description": index.meta.get("dcterms.description", "").strip(),
        "tags": tags,
        "pages": contents,
    }


async def describe_legacy_story(client, url):
    if not legacy_url(url):
        raise IngestError("Unsupported story URL.")
    parsed = urlsplit(url)
    data, mime = await client.read(url, {parsed.hostname.lower()}, 4 * 1024 * 1024)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("windows-1252", "replace")
    path = unquote(parsed.path)
    author_match = re.search(r"/authors/([^/]+)/", path, re.I)
    author = author_match.group(1).replace("_", " ") if author_match else ""
    if mime == "text/plain":
        title = path.rsplit("/", 1)[-1].rsplit(".", 1)[0].replace("_", " ")
        content = re.sub(r"\n{3,}", "\n\n", text.replace("\r\n", "\n")).strip()
        tags = []
        date = ""
        description = ""
    elif mime in {"text/html", "application/xhtml+xml"}:
        page = _Legacy()
        page.feed(text)
        title = " ".join("".join(page.title).split())
        content = page.text()
        tags = [
            tag.strip()
            for tag in page.meta.get("keywords", "").split(",")
            if tag.strip()
        ]
        date = page.meta.get("date", "").strip()
        description = page.meta.get("description", "").strip()
    else:
        raise IngestError("Story source returned an unsupported document.")
    if not title or not content:
        raise IngestError("Story page content is unavailable.")
    if len(tags) > 64 or any(len(tag) > 1024 or not tag.isprintable() for tag in tags):
        raise IngestError("Story contains unsupported categories.")
    return {
        "site": _LEGACY_SITE,
        "url": url,
        "title": title,
        "author": author,
        "date": date,
        "description": description,
        "tags": tags,
        "pages": [{"url": url, "content": content}],
    }


async def describe_story(client, url):
    if archive_directory(url):
        return await describe_archive_story(client, url)
    if legacy_url(url):
        return await describe_legacy_story(client, url)
    raise IngestError("Unsupported story URL.")
