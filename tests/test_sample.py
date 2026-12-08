import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cynthia.utils.ipc import DaemonUnavailable
from discord import app_commands
from host_support import cynthia_host, cynthia_ipc

from cynthia_sample.cog import SampleCog
from cynthia_sample.daemon import SampleDaemon


def test_command_uses_real_cynthia_host_and_ipc(cynthia_host, cynthia_ipc):
    async def run():
        daemon = SampleDaemon.__new__(SampleDaemon)
        async with cynthia_host({"bot": {"owner": "1"}}) as bot:
            async with cynthia_ipc(bot, {"SampleDaemon": daemon.operations}):
                event = SimpleNamespace(
                    client=bot,
                    user=SimpleNamespace(id=1),
                    response=SimpleNamespace(defer=AsyncMock()),
                    followup=SimpleNamespace(send=AsyncMock()),
                )
                await SampleCog.echo.callback(SampleCog(), event, "hello")
                assert event.followup.send.await_args.args == ("hello",)

    asyncio.run(run())


def interaction(request):
    return SimpleNamespace(
        client=SimpleNamespace(owner="1", dman=SimpleNamespace(request=request)),
        user=SimpleNamespace(id=1),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def test_daemon_echo_operation():
    daemon = SampleDaemon.__new__(SampleDaemon)
    assert asyncio.run(daemon.operations["echo"](text="hello")) == {"text": "hello"}


def test_cog_delegates_to_daemon():
    request = AsyncMock(return_value={"text": "hello"})
    event = interaction(request)
    asyncio.run(SampleCog.echo.callback(SampleCog(), event, "hello"))
    request.assert_awaited_once_with("SampleDaemon", "echo", timeout=5, text="hello")
    event.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
    assert event.followup.send.await_args.args == ("hello",)


def test_unavailable_daemon_is_a_user_facing_error():
    event = interaction(AsyncMock(side_effect=DaemonUnavailable("private detail")))
    with pytest.raises(app_commands.CheckFailure, match="sample daemon is unavailable"):
        asyncio.run(SampleCog.echo.callback(SampleCog(), event, "hello"))
    event.followup.send.assert_not_awaited()


def test_command_is_owner_only():
    event = interaction(AsyncMock())
    event.user.id = 2
    with pytest.raises(app_commands.CheckFailure, match="bot owner"):
        asyncio.run(SampleCog.echo.checks[0](event))
