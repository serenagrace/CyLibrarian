import asyncio
import base64
import hashlib
import io
from types import SimpleNamespace

import httpx
from cyapi.web import WebHost
from cynthia.utils.config import Config
from cynthia.utils.ipc import Client, Server
from PIL import Image
from test_canalave import daemon

from cylibrarian.portal_auth import create_credentials, load_credentials


def test_mobile_backup(daemon, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)
    create_credentials(tmp_path, "synthetic-password-for-test")
    _, _, key = load_credentials(tmp_path)

    async def run():
        await daemon.initialize()
        ipc_server = Server(str(tmp_path / "ipc.sock"), daemon.operations)
        await ipc_server.start()
        ipc = Client({"LibrarianDaemon": str(tmp_path / "ipc.sock")})
        context = SimpleNamespace(
            config=Config(
                {
                    "canalave": {
                        "path": str(daemon.root),
                        "portal_enabled": True,
                        "portal_origin": "https://canalave.test",
                        "portal_networks": ["192.168.20.0/24"],
                    }
                }
            ),
            request=ipc.request,
        )
        host = WebHost([8123])
        host.register_exports("cylibrarian", ["cylibrarian.web:create_router"], context)
        transport = httpx.ASGITransport(
            app=host._servers[8123].config.app, client=("192.168.20.5", 5000)
        )
        image = io.BytesIO()
        Image.new("RGB", (8, 8), "blue").save(image, format="PNG")
        payload = image.getvalue()
        digest = hashlib.sha256(payload).hexdigest()
        encode = lambda value: base64.b64encode(value.encode()).decode()
        headers = {
            "x-canalave-proxy-key": key,
            "origin": "https://canalave.test",
            "x-content-sha256": digest,
            "x-filename": encode("photo.png"),
            "x-contributor": encode("Test Contributor"),
        }
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="https://canalave.test", headers=headers
            ) as client:
                status = "/canalave/mobile/status"
                upload = "/canalave/mobile/upload"
                assert (
                    await client.post(status, json={"sha256": digest})
                ).status_code == 401
                assert (
                    await client.post(
                        "/canalave/api/login",
                        json={"password": "synthetic-password-for-test"},
                    )
                ).status_code == 204
                assert (
                    await client.post(
                        status, json={"sha256": digest, "contributor": ""}
                    )
                ).status_code == 400
                assert not (await client.post(status, json={"sha256": digest})).json()[
                    "found"
                ]
                assert (
                    await client.post(upload, content=b"incorrect")
                ).status_code == 400
                assert not (await client.post(status, json={"sha256": digest})).json()[
                    "found"
                ]
                assert (await client.post(upload, content=payload)).json()["queued"]
                assert (await client.post(status, json={"sha256": digest})).json()[
                    "found"
                ]
                for contributor in ("Another Contributor", "another contributor"):
                    assert (
                        await client.post(
                            status, json={"sha256": digest, "contributor": contributor}
                        )
                    ).json()["found"]
                assert (await daemon.inbox.status())["duplicate_files"] == 0
                assert not (await client.post(upload, content=payload)).json()["queued"]
                pending = (await daemon.inbox.pending())["jobs"]
                assert len(pending) == 1
                assert pending[0]["name"] == "photo.png"
                assert pending[0]["contributor"] == "Test Contributor"
                async with await daemon.store.connect() as conn:
                    cur = await conn.execute(
                        "SELECT name FROM inbox_jobs WHERE id=%s", (pending[0]["id"],)
                    )
                    source = (await cur.fetchone())["name"]
                (daemon.inbox.inbox / source).unlink()
                assert not (await client.post(status, json={"sha256": digest})).json()[
                    "found"
                ]
                assert (await client.post(upload, content=payload)).json()["queued"]
                pending = (await daemon.inbox.pending())["jobs"]
                assert len(pending) == 1
                assert (
                    await daemon.inbox.approve(
                        pending[0]["id"], pending[0]["contributor"]
                    )
                )["approved"]
                await daemon.inbox.process_next()
                async with await daemon.store.connect() as conn:
                    cur = await conn.execute("SELECT status FROM analysis_jobs")
                    assert (await cur.fetchone())["status"] == "queued"
                assert (await client.post(status, json={"sha256": digest})).json()[
                    "found"
                ]
                results = await daemon.store.portal_list(item_kind="media")
                assert results["items"][0]["name"] == "photo.png"
                detail = await daemon.store.portal_item(results["items"][0]["id"])
                assert set(detail["contributors"]) == {
                    "Test Contributor",
                    "Another Contributor",
                }
                for contributor in ("Third Contributor", "third contributor"):
                    assert (
                        await client.post(
                            status, json={"sha256": digest, "contributor": contributor}
                        )
                    ).json()["found"]
                assert set(
                    (await daemon.store.portal_item(results["items"][0]["id"]))[
                        "contributors"
                    ]
                ) == {"Test Contributor", "Another Contributor", "Third Contributor"}
                assert (await daemon.inbox.status())["duplicate_files"] == 0
                async with await daemon.store.connect() as conn:
                    await conn.execute(
                        """INSERT INTO mobile_pending_contributors
                           (sha256,contributor,contributor_key)
                           VALUES (%s,'Recovered Contributor','recovered contributor')""",
                        (digest,),
                    )
                await daemon.store.initialize()
                await daemon.store.initialize()
                assert (
                    "Recovered Contributor"
                    in (await daemon.store.portal_item(results["items"][0]["id"]))[
                        "contributors"
                    ]
                )
                assert (await daemon.inbox.status())["duplicate_files"] == 0
        finally:
            await ipc_server.close()
            await daemon.shutdown()

    asyncio.run(run())
