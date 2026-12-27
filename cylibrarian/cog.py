"""Owner-only Discord interface for Canalave."""

import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import discord
from cynthia.utils.auth import is_owner
from cynthia.utils.embeds import make_embed
from cynthia.utils.ipc import IPCError
from discord import app_commands
from discord.ext import commands

from .recovery_notice import (
    NOTICE_DESCRIPTION,
    NOTICE_FOOTER,
    NOTICE_KIND,
    NOTICE_TITLE,
)
from .review import FaceReviewView, ReviewView, face_message, review_message

RECOVERY_NOTICE_TIMEOUT = 20


async def request(interaction, operation, **arguments):
    try:
        return await interaction.client.dman.request(
            "LibrarianDaemon", operation, timeout=15, **arguments
        )
    except (IPCError, TimeoutError) as error:
        raise app_commands.CheckFailure(
            "Canalave is unavailable or the request timed out; its outcome may be uncertain."
        ) from error


def provenance(interaction):
    return {
        "interaction_id": str(interaction.id),
        "user_id": str(interaction.user.id),
        "channel_id": str(interaction.channel_id) if interaction.channel_id else None,
        "guild_id": str(interaction.guild_id) if interaction.guild_id else None,
    }


async def respond(interaction, title, description):
    await interaction.followup.send(
        embed=make_embed(title, description),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


def duration(seconds):
    if seconds is None:
        return "Unavailable"
    seconds = max(0, round(seconds))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return (
        " ".join(
            f"{value}{unit}"
            for value, unit in (
                (days, "d"),
                (hours, "h"),
                (minutes, "m"),
                (seconds, "s"),
            )
            if value
        )
        or "0s"
    )


def disk_size(size):
    if size is None:
        return "Calculating or unavailable"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if size < 1024 or unit == "PiB":
            return f"{size:.1f} {unit}"
        size /= 1024


class LibrarianCog(commands.Cog):
    library = app_commands.Group(
        name="library", description="Review and manage Canalave."
    )
    ingest = app_commands.Group(name="ingest", description="Manage Canalave ingest.")
    canalave = app_commands.Group(name="canalave", description="Use Canalave.")

    def __init__(self, bot=None):
        self.bot = bot
        self.recovery_notice_lock = asyncio.Lock()

    async def cog_load(self):
        if self.bot is not None:
            self.bot.daemon_notice_handlers.register(
                NOTICE_KIND, self.deliver_recovery_notice
            )

    async def cog_unload(self):
        if self.bot is not None:
            self.bot.daemon_notice_handlers.unregister(
                NOTICE_KIND, self.deliver_recovery_notice
            )

    async def deliver_recovery_notice(self, content, alert=False):
        async with self.recovery_notice_lock:
            status = await self.bot.dman.request(
                "LibrarianDaemon", "ingest_recovery_status", timeout=10
            )
            recovery_id = content.get("recovery_id")
            if not status["required"] or status["recovery_id"] != recovery_id:
                return
            embed = make_embed(NOTICE_TITLE, NOTICE_DESCRIPTION)
            embed.set_footer(text=NOTICE_FOOTER + recovery_id)
            async with asyncio.timeout(10):
                owner = await self.bot.fetch_user(int(self.bot.owner))
                await owner.send(
                    embed=embed,
                    silent=bool(self.bot.config.silent) and not alert,
                    allowed_mentions=discord.AllowedMentions.none(),
                )

    async def clear_recovery_notices(self, bot, before):
        async with asyncio.timeout(RECOVERY_NOTICE_TIMEOUT) as deadline:
            owner = await bot.fetch_user(int(bot.owner))
            channel = await owner.create_dm()
            async for message in channel.history(limit=None, before=before):
                deadline.reschedule(
                    asyncio.get_running_loop().time() + RECOVERY_NOTICE_TIMEOUT
                )
                if message.author.id != bot.user.id:
                    continue
                for embed in message.embeds:
                    footer = embed.footer.text
                    if (
                        embed.title == NOTICE_TITLE
                        and embed.description == NOTICE_DESCRIPTION
                        and (not footer or footer.startswith(NOTICE_FOOTER))
                    ):
                        try:
                            await message.delete()
                        except discord.NotFound:
                            pass
                        break

    async def submit(self, interaction, kind, value, name, nsfw, contributor="Serena"):
        result = await request(
            interaction,
            "submit",
            kind=kind,
            value=value,
            item_name=name,
            nsfw=nsfw,
            provenance=provenance(interaction),
            contributor=contributor,
        )
        message = f"Job `{result['job_id']}` queued."
        if (
            kind == "url"
            and result.get("status", "waiting_capture") == "waiting_capture"
        ):
            message = (
                f"Job `{result['job_id']}` recorded. "
                "This URL is not supported; the page is not archived."
            )
        await respond(interaction, "Canalave", message)

    @canalave.command(name="text", description="Queue text for Canalave.")
    @is_owner()
    async def text(
        self,
        interaction: discord.Interaction,
        text: app_commands.Range[str, 1, 2000],
        nsfw: bool = False,
        contributor: app_commands.Range[str, 1, 100] = "Serena",
    ):
        await interaction.response.defer(thinking=True, ephemeral=True)
        await self.submit(
            interaction, "text", text, "Text submission", nsfw, contributor
        )

    @canalave.command(
        name="url", description="Queue a supported URL or record it for later."
    )
    @is_owner()
    async def url(
        self,
        interaction: discord.Interaction,
        url: app_commands.Range[str, 1, 2000],
        nsfw: bool = False,
        contributor: app_commands.Range[str, 1, 100] = "Serena",
    ):
        try:
            parsed = urlsplit(url)
        except ValueError as error:
            raise app_commands.CheckFailure("Provide a valid HTTP(S) URL.") from error
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
        ):
            raise app_commands.CheckFailure(
                "Provide an HTTP(S) URL without credentials."
            )
        await interaction.response.defer(thinking=True, ephemeral=True)
        await self.submit(interaction, "url", url, url, nsfw, contributor)

    @canalave.command(name="file", description="Queue a file for Canalave.")
    @is_owner()
    async def file(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        nsfw: bool = False,
        contributor: app_commands.Range[str, 1, 100] = "Serena",
    ):
        await interaction.response.defer(thinking=True, ephemeral=True)
        url = urlsplit(file.url)
        if url.scheme != "https" or url.hostname not in {
            "cdn.discordapp.com",
            "media.discordapp.net",
        }:
            raise app_commands.CheckFailure("Unsupported Discord attachment URL.")
        stage = await request(interaction, "prepare_upload")
        path = Path(stage["path"])
        try:
            timeout = aiohttp.ClientTimeout(total=600)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(file.url, allow_redirects=False) as response:
                    if response.status != 200:
                        raise ValueError("Attachment download failed")
                    size = 0
                    with path.open("wb") as target:
                        async for chunk in response.content.iter_chunked(1024 * 1024):
                            size += len(chunk)
                            if size > file.size:
                                raise ValueError(
                                    "Attachment exceeded its declared size"
                                )
                            target.write(chunk)
                        target.flush()
                        os.fsync(target.fileno())
                    if size != file.size:
                        raise ValueError("Attachment download was incomplete")
        except (
            aiohttp.ClientError,
            OSError,
            ValueError,
            asyncio.TimeoutError,
        ) as error:
            path.unlink(missing_ok=True)
            raise app_commands.CheckFailure(
                "Could not save the Discord attachment."
            ) from error
        await self.submit(
            interaction, "file", stage["token"], file.filename, nsfw, contributor
        )

    @canalave.command(name="search", description="Search Canalave.")
    @is_owner()
    async def search(
        self,
        interaction: discord.Interaction,
        query: app_commands.Range[str, 1, 200],
        include_nsfw: bool = False,
    ):
        await interaction.response.defer(thinking=True, ephemeral=True)
        result = await request(
            interaction, "search", query=query, include_nsfw=include_nsfw
        )
        lines = []
        for item in result["items"]:
            name = discord.utils.escape_markdown(item["name"].replace("\n", " "))[:200]
            state = "archived" if item["archived_at"] else "not archived"
            classification = ", NSFW" if item["classification"] == "nsfw" else ""
            lines.append(
                f"`{item['id']}` {name} ({item['kind']}, {state}{classification})"
            )
        await respond(interaction, "Canalave search", "\n".join(lines) or "No results.")

    @canalave.command(name="status", description="Show Canalave status.")
    @is_owner()
    async def status(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True, ephemeral=True)
        result = await request(interaction, "ingest_status")
        jobs = (
            ", ".join(
                f"{key}: {value}" for key, value in sorted(result["jobs"].items())
            )
            or "none"
        )
        submissions = (
            ", ".join(
                f"{key}: {value}"
                for key, value in sorted(result["submission_jobs"].items())
            )
            or "none"
        )
        lines = [
            f"State: {result['state']}",
            f"Connected desktop workers: {result.get('connected_workers', 0)}",
            f"Inbox jobs: {jobs}",
            f"Submission jobs: {submissions}",
            f"Archived files (including Trash): {result['archived_files']}",
            f"Files queued for analysis: {result['queued_files']}",
            f"Files analyzed or skipped: {result['processed_files']}",
            f"Canalave disk usage: {disk_size(result['disk_usage_bytes'])}",
            f"Active ingest time since startup: {duration(result['active_seconds'])}",
            f"Average analysis time: {duration(result['average_analysis_seconds'])}",
            f"Average local processing time this uptime: "
            f"{duration(result.get('average_ingest_uptime_seconds'))}",
            f"Analysis queue ETA: {duration(result['analysis_eta_seconds'])} "
            "(current queue only; excludes future imports)",
        ]
        remote = result.get("remote_worker_statistics")
        if remote is not None:
            lines.append(
                f"Remote analyses this uptime: {remote['files_processed']}; "
                f"average time: {duration(remote['average_seconds'])}"
            )
            for worker in remote["workers"]:
                lines.append(
                    f"Worker {worker['id'][:8]}: {worker['files_processed']} files; "
                    f"average time: {duration(worker['average_seconds'])}"
                )
        if result["recent_jobs"]:
            lines.append("Recent inbox jobs:")
            for job in result["recent_jobs"]:
                name = discord.utils.escape_markdown(
                    job["name"].replace("\n", " ")[:100]
                )
                lines.append(
                    f"`{job['id']}` {name}: {job['status']} ({job['processed']} entries)"
                )
        if result["recent_submissions"]:
            lines.append("Recent submission jobs:")
            for job in result["recent_submissions"]:
                name = discord.utils.escape_markdown(
                    job["name"].replace("\n", " ")[:100]
                )
                lines.append(f"`{job['id']}` {name}: {job['status']}")
        await respond(interaction, "Canalave status", "\n".join(lines))

    @ingest.command(name="status", description="Show ingest and analysis progress.")
    @is_owner()
    async def ingest_status(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True, ephemeral=True)
        result = await request(interaction, "ingest_status")
        jobs = (
            ", ".join(
                f"{key}: {value}" for key, value in sorted(result["jobs"].items())
            )
            or "none"
        )
        analysis = (
            ", ".join(
                f"{key}: {value}" for key, value in sorted(result["analysis"].items())
            )
            or "none"
        )
        average = result["average_seconds"]
        faces = (
            ", ".join(
                f"{key}: {value}" for key, value in sorted(result["faces"].items())
            )
            or "none"
        )
        lines = [
            f"State: {result['state']}.",
            f"Inbox jobs: {jobs}.",
            f"Files archived from inbox: {result['files_processed']}.",
            f"Analysis jobs: {analysis}.",
            f"Face review: {faces}.",
            (
                f"Average image analysis: {average:.1f} seconds."
                if average is not None
                else "No image analysis completed yet."
            ),
        ]
        if result["tags"]:
            lines.append(
                "Recent tags: "
                + ", ".join(
                    discord.utils.escape_markdown(tag) for tag in result["tags"]
                )
            )
        for job in result["recent_jobs"]:
            name = discord.utils.escape_markdown(job["name"].replace("\n", " ")[:150])
            lines.append(
                f"`{job['id']}` {name}: {job['status']} ({job['processed']} files)."
            )
            if job["error"]:
                lines.append(job["error"])
        await respond(interaction, "Canalave ingest", "\n".join(lines))

    async def change_ingest_state(self, interaction, state):
        await interaction.response.defer(thinking=True, ephemeral=True)
        await request(interaction, "ingest_state", state=state)
        await respond(interaction, "Canalave ingest", f"Ingest is {state}.")

    @ingest.command(name="pause", description="Pause ingest at a safe checkpoint.")
    @is_owner()
    async def ingest_pause(self, interaction: discord.Interaction):
        await self.change_ingest_state(interaction, "paused")

    @ingest.command(name="stop", description="Stop ingest and retain unfinished jobs.")
    @is_owner()
    async def ingest_stop(self, interaction: discord.Interaction):
        await self.change_ingest_state(interaction, "stopped")

    @ingest.command(name="resume", description="Resume retained ingest jobs.")
    @is_owner()
    async def ingest_resume(self, interaction: discord.Interaction):
        await self.change_ingest_state(interaction, "running")

    @ingest.command(name="gpu", description="Show or change GPU analysis.")
    @is_owner()
    async def ingest_gpu_enable(
        self, interaction: discord.Interaction, enabled: bool = None
    ):
        await interaction.response.defer(thinking=True, ephemeral=True)
        if enabled is None:
            result = await request(interaction, "ingest_status")
            state = result.get("gpu_enabled")
            message = (
                f"GPU analysis is {'enabled' if state else 'disabled'}."
                if isinstance(state, bool)
                else "GPU analysis state is unavailable."
            )
        else:
            result = await request(
                interaction, "ingest_gpu_enable" if enabled else "ingest_cpu_enable"
            )
            message = (
                f"{'GPU' if enabled else 'CPU'} analysis enabled."
                if result["enabled"]
                else result.get("reason", "Analysis mode could not be changed.")
            )
        await respond(interaction, "Canalave ingest", message)

    @ingest.command(
        name="mode", description="Switch ingest analysis between CPU and GPU."
    )
    @is_owner()
    async def ingest_mode(self, interaction: discord.Interaction, gpu: bool):
        await interaction.response.defer(thinking=True, ephemeral=True)
        result = await request(
            interaction, "ingest_gpu_enable" if gpu else "ingest_cpu_enable"
        )
        message = (
            f"{'GPU' if gpu else 'CPU'} analysis enabled. "
            "An interrupted analysis will retry."
            if result["enabled"]
            else result.get("reason", "Analysis mode could not be changed.")
        )
        await respond(interaction, "Canalave ingest", message)

    @ingest.command(
        name="recover",
        description="Resume after checking an interrupted ingest.",
    )
    @is_owner()
    async def ingest_recover(
        self, interaction: discord.Interaction, server_cleared: bool
    ):
        if not server_cleared:
            raise app_commands.CheckFailure(
                "Confirm that the previous Canalave model server has stopped."
            )
        await interaction.response.defer(thinking=True, ephemeral=True)
        async with self.recovery_notice_lock:
            before = datetime.now(timezone.utc)
            result = await request(interaction, "ingest_recover", server_cleared=True)
            try:
                await self.clear_recovery_notices(interaction.client, before)
                cleanup_failed = False
            except (
                aiohttp.ClientError,
                discord.DiscordException,
                TimeoutError,
                OSError,
            ):
                cleanup_failed = True
        message = (
            "Ingest recovery acknowledged."
            if result["recovered"]
            else "No recovery is pending."
        )
        if cleanup_failed:
            message += " The recovery DM could not be cleared; try this command again."
        await respond(interaction, "Canalave ingest", message)

    @ingest.command(name="retry", description="Retry a failed ingest job.")
    @is_owner()
    async def ingest_retry(self, interaction: discord.Interaction, job_id: str):
        await interaction.response.defer(thinking=True, ephemeral=True)
        result = await request(interaction, "ingest_retry", job_id=job_id)
        await respond(
            interaction,
            "Canalave ingest",
            (
                (
                    "Job awaits approval in Canalave."
                    if result.get("approval_required")
                    else "Job queued."
                )
                if result["found"]
                else "Failed job not found."
            ),
        )

    @library.command(name="review", description="Review suggestions with previews.")
    @is_owner()
    async def review(
        self, interaction: discord.Interaction, include_nsfw: bool = False
    ):
        if interaction.guild_id is not None:
            raise app_commands.CheckFailure("Use Canalave review in a direct message.")
        await interaction.response.defer(thinking=True)
        item = await request(
            interaction,
            "review_item",
            item_id=None,
            excluded=[],
            include_nsfw=include_nsfw,
        )
        if not item["found"]:
            await interaction.followup.send(
                embed=make_embed("Canalave review", "No items awaiting review."),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        embed, attachments = review_message(item)
        await interaction.followup.send(
            embed=embed,
            files=attachments,
            view=ReviewView(request, item, include_nsfw),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @library.command(name="faces", description="Review and name detected faces.")
    @is_owner()
    async def faces(
        self,
        interaction: discord.Interaction,
        include_nsfw: bool = False,
        include_assigned: bool = False,
    ):
        if interaction.guild_id is not None:
            raise app_commands.CheckFailure(
                "Use Canalave face review in a direct message."
            )
        await interaction.response.defer(thinking=True)
        item = await request(
            interaction,
            "face_review_item",
            excluded=[],
            include_nsfw=include_nsfw,
            include_assigned=include_assigned,
        )
        if not item["found"]:
            await interaction.followup.send(
                embed=make_embed("Face review", "No faces awaiting review."),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        embed, attachments = face_message(item)
        await interaction.followup.send(
            embed=embed,
            files=attachments,
            view=FaceReviewView(request, item, include_nsfw, include_assigned),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @library.command(name="similar", description="Find possibly similar photos.")
    @is_owner()
    async def similar(
        self, interaction: discord.Interaction, item_id: str, include_nsfw: bool = False
    ):
        await interaction.response.defer(thinking=True, ephemeral=True)
        result = await request(
            interaction, "similar", item_id=item_id, include_nsfw=include_nsfw
        )
        if not result["found"]:
            await respond(
                interaction, "Similar photos", "Photo not found or not analyzed."
            )
            return
        lines = []
        for item in result["items"]:
            name = discord.utils.escape_markdown(item["name"].replace("\n", " ")[:150])
            timing = ", close capture time" if item["near_time"] else ""
            lines.append(
                f"`{item['id']}` {name} (hash distance {item['distance']}{timing})"
            )
        await respond(
            interaction,
            "Possible similar photos",
            "\n".join(lines)
            or "No matches found. Results are suggestions, not confirmed groups.",
        )

    @library.command(name="resolve", description="Accept or reject a suggested tag.")
    @is_owner()
    async def resolve(
        self, interaction: discord.Interaction, review_id: int, accept: bool
    ):
        await interaction.response.defer(thinking=True, ephemeral=True)
        result = await request(
            interaction, "resolve_tag", review_id=review_id, accept=accept
        )
        await respond(
            interaction,
            "Canalave review",
            "Decision saved." if result["found"] else "Pending tag review not found.",
        )

    @library.command(name="classify", description="Set an item's NSFW classification.")
    @is_owner()
    async def classify(
        self, interaction: discord.Interaction, item_id: str, nsfw: bool
    ):
        await interaction.response.defer(thinking=True, ephemeral=True)
        result = await request(interaction, "classify", item_id=item_id, nsfw=nsfw)
        await respond(
            interaction,
            "Canalave classification",
            "Decision saved." if result["found"] else "Item not found.",
        )

    @library.command(
        name="tags", description="Inspect an item's tags and analysis status."
    )
    @is_owner()
    async def tags(
        self, interaction: discord.Interaction, item_id: str, include_nsfw: bool = False
    ):
        await interaction.response.defer(thinking=True, ephemeral=True)
        result = await request(
            interaction, "item_tags", item_id=item_id, include_nsfw=include_nsfw
        )
        if not result["found"]:
            await respond(interaction, "Canalave tags", "Item not found.")
            return
        lines = [f"Analysis: {result['status'] or 'not queued'}."]
        if result["error"]:
            lines.append(result["error"])
        for tag in result["tags"][:20]:
            name = discord.utils.escape_markdown(tag["name"])
            source = discord.utils.escape_markdown(tag["source"])
            lines.append(f"**{name}** ({source})")
        await respond(interaction, "Canalave tags", "\n".join(lines))


async def setup(bot):
    await bot.add_cog(LibrarianCog(bot))
