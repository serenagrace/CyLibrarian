"""Offline Cynthia host and IPC fixtures for plugin integration tests."""

import json
import tomllib
from argparse import Namespace
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from cynthia.bot.bot import Bot
from cynthia.context.context import Context
from cynthia.daemons.dman import DMan
from cynthia.plugins import Plugin, PluginManager, read_manifest
from cynthia.utils.ipc import Client, Server


@pytest.fixture
def cynthia_host(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    with (root / "pyproject.toml").open("rb") as file:
        name = tomllib.load(file)["tool"]["cynthia"]["plugin"]["name"]
    plugins = PluginManager()
    plugins.active[name] = read_manifest(root, Plugin(name, ""))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DRIVE_PATH", raising=False)
    monkeypatch.setattr("cynthia.context.context.get_app_info", lambda: {})
    (tmp_path / ".env").write_text("")
    (tmp_path / "perms.yaml").write_text("{}")

    @asynccontextmanager
    async def create(config=None):
        config_path = tmp_path / "config.yaml"
        config_path.write_text(json.dumps(config or {}))
        context = Context(
            Namespace(
                config=str(config_path), perms=str(tmp_path / "perms.yaml"), hunt=None
            ),
            plugins=plugins,
        )
        bot = Bot(context, test_mode=True, test_guild_id=123)
        try:
            yield bot
        finally:
            await bot.close()

    return create


@pytest.fixture
def cynthia_ipc(tmp_path):
    @asynccontextmanager
    async def connect(bot, operations, *, state=None, running=None):
        endpoints = {name: str(tmp_path / f"{name}.sock") for name in operations}
        servers = [
            Server(endpoints[name], handlers) for name, handlers in operations.items()
        ]
        manager = DMan.__new__(DMan)
        manager._client = Client(endpoints, backoff=0)
        manager.uns = state or SimpleNamespace()
        manager._DMan__running_daemons = running or {}
        previous = bot.dman
        try:
            for server in servers:
                await server.start()
            bot.dman = manager
            yield manager
        finally:
            bot.dman = previous
            for server in servers:
                await server.close()

    return connect
