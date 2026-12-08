import discord
from cynthia.utils.auth import is_owner
from cynthia.utils.ipc import IPCError
from discord import app_commands
from discord.ext import commands


class SampleCog(commands.Cog):
    @app_commands.command(
        name="sample_echo", description="Echo a message through the sample daemon."
    )
    @is_owner()
    async def echo(
        self, interaction: discord.Interaction, text: app_commands.Range[str, 1, 2000]
    ):
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            result = await interaction.client.dman.request(
                "SampleDaemon", "echo", timeout=5, text=text
            )
        except (IPCError, TimeoutError) as error:
            raise app_commands.CheckFailure(
                "The sample daemon is unavailable. Try again later."
            ) from error
        await interaction.followup.send(
            result["text"],
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot):
    await bot.add_cog(SampleCog())
