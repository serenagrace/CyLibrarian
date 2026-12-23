"""Owner-only interactive review of Canalave suggestions."""

import io
from functools import partial

import discord
from cynthia.utils.embeds import make_embed

from .tagger import normalize_tag


def safe_text(value, limit):
    return discord.utils.escape_markdown(value[:limit])


def review_message(item):
    title = safe_text(item["name"].replace("\n", " "), 200)
    lines = [f"Item `{item['item_id']}`"]
    if item["classification"] == "nsfw":
        lines.append("Marked NSFW.")
    if item["excerpt"] is not None:
        lines.append(f"**Excerpt:** {safe_text(item['excerpt'], 500)}")
    elif item["preview"] is None:
        lines.append("No preview available.")
    if item["tags"]:
        tags = ", ".join(safe_text(tag, 64) for tag in item["tags"])
        lines.append(f"**Current tags:** {tags[:1200]}")
    if item["suggestions"]:
        lines.append(
            "Suggested tags are already searchable. Apply tags to keep them; "
            "Next rejects the remaining displayed suggestions."
        )
    if item.get("tag_conflicts"):
        lines.append("Resolve ambiguous tag spellings in the web portal review.")
    if item["safety_pending"]:
        lines.append("NSFW classification needs your decision.")
    embed = make_embed(title or "Canalave review", "\n".join(lines))
    attachments = []
    if item["preview"] is not None:
        attachments.append(
            discord.File(
                io.BytesIO(item["preview"]), filename="preview.jpg", spoiler=True
            )
        )
    return embed, attachments


async def owner_check(interaction):
    if interaction.guild_id is None and str(interaction.user.id) == str(
        interaction.client.owner
    ):
        return True
    await interaction.response.send_message(
        "Only the bot owner can use this review in a direct message.", ephemeral=True
    )
    return False


class AddTagModal(discord.ui.Modal, title="Add tags"):
    tag = discord.ui.TextInput(
        label="Tags, separated by commas", min_length=1, max_length=1024
    )

    def __init__(self, view):
        super().__init__(timeout=600)
        self.review_view = view

    async def interaction_check(self, interaction):
        return await owner_check(interaction)

    async def on_submit(self, interaction):
        name = str(self.tag.value)
        tags = [normalize_tag(part) for part in name.split(",") if part.strip()]
        if not tags or any(
            not 1 <= len(tag) <= 1024 or not tag.isprintable() for tag in tags
        ):
            await interaction.response.send_message(
                "Enter valid tags separated by commas.", ephemeral=True
            )
            return
        await interaction.response.defer()
        result = await self.review_view.request(
            interaction,
            "review_add_tag",
            item_id=self.review_view.item["item_id"],
            tag_name=name,
            include_nsfw=self.review_view.include_nsfw,
        )
        await self.review_view.show_current(interaction)
        if result.get("blocked") or result.get("ambiguous"):
            await interaction.followup.send(
                "Some tags are blocked or need spelling resolution in the web portal.",
                ephemeral=True,
            )

    async def on_error(self, interaction, error):
        await send_error(interaction)


async def send_error(interaction):
    if interaction.response.is_done():
        await interaction.followup.send("Review could not be updated.", ephemeral=True)
    else:
        await interaction.response.send_message(
            "Review could not be updated.", ephemeral=True
        )


class ReviewView(discord.ui.View):
    def __init__(self, request, item, include_nsfw, seen=()):
        super().__init__(timeout=600)
        self.request = request
        self.item = item
        self.include_nsfw = include_nsfw
        self.seen = list(seen)
        for index, suggestion in enumerate(item["suggestions"]):
            button = discord.ui.Button(
                label=f"Apply: {suggestion['suggestion'][:50]}",
                style=discord.ButtonStyle.secondary,
                row=index // 5,
            )
            button.callback = partial(self.apply_tag, suggestion["id"])
            self.add_item(button)
        self.add_control("Add tag", self.open_tag, discord.ButtonStyle.primary)
        self.add_control("Next", self.next_item, discord.ButtonStyle.success)
        self.add_control("Skip", self.skip_item, discord.ButtonStyle.secondary)
        if item["safety_pending"]:
            self.add_control(
                "NSFW", partial(self.set_safety, True), discord.ButtonStyle.danger
            )
            self.add_control(
                "Not NSFW",
                partial(self.set_safety, False),
                discord.ButtonStyle.secondary,
            )

    def add_control(self, label, callback, style):
        button = discord.ui.Button(label=label, style=style, row=4)
        button.callback = callback
        self.add_item(button)

    async def interaction_check(self, interaction):
        return await owner_check(interaction)

    async def on_error(self, interaction, error, item):
        await send_error(interaction)

    async def show(self, interaction, item):
        embed, attachments = review_message(item)
        view = ReviewView(self.request, item, self.include_nsfw, self.seen)
        await interaction.edit_original_response(
            embed=embed,
            attachments=attachments,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.stop()

    async def show_current(self, interaction):
        item = await self.request(
            interaction,
            "review_item",
            item_id=self.item["item_id"],
            excluded=[],
            include_nsfw=self.include_nsfw,
        )
        if item["found"]:
            await self.show(interaction, item)
        else:
            await self.show_next(interaction)

    async def show_next(self, interaction):
        seen = self.seen + [self.item["item_id"]]
        item = await self.request(
            interaction,
            "review_item",
            item_id=None,
            excluded=seen,
            include_nsfw=self.include_nsfw,
        )
        if item["found"]:
            self.seen = seen
            await self.show(interaction, item)
        else:
            await interaction.edit_original_response(
                embed=make_embed(
                    "Canalave review",
                    "No more items in this session. Run `/library review` to revisit skipped or unresolved items.",
                ),
                attachments=[],
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self.stop()

    async def apply_tag(self, review_id, interaction):
        await interaction.response.defer()
        await self.request(
            interaction,
            "review_accept",
            item_id=self.item["item_id"],
            review_id=review_id,
            include_nsfw=self.include_nsfw,
        )
        await self.show_current(interaction)

    async def open_tag(self, interaction):
        await interaction.response.send_modal(AddTagModal(self))

    async def next_item(self, interaction):
        await interaction.response.defer()
        result = await self.request(
            interaction,
            "review_finish",
            item_id=self.item["item_id"],
            review_ids=[entry["id"] for entry in self.item["suggestions"]],
            include_nsfw=self.include_nsfw,
        )
        if result["found"] and result["remaining_tags"]:
            await self.show_current(interaction)
        else:
            await self.show_next(interaction)

    async def skip_item(self, interaction):
        await interaction.response.defer()
        await self.show_next(interaction)

    async def set_safety(self, nsfw, interaction):
        await interaction.response.defer()
        await self.request(
            interaction,
            "review_classify",
            item_id=self.item["item_id"],
            nsfw=nsfw,
            include_nsfw=self.include_nsfw,
        )
        await self.show_current(interaction)


def face_message(item):
    lines = [f"Item `{item['item_id']}`", f"Assignment: {item['status']}."]
    if item["suggested"]:
        lines.append(f"Suggested name: {safe_text(item['suggested'], 64)}")
    if item["preview"] is None:
        lines.append("No face preview available.")
    attachments = []
    if item["preview"] is not None:
        attachments.append(
            discord.File(io.BytesIO(item["preview"]), filename="face.jpg", spoiler=True)
        )
    return (
        make_embed(safe_text(item["name"].replace("\n", " "), 200), "\n".join(lines)),
        attachments,
    )


class FaceNameModal(discord.ui.Modal, title="Name this face"):
    name = discord.ui.TextInput(label="Name", min_length=1, max_length=64)

    def __init__(self, view):
        super().__init__(timeout=600)
        self.review_view = view

    async def interaction_check(self, interaction):
        return await owner_check(interaction)

    async def on_submit(self, interaction):
        name = " ".join(str(self.name.value).split())
        if not name or not name.isprintable():
            await interaction.response.send_message(
                "Enter a valid name.", ephemeral=True
            )
            return
        await interaction.response.defer()
        await self.review_view.assign(interaction, name)

    async def on_error(self, interaction, error):
        await send_error(interaction)


class FaceReviewView(discord.ui.View):
    def __init__(self, request, item, include_nsfw, include_assigned, seen=()):
        super().__init__(timeout=600)
        self.request = request
        self.item = item
        self.include_nsfw = include_nsfw
        self.include_assigned = include_assigned
        self.seen = list(seen)
        if item["suggested"]:
            button = discord.ui.Button(
                label="Confirm suggestion", style=discord.ButtonStyle.success
            )
            button.callback = self.confirm
            self.add_item(button)

    async def interaction_check(self, interaction):
        return await owner_check(interaction)

    async def on_error(self, interaction, error, item):
        await send_error(interaction)

    async def assign(self, interaction, name):
        result = await self.request(
            interaction,
            "face_assign",
            face_id=self.item["face_id"],
            person_name=name,
            include_nsfw=self.include_nsfw,
        )
        if not result["found"]:
            await interaction.followup.send(
                "Face is no longer available.", ephemeral=True
            )
        await self.show_next(interaction)

    async def confirm(self, interaction):
        await interaction.response.defer()
        await self.assign(interaction, self.item["suggested"])

    @discord.ui.button(label="Name or correct", style=discord.ButtonStyle.primary)
    async def name_face(self, interaction, button):
        await interaction.response.send_modal(FaceNameModal(self))

    @discord.ui.button(label="Skip", style=discord.ButtonStyle.secondary)
    async def skip(self, interaction, button):
        await interaction.response.defer()
        await self.show_next(interaction)

    async def show_next(self, interaction):
        seen = self.seen + [self.item["face_id"]]
        item = await self.request(
            interaction,
            "face_review_item",
            excluded=seen,
            include_nsfw=self.include_nsfw,
            include_assigned=self.include_assigned,
        )
        if item["found"]:
            embed, attachments = face_message(item)
            view = FaceReviewView(
                self.request, item, self.include_nsfw, self.include_assigned, seen
            )
            await interaction.edit_original_response(
                embed=embed,
                attachments=attachments,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.edit_original_response(
                embed=make_embed("Face review", "No more faces in this session."),
                attachments=[],
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        self.stop()
