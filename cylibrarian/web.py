"""Private Canalave portal routes hosted by CyAPI."""

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import stat
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cynthia.utils.ipc import IPCError
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from PIL import Image

from .inbox import IMAGE_SUFFIXES, VIDEO_SUFFIXES
from .media import ImagePreviewCache, MediaError, VideoCache
from .portal_auth import load_credentials, verify_password
from .remote_auth import load_token
from .remote_worker import MAX_IMAGE_BYTES
from .store import contributor_name
from .tagger import image_preview

PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",
        "127.0.0.0/8",
        "::1/128",
    )
)
COOKIE = "__Secure-canalave"
ASSETS = Path(__file__).parent / "portal"
INLINE_TYPES = {
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
    "video/mp4",
    "video/webm",
    "video/quicktime",
    "video/x-matroska",
}
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "media-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    ),
}


def video_container_type(data):
    if data.startswith(bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c")):
        return "video/x-ms-wmv"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"AVI ":
        return "video/x-msvideo"
    if data.startswith(b"\x00\x00\x01\xba"):
        return "video/mpeg"
    if data.startswith(b"\x00\x00\x01\xb3"):
        return "video/x-mpegvideo"
    if len(data) > 376:
        if all(data[offset] == 0x47 for offset in (0, 188, 376)):
            return "video/mp2t"
    if len(data) > 388 and all(data[offset] == 0x47 for offset in (4, 196, 388)):
        return "video/mp2t"
    if (
        len(data) >= 8
        and data[4:8] in {b"moov", b"mdat", b"wide"}
        and (
            int.from_bytes(data[:4], "big") in (0, 1)
            or int.from_bytes(data[:4], "big") >= 8
        )
    ):
        return "video/quicktime"
    if len(data) >= 16 and data[4:8] == b"ftyp":
        size = int.from_bytes(data[:4], "big")
        if 16 <= size <= len(data) and (size - 16) % 4 == 0:
            brands = {data[8:12], *(data[i : i + 4] for i in range(16, size, 4))}
            image_brands = {
                b"avif",
                b"avis",
                b"heic",
                b"heix",
                b"hevc",
                b"hevx",
                b"mif1",
                b"msf1",
            }
            if not brands & image_brands:
                return "video/quicktime" if data[8:12] == b"qt  " else "video/mp4"

    if not data.startswith(b"\x1a\x45\xdf\xa3"):
        return None

    def vint(offset, *, identifier=False):
        if offset >= len(data) or not data[offset]:
            return None
        mask, length = 0x80, 1
        while not data[offset] & mask:
            mask >>= 1
            length += 1
        if offset + length > len(data):
            return None
        value = int.from_bytes(data[offset : offset + length], "big")
        if not identifier:
            value &= (1 << (7 * length)) - 1
            if value == (1 << (7 * length)) - 1:
                return None
        return value, length

    header = vint(4)
    if header is None:
        return None
    size, length = header
    offset, end = 4 + length, 4 + length + size
    if end > len(data):
        return None
    while offset < end:
        element = vint(offset, identifier=True)
        if element is None:
            return None
        element_id, length = element
        offset += length
        element_size = vint(offset)
        if element_size is None:
            return None
        size, length = element_size
        offset += length
        if offset + size > end:
            return None
        if element_id == 0x4282:
            if data[offset : offset + size] == b"webm":
                return "video/webm"
            if data[offset : offset + size] == b"matroska":
                return "video/x-matroska"
            return None
        offset += size
    return None


async def json_body(request, limit=8192):
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "application/json"
    ):
        raise HTTPException(415)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(413)
    try:
        value = json.loads(body)
    except (ValueError, UnicodeError):
        raise HTTPException(400) from None
    if not isinstance(value, dict):
        raise HTTPException(400)
    return value


def create_router(context):
    router = APIRouter()
    router.cynthia_web_config_paths = (
        "canalave.portal_enabled",
        "canalave.portal_password_bypass",
        "canalave.portal_origin",
        "canalave.portal_networks",
        "canalave.portal_ca_certificate",
        "canalave.remote_worker_enabled",
    )
    if not context.config.get("canalave.portal_enabled", False):
        if context.config.get("canalave.remote_worker_enabled", False):
            raise ValueError("Remote workers require the private Canalave portal")
        return router
    origin = context.config.get("canalave.portal_origin", "")
    try:
        password_bypass = context.config.get("canalave.portal_password_bypass", False)
        if type(password_bypass) is not bool:
            raise ValueError
        parsed = urlsplit(origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError
        origin = f"https://{parsed.netloc.lower()}"
        networks = context.config.get("canalave.portal_networks", [])
        if not isinstance(networks, list) or not networks:
            raise ValueError
        networks = [ipaddress.ip_network(value, strict=True) for value in networks]
        if any(
            not any(
                net.version == allowed.version and net.subnet_of(allowed)
                for allowed in PRIVATE_NETWORKS
            )
            for net in networks
        ):
            raise ValueError
        salt, expected, proxy_key = load_credentials(Path.cwd())
        remote_enabled = context.config.get("canalave.remote_worker_enabled", False)
        if type(remote_enabled) is not bool:
            raise ValueError
        worker_token = load_token(Path.cwd()) if remote_enabled else None
    except (TypeError, ValueError, KeyError, OSError) as error:
        raise ValueError(
            "Invalid or missing private portal configuration or credentials"
        ) from error

    sessions = {}
    attempts = defaultdict(deque)
    hash_slots = asyncio.Semaphore(2)
    root = Path(context.config.get("canalave.path")).expanduser()
    image_cache = ImagePreviewCache()
    video_cache = VideoCache(root)

    async def proxy_check(request: Request):
        try:
            peer = ipaddress.ip_address(request.client.host)
        except (ValueError, AttributeError):
            raise HTTPException(404) from None
        key = request.headers.get("x-canalave-proxy-key", "")
        if (
            request.url.scheme != "https"
            or request.headers.get("host", "").lower() != parsed.netloc.lower()
            or not any(peer.version == net.version and peer in net for net in networks)
            or not hmac.compare_digest(key.encode("utf-8"), proxy_key.encode("ascii"))
        ):
            raise HTTPException(404)
        return str(peer)

    def public_ca():
        path = context.config.get("canalave.portal_ca_certificate", "")
        if not isinstance(path, str) or not path:
            raise HTTPException(503, "CA certificate is not configured")
        try:
            with open(Path(path).expanduser(), "rb") as source:
                data = source.read(65537)
            if len(data) > 65536:
                raise ValueError("Certificate is too large")
            certificate = x509.load_pem_x509_certificate(data)
            if not certificate.extensions.get_extension_for_class(
                x509.BasicConstraints
            ).value.ca:
                raise ValueError("Not a CA")
            return certificate.public_bytes(serialization.Encoding.DER)
        except (OSError, ValueError, x509.ExtensionNotFound):
            raise HTTPException(503, "CA certificate is unavailable") from None

    @router.get("/api/canalave-ca-fingerprint")
    async def ca_fingerprint():
        return Response(
            json.dumps({"sha256": hashlib.sha256(public_ca()).hexdigest()}),
            media_type="application/json",
            headers=SECURITY_HEADERS,
        )

    @router.get(
        "/canalave/bootstrap/ca-certificate", dependencies=[Depends(proxy_check)]
    )
    async def ca_certificate():
        return Response(
            public_ca(), media_type="application/pkix-cert", headers=SECURITY_HEADERS
        )

    async def session_check(request: Request, peer=Depends(proxy_check)):
        token = request.cookies.get(COOKIE, "")
        now = time.monotonic()
        expiry = sessions.get(token, 0)
        if expiry <= now:
            sessions.pop(token, None)
            raise HTTPException(401)
        return token

    def check_origin(request):
        if request.headers.get("origin") != origin:
            raise HTTPException(403)

    async def call(operation, **arguments):
        try:
            return await context.request(
                "LibrarianDaemon",
                operation,
                timeout=(
                    (300 if operation == "mobile_queue" else 120)
                    if operation
                    in {
                        "trash_empty",
                        "worker_claim",
                        "worker_complete",
                        "mobile_queue",
                        "portal_list",
                        "portal_collections",
                        "portal_contributors",
                    }
                    else 15
                ),
                **arguments,
            )
        except (IPCError, TimeoutError):
            raise HTTPException(503, "Canalave is unavailable") from None

    if remote_enabled:

        async def worker_check(request: Request, peer=Depends(proxy_check)):
            supplied = request.headers.get("authorization", "")
            expected_token = f"Bearer {worker_token}"
            if not hmac.compare_digest(
                supplied.encode("utf-8"), expected_token.encode("ascii")
            ):
                raise HTTPException(401)

        worker_operations = {
            "claim": ("worker_claim", {"client", "max_leases"}),
            "heartbeat": ("worker_heartbeat", {"client", "lease"}),
            "heartbeat_many": ("worker_heartbeat_many", {"client", "leases"}),
            "guidance": ("worker_guidance", {"client", "lease", "first", "second"}),
            "complete": (
                "worker_complete",
                {
                    "client",
                    "lease",
                    "visual",
                    "refined_first",
                    "refined_second",
                    "processing_seconds",
                },
            ),
            "release": ("worker_release", {"client", "lease"}),
            "release_many": ("worker_release_many", {"client", "leases"}),
        }

        @router.post(
            "/canalave/worker/{operation}", dependencies=[Depends(worker_check)]
        )
        async def worker_operation(operation: str, request: Request):
            if operation == "image":
                body = await json_body(request)
                if set(body) != {"client", "lease"}:
                    raise HTTPException(400)
                result = await call("worker_image", **body)
                digest = result.get("sha256")
                if not isinstance(digest, str) or not re.fullmatch(
                    r"[0-9a-f]{64}", digest
                ):
                    raise HTTPException(404)
                path = root / "blobs" / digest[:2] / digest
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_IMAGE_BYTES:
                        os.close(fd)
                        raise HTTPException(404)
                except OSError:
                    raise HTTPException(404) from None

                async def stream():
                    try:
                        while chunk := await asyncio.to_thread(
                            os.read, fd, 1024 * 1024
                        ):
                            yield chunk
                    finally:
                        os.close(fd)

                return StreamingResponse(
                    stream(),
                    media_type="application/octet-stream",
                    headers=SECURITY_HEADERS,
                )
            if operation not in worker_operations:
                raise HTTPException(404)
            name, allowed = worker_operations[operation]
            body = await json_body(request, limit=3 * 1024 * 1024)
            if set(body) - allowed:
                raise HTTPException(400)
            result = await call(name, **body)
            return Response(
                json.dumps(result, ensure_ascii=False),
                media_type="application/json",
                headers=SECURITY_HEADERS,
            )

    @router.get("/canalave/", dependencies=[Depends(proxy_check)])
    async def index():
        return Response(
            (ASSETS / "index.html").read_bytes(),
            media_type="text/html",
            headers=SECURITY_HEADERS,
        )

    @router.get("/canalave/item/{item_id}", dependencies=[Depends(proxy_check)])
    async def item_page(item_id: str):
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", item_id):
            raise HTTPException(404)
        return await index()

    @router.get("/canalave/portal.js", dependencies=[Depends(proxy_check)])
    async def javascript():
        return Response(
            (ASSETS / "portal.js").read_bytes(),
            media_type="text/javascript",
            headers=SECURITY_HEADERS,
        )

    @router.get("/canalave/portal.css", dependencies=[Depends(proxy_check)])
    async def stylesheet():
        return Response(
            (ASSETS / "portal.css").read_bytes(),
            media_type="text/css",
            headers=SECURITY_HEADERS,
        )

    @router.post("/canalave/api/login")
    async def login(request: Request, peer=Depends(proxy_check)):
        check_origin(request)
        body = await json_body(request)
        now = time.monotonic()
        for address in list(attempts):
            while attempts[address] and attempts[address][0] <= now - 300:
                attempts[address].popleft()
            if not attempts[address]:
                del attempts[address]
        if password_bypass:
            valid = not body
        else:
            if len(attempts) >= 4096 and peer not in attempts:
                raise HTTPException(429)
            history = attempts[peer]
            if len(history) >= 5:
                raise HTTPException(429)
            history.append(now)
            async with hash_slots:
                valid = await asyncio.to_thread(
                    verify_password, body.get("password"), salt, expected
                )
        if not valid:
            raise HTTPException(401, "Invalid login")
        attempts.pop(peer, None)
        for token, expiry in list(sessions.items()):
            if expiry <= now:
                del sessions[token]
        if len(sessions) >= 256:
            raise HTTPException(503)
        sessions.pop(request.cookies.get(COOKIE, ""), None)
        token = secrets.token_urlsafe(32)
        sessions[token] = now + 12 * 60 * 60
        response = Response(status_code=204, headers=SECURITY_HEADERS)
        response.set_cookie(
            COOKIE,
            token,
            max_age=12 * 60 * 60,
            secure=True,
            httponly=True,
            samesite="strict",
            path="/canalave",
        )
        return response

    @router.get("/canalave/api/session-mode", dependencies=[Depends(proxy_check)])
    async def session_mode():
        return Response(
            json.dumps({"password_bypass": password_bypass}),
            media_type="application/json",
            headers=SECURITY_HEADERS,
        )

    @router.post("/canalave/api/logout")
    async def logout(request: Request, token=Depends(session_check)):
        check_origin(request)
        sessions.pop(token, None)
        response = Response(status_code=204, headers=SECURITY_HEADERS)
        response.delete_cookie(
            COOKIE, secure=True, httponly=True, samesite="strict", path="/canalave"
        )
        return response

    async def rpc(request, operation, keys, token):
        check_origin(request)
        body = await json_body(
            request,
            (
                2 * 1024 * 1024
                if operation in {"portal_text_update", "series_reorder"}
                else 8192
            ),
        )
        if set(body) - set(keys):
            raise HTTPException(400)
        result = await call(operation, **body)
        if operation == "portal_item":
            result.pop("sha256", None)
        if (
            operation in {"review_item", "face_review_item"}
            and result.get("preview") is not None
        ):
            result["preview"] = base64.b64encode(result["preview"]).decode("ascii")
        return Response(
            json.dumps(result, ensure_ascii=False),
            media_type="application/json",
            headers=SECURITY_HEADERS,
        )

    @router.post("/canalave/api/submit-url")
    async def submit_url(request: Request, token=Depends(session_check)):
        check_origin(request)
        body = await json_body(request)
        try:
            if set(body) != {"url", "contributor"}:
                raise ValueError
            url = body["url"]
            if not isinstance(url, str) or not 1 <= len(url) <= 2000:
                raise ValueError
            parsed_url = urlsplit(url)
            if (
                parsed_url.scheme not in {"http", "https"}
                or not parsed_url.hostname
                or parsed_url.username is not None
                or parsed_url.password is not None
                or any(char.isspace() or ord(char) < 32 for char in url)
            ):
                raise ValueError
            _ = parsed_url.port
            contributor = contributor_name(body["contributor"])
        except (ValueError, TypeError):
            raise HTTPException(400) from None
        result = await call(
            "submit",
            kind="url",
            value=url,
            item_name=url,
            nsfw=False,
            provenance={"source": "android"},
            contributor=contributor,
            source_kind="android",
        )
        return Response(
            json.dumps(result), media_type="application/json", headers=SECURITY_HEADERS
        )

    @router.post("/canalave/mobile/status")
    async def mobile_status(request: Request, token=Depends(session_check)):
        check_origin(request)
        body = await json_body(request)
        digest = body.get("sha256")
        if (
            not {"sha256"} <= set(body) <= {"sha256", "contributor"}
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise HTTPException(400)
        try:
            contributor = (
                contributor_name(body["contributor"]) if "contributor" in body else None
            )
        except ValueError:
            raise HTTPException(400) from None
        result = await call("mobile_status", digest=digest, contributor=contributor)
        return Response(
            json.dumps(result), media_type="application/json", headers=SECURITY_HEADERS
        )

    @router.post("/canalave/mobile/upload")
    async def mobile_upload(request: Request, token=Depends(session_check)):
        check_origin(request)
        digest = request.headers.get("x-content-sha256", "")
        try:
            filename = base64.b64decode(
                request.headers.get("x-filename", ""), validate=True
            ).decode("utf-8")
            contributor = contributor_name(
                base64.b64decode(
                    request.headers.get("x-contributor", ""), validate=True
                ).decode("utf-8")
            )
            if (
                not re.fullmatch(r"[0-9a-f]{64}", digest)
                or not filename
                or filename != Path(filename).name
                or not filename.isprintable()
                or len(filename.encode("utf-8")) > 160
                or not (
                    Path(filename).suffix.lower() in IMAGE_SUFFIXES | VIDEO_SUFFIXES
                    or filename.lower().endswith((".tgz", ".tar.gz"))
                )
            ):
                raise ValueError
        except (ValueError, UnicodeError):
            raise HTTPException(400) from None
        stage = await call("prepare_upload")
        path = root / "staging" / stage["token"]
        hasher = hashlib.sha256()
        size = 0
        try:
            with path.open("wb") as file:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > 2 * 1024**3:
                        raise HTTPException(413)
                    hasher.update(chunk)
                    await asyncio.to_thread(file.write, chunk)
                await asyncio.to_thread(file.flush)
                await asyncio.to_thread(os.fsync, file.fileno())
            if not size or hasher.hexdigest() != digest:
                raise HTTPException(400)
            result = await call(
                "mobile_queue",
                token=stage["token"],
                digest=digest,
                filename=filename,
                contributor=contributor,
            )
            return Response(
                json.dumps(result),
                media_type="application/json",
                headers=SECURITY_HEADERS,
            )
        finally:
            path.unlink(missing_ok=True)

    operations = {
        "browse": (
            "portal_list",
            (
                "query",
                "offset",
                "include_nsfw",
                "tag",
                "exclude_item",
                "nsfw_only",
                "collection_id",
                "contributors",
                "item_kind",
                "date_from",
                "date_to",
                "include_tags",
                "exclude_tags",
                "chronological",
                "timeline",
                "deletion_suggested",
            ),
        ),
        "item": ("portal_item", ("item_id", "include_nsfw", "nsfw_only")),
        "collections": (
            "portal_collections",
            ("include_nsfw", "nsfw_only", "item_id", "item_kind"),
        ),
        "tags": ("portal_tags", ("offset", "include_nsfw", "nsfw_only", "sort")),
        "contributors": ("portal_contributors", ("include_nsfw", "nsfw_only")),
        "collection-create": ("portal_collection_create", ("name", "item_kind")),
        "collection-dissolve": (
            "portal_collection_dissolve",
            ("collection_id", "confirmed", "item_kind"),
        ),
        "collection-change": (
            "portal_collection_change",
            ("collection_id", "item_id", "add", "include_nsfw", "item_kind"),
        ),
        "deletion-list": ("deletion_list", ("offset", "include_nsfw")),
        "deletion-decide": ("deletion_decide", ("item_id", "decision", "include_nsfw")),
        "series-create": ("series_create", ("item_id", "include_nsfw")),
        "series-add": ("series_add", ("series_id", "item_id", "include_nsfw")),
        "series-get": ("series_get", ("series_id", "include_nsfw")),
        "series-list": (
            "series_list",
            ("offset", "include_nsfw", "nsfw_only", "item_kind"),
        ),
        "series-complete": (
            "series_complete",
            ("series_id", "complete", "include_nsfw"),
        ),
        "series-reorder": (
            "series_reorder",
            ("series_id", "item_ids", "include_nsfw"),
        ),
        "series-remove": (
            "series_remove",
            ("series_id", "item_id", "include_nsfw"),
        ),
        "series-dissolve": (
            "series_dissolve",
            ("series_id", "confirmed", "include_nsfw"),
        ),
        "text-read": (
            "portal_text_read",
            ("item_id", "page", "offset", "include_nsfw"),
        ),
        "text-update": (
            "portal_text_update",
            (
                "item_id",
                "item_title",
                "author_name",
                "publish_date",
                "description",
                "page",
                "text",
                "edit_start",
                "edit_delete",
                "revision",
                "include_nsfw",
            ),
        ),
        "status": ("ingest_status", ()),
        "ingest": ("ingest_state", ("state",)),
        "retry": ("ingest_retry", ("job_id",)),
        "inbox-pending": ("inbox_pending", ()),
        "inbox-approve": ("inbox_approve", ("job_id", "contributor")),
        "review": ("review_item", ("item_id", "excluded", "include_nsfw")),
        "accept": ("review_accept", ("item_id", "review_id", "include_nsfw")),
        "finish": ("review_finish", ("item_id", "review_ids", "include_nsfw")),
        "confirm-all": ("review_confirm_all", ("item_id", "include_nsfw")),
        "item-trash": ("review_trash", ("item_id", "include_nsfw")),
        "pending-images": ("pending_images", ("offset", "include_nsfw", "nsfw_only")),
        "pending-trash": ("pending_trash", ("item_ids", "include_nsfw", "nsfw_only")),
        "trash": (
            "trash_list",
            ("include_nsfw", "query", "offset", "item_kind", "nsfw_only"),
        ),
        "trash-restore": ("trash_restore", ("item_id", "include_nsfw")),
        "trash-queue-purge": (
            "trash_queue_purge",
            ("confirmed", "include_nsfw", "nsfw_only"),
        ),
        "trash-purge-status": ("trash_purge_status", ()),
        "trash-empty": (
            "trash_empty",
            ("confirmed", "include_nsfw", "max_items", "before"),
        ),
        "tag": ("review_add_tag", ("item_id", "tag_name", "include_nsfw")),
        "tag-resolve": (
            "resolve_tag_conflict",
            ("item_id", "conflict_id", "candidate_name", "include_nsfw"),
        ),
        "tag-remove": ("review_remove_tag", ("item_id", "tag_name", "include_nsfw")),
        "tag-accept": ("review_accept_tag", ("item_id", "tag_name", "include_nsfw")),
        "classify": ("review_classify", ("item_id", "nsfw", "include_nsfw")),
        "face": ("face_review_item", ("excluded", "include_nsfw", "include_assigned")),
        "face-assign": (
            "face_assign",
            ("face_id", "name", "person_name", "include_nsfw"),
        ),
        "face-add": ("face_add", ("item_id", "box", "include_nsfw")),
        "face-gallery": (
            "face_gallery",
            ("query", "status", "offset", "include_nsfw", "nsfw_only", "person_id"),
        ),
        "face-groups": (
            "face_groups",
            ("query", "status", "offset", "include_nsfw", "nsfw_only"),
        ),
        "face-merge": ("face_merge", ("source_id", "target_id", "include_nsfw")),
        "face-rename": (
            "face_rename",
            ("person_id", "person_name", "include_nsfw"),
        ),
        "face-remove": ("face_remove", ("face_id", "include_nsfw")),
        "similar": ("similar", ("item_id", "include_nsfw", "nsfw_only")),
    }

    def route_for(operation, keys):
        async def handler(request: Request, token=Depends(session_check)):
            return await rpc(request, operation, keys, token)

        return handler

    for path, (operation, keys) in operations.items():
        router.add_api_route(
            f"/canalave/api/{path}", route_for(operation, keys), methods=["POST"]
        )

    @router.get("/canalave/media/{item_id}")
    async def media(
        item_id: str,
        request: Request,
        include_nsfw: bool = False,
        preview: bool = False,
        playback: bool = False,
        trash: bool = False,
        token=Depends(session_check),
    ):
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", item_id):
            raise HTTPException(404)
        if trash and (not preview or playback):
            raise HTTPException(404)
        item = await call(
            "portal_blob", item_id=item_id, include_nsfw=include_nsfw, trash=trash
        )
        digest = item.get("sha256")
        if (
            not item.get("found")
            or not item.get("archived")
            or item.get("kind") != "file"
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise HTTPException(404)
        path = root / "blobs" / digest[:2] / digest
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                os.close(fd)
                raise HTTPException(404)
        except OSError:
            raise HTTPException(404) from None
        if preview and playback:
            os.close(fd)
            raise HTTPException(400, "Choose either preview or playback")
        is_video_name = Path(item["name"]).suffix.lower() in {
            ".mp4",
            ".m4v",
            ".mov",
            ".webm",
            ".mkv",
            ".avi",
            ".mpg",
            ".mpeg",
            ".3gp",
            ".mts",
            ".m2ts",
            ".wmv",
        }
        video_type = None
        if is_video_name:
            try:
                header = await asyncio.to_thread(os.pread, fd, 4096, 0)
                video_type = video_container_type(header)
            except OSError:
                os.close(fd)
                raise HTTPException(404) from None
        preview_headers = None
        if preview:
            etag = (
                f'"preview-v1-{digest}-{info.st_size:x}-'
                f"{info.st_mtime_ns:x}-{info.st_ctime_ns:x}-"
                f'{hashlib.sha256(item["name"].encode()).hexdigest()[:16]}"'
            )
            preview_headers = {
                **SECURITY_HEADERS,
                "Cache-Control": "private, max-age=0, must-revalidate",
                "ETag": etag,
                "Vary": "Cookie",
            }
            if request.headers.get("if-none-match") == etag:
                os.close(fd)
                return Response(status_code=304, headers=preview_headers)
        if playback or (preview and is_video_name):
            if not video_type:
                os.close(fd)
                raise HTTPException(415, "Unsupported video container")

            async def validate():
                current = await call(
                    "portal_blob",
                    item_id=item_id,
                    include_nsfw=include_nsfw,
                    trash=trash,
                )
                return (
                    current.get("found")
                    and current.get("archived")
                    and current.get("kind") == "file"
                    and current.get("sha256") == digest
                )

            try:
                cached_fd = await video_cache.get(
                    digest, path, fd, video_type, preview, validate
                )
            except MediaError as error:
                raise HTTPException(error.status, str(error)) from None
            finally:
                os.close(fd)
            fd = cached_fd
            info = os.fstat(fd)
            derived_type = "image/jpeg" if preview else "video/mp4"
        elif preview:
            try:
                with os.fdopen(fd, "rb") as file:
                    key = (
                        digest,
                        Path(item["name"]).suffix.lower(),
                        info.st_dev,
                        info.st_ino,
                        info.st_size,
                        info.st_mtime_ns,
                        info.st_ctime_ns,
                    )

                    async def generate():
                        result = await asyncio.to_thread(
                            image_preview, file, item["name"]
                        )
                        return None if result is None else base64.b64decode(result[1])

                    preview_data = await image_cache.get(key, generate)
            except (
                OSError,
                ValueError,
                Image.DecompressionBombError,
                Image.DecompressionBombWarning,
            ):
                raise HTTPException(404) from None
            if preview_data is None:
                raise HTTPException(404)
            return Response(
                preview_data,
                media_type="image/jpeg",
                headers=preview_headers,
            )
        else:
            derived_type = None
        start, end = 0, info.st_size - 1
        range_header = request.headers.get("range")
        if range_header:
            match = (
                re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
                if len(range_header) <= 128
                else None
            )
            if not match or (not match[1] and not match[2]) or info.st_size == 0:
                os.close(fd)
                raise HTTPException(
                    416, headers={"Content-Range": f"bytes */{info.st_size}"}
                )
            if not match[1]:
                length = int(match[2])
                start = max(0, info.st_size - length)
            else:
                start = int(match[1])
                if match[2]:
                    end = min(end, int(match[2]))
            if start > end:
                os.close(fd)
                raise HTTPException(
                    416, headers={"Content-Range": f"bytes */{info.st_size}"}
                )
        inline_video_names = {".mp4", ".m4v", ".mov", ".webm", ".mkv"}
        if derived_type:
            media_type = derived_type
        elif is_video_name and (
            video_type is None
            or Path(item["name"]).suffix.lower() not in inline_video_names
        ):
            media_type = "application/octet-stream"
        else:
            media_type = (
                video_type
                or mimetypes.guess_type(item["name"])[0]
                or "application/octet-stream"
            )
        inline = media_type in INLINE_TYPES
        if not inline:
            media_type = "application/octet-stream"
        headers = {
            **(preview_headers if preview else SECURITY_HEADERS),
            "Content-Disposition": (
                "inline" if inline else 'attachment; filename="canalave-download"'
            ),
            "Accept-Ranges": "bytes",
            "Content-Length": str(max(0, end - start + 1)),
        }
        if range_header:
            headers["Content-Range"] = f"bytes {start}-{end}/{info.st_size}"

        async def stream():
            with os.fdopen(fd, "rb") as file:
                file.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = await asyncio.to_thread(
                        file.read, min(256 * 1024, remaining)
                    )
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(
            stream(),
            status_code=206 if range_header else 200,
            media_type=media_type,
            headers=headers,
        )

    return router
