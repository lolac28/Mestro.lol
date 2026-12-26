"""Run bot.py with timeout actions gated by moderator confirmation buttons.

The repository's main bot module is kept intact; this launcher applies narrowly
scoped source updates before executing it so deployments using the Procfile always
require an explicit Yes/No approval for every timeout path.
"""

from pathlib import Path
import re


BOT_PATH = Path(__file__).with_name("bot.py")
source = BOT_PATH.read_text(encoding="utf-8")

confirmation_code = r'''# Timeout actions always require an explicit moderator decision.
class TimeoutConfirmationView(discord.ui.View):
    def __init__(self, member, minutes, reason):
        super().__init__(timeout=120)
        self.member = member
        self.minutes = minutes
        self.reason = reason
        self.message = None

    async def interaction_check(self, interaction):
        if not is_authorized_interaction(interaction):
            await interaction.response.send_message(
                "Only an authorized moderator can decide this timeout.", ephemeral=True
            )
            return False
        return True

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(content="⌛ Timeout request expired; no timeout was applied.", view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Yes, timeout", style=discord.ButtonStyle.danger)
    async def approve(self, interaction, button):
        try:
            await self.member.timeout(
                datetime.timedelta(minutes=self.minutes), reason=self.reason
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "I don't have permission to timeout that member.", ephemeral=True
            )
            return
        except discord.HTTPException as error:
            await interaction.response.send_message(
                f"The timeout failed: {error}", ephemeral=True
            )
            return

        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content=f"✅ {self.member.mention} was timed out for {self.minutes} minutes. Reason: {self.reason}",
            embed=None,
            view=self,
        )
        log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
        if log_channel:
            await log_channel.send(
                f"Timeout Log: {self.member.mention} was timed out for {self.minutes} minutes by "
                f"{interaction.user.mention}. Reason: {self.reason}"
            )

    @discord.ui.button(label="No, cancel", style=discord.ButtonStyle.secondary)
    async def reject(self, interaction, button):
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content="❌ Timeout cancelled; no timeout was applied.", embed=None, view=self
        )


async def request_timeout_confirmation(member, minutes, reason, *, channel=None, ctx=None,
                                        interaction=None, source=None):
    if minutes <= 0:
        text = "Timeout duration must be positive."
        if interaction:
            await interaction.response.send_message(text, ephemeral=True)
        else:
            await (ctx.send(text) if ctx else channel.send(text))
        return

    if ctx:
        requested_by = f"{ctx.author.mention}"
    elif interaction:
        requested_by = f"{interaction.user.mention}"
    else:
        requested_by = "Automatic moderation"

    embed = discord.Embed(
        title="Confirm timeout?",
        description=(
            f"**Member:** {member.mention} ({member})\n"
            f"**Duration:** {minutes} minute(s)\n"
            f"**Reason:** {reason}\n\n"
            f"**Requested by:** {requested_by}"
            + (f"\n**Flag:** {source}" if source else "")
        ),
        color=discord.Color.orange(),
    )
    view = TimeoutConfirmationView(member, minutes, reason)
    if interaction:
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        view.message = await interaction.original_response()
    else:
        view.message = await (ctx.send(embed=embed, view=view) if ctx else channel.send(embed=embed, view=view))


'''
marker = "# Prefix Commands\n"
if source.count(marker) != 1:
    raise RuntimeError("Could not find the expected insertion point in bot.py")
source = source.replace(marker, confirmation_code + marker, 1)

prefix_timeout = '''@bot.command(name="timeout")
@has_mod_permissions()
async def prefix_timeout(ctx, member: discord.Member, minutes: int, *, reason: str = "No reason provided"):
    # Discord hard limit is 28 days (40320 minutes). Clamp huge values so the command never errors.
    MAX_TIMEOUT_MINUTES = 28 * 24 * 60  # 40320
    original = minutes
    if minutes > MAX_TIMEOUT_MINUTES:
        minutes = MAX_TIMEOUT_MINUTES
        await ctx.send(f"Discord max timeout is 28 days. Clamping {original} minutes → {minutes} minutes.")
    elif minutes < 0:
        await ctx.send("Timeout duration must be positive.")
        return
    await member.timeout(datetime.timedelta(minutes=minutes), reason=reason)
    await ctx.send(f"Timed out {member} for {minutes} minutes.")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Timeout Log: {member.mention} was timed out for {minutes} minutes by {ctx.author.mention}. Reason: {reason}")
'''
prefix_timeout_new = '''@bot.command(name="timeout")
@has_mod_permissions()
async def prefix_timeout(ctx, member: discord.Member, minutes: int, *, reason: str = "No reason provided"):
    MAX_TIMEOUT_MINUTES = 28 * 24 * 60
    if minutes <= 0:
        await ctx.send("Timeout duration must be positive.")
        return
    minutes = min(minutes, MAX_TIMEOUT_MINUTES)
    await request_timeout_confirmation(member, minutes, reason, ctx=ctx)
'''
if source.count(prefix_timeout) != 1:
    raise RuntimeError("Could not find the expected prefix timeout command in bot.py")
source = source.replace(prefix_timeout, prefix_timeout_new, 1)

slash_pattern = re.compile(
    r'@bot\.tree\.command\(name="timeout", description="Timeout a user"\)\n'
    r'async def slash_timeout\(.*?\n(?=@bot\.tree\.command\(name="untimeout")',
    re.DOTALL,
)
slash_timeout_new = '''@bot.tree.command(name="timeout", description="Request a timeout (requires confirmation)")
async def slash_timeout(interaction: discord.Interaction, member: discord.Member, minutes: int, reason: str = "No reason provided"):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    if minutes <= 0:
        await interaction.response.send_message("Timeout duration must be positive.", ephemeral=True)
        return
    minutes = min(minutes, 28 * 24 * 60)
    await request_timeout_confirmation(member, minutes, reason, interaction=interaction)

'''
source, slash_count = slash_pattern.subn(slash_timeout_new, source, count=1)
if slash_count != 1:
    raise RuntimeError("Could not find the expected slash timeout command in bot.py")

# Automatic moderation already asks the owner before timing anyone out (see
# ask_timeout in bot.py), so only the manual commands are patched here.

namespace = {"__name__": "__main__", "__file__": str(BOT_PATH)}
exec(compile(source, str(BOT_PATH), "exec"), namespace)
