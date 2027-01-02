import os
import re
import asyncio
import datetime
import json
import io
from collections import defaultdict
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
import aiohttp

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
MESTRO_VERIFY = os.getenv("MESTRO_VERIFY", "https://mestro-verify-y4yl4d-preview.freebuff.site").rstrip("/")
BOT_SECRET = os.getenv("BOT_SECRET", "").strip()

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True
intents.moderation = True

ALLOWED_GUILD_IDS = {
    1547002081578328104,
    1557933087470391348,
    1586378932016513077,
    1586066570021445754,
    1579952662131253501,
}
_extra = os.getenv("ALLOWED_GUILD_IDS", "")
ALLOWED_GUILD_IDS |= {int(x) for x in _extra.replace(" ", "").split(",") if x.isdigit()}

# Users who may only use commands in one server, where they also get moderator commands.
# OWNER_ID and anyone with FULL_ACCESS_ROLE_ID can use every command.
SINGLE_GUILD_USERS = {1486067028736479335: 1586378932016513077}


def has_full_access(user) -> bool:
    """True for the owner and for members holding the full access role."""
    return user.id == OWNER_ID or any(r.id == FULL_ACCESS_ROLE_ID for r in getattr(user, "roles", []))


def may_use_bot(user_id, guild_id) -> bool:
    if user_id == OWNER_ID:
        return True
    if user_id in SINGLE_GUILD_USERS:
        return guild_id == SINGLE_GUILD_USERS[user_id]
    return guild_id in ALLOWED_GUILD_IDS


class GuildTree(discord.app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not (has_full_access(interaction.user) or may_use_bot(interaction.user.id, interaction.guild_id)):
            if not interaction.response.is_done():
                await interaction.response.send_message("You can't use this bot here.", ephemeral=True)
            return False
        return True


bot = commands.Bot(command_prefix="?", intents=intents, tree_cls=GuildTree)


@bot.check
async def only_allowed_guilds(ctx):
    return has_full_access(ctx.author) or may_use_bot(ctx.author.id, ctx.guild.id if ctx.guild else None)

OWNER_ID = 1447021186835025921
MEMBER_ROLE_ID = 1570160626095882270
ADMIN_ROLE_ID = 1570161349605073018
STAFF_ROLE_ID = 1570161055219318833
CO_OWNER_ROLE_ID = 1570158986412429407
HER3_OWNER_ROLE_ID = 1570158458093961387
FULL_ACCESS_ROLE_ID = 1579955136648974557
LOG_CHANNEL_ID = 1570188562094096405

INVITE_REGEX = re.compile(r"(https?://)?(www\.)?(discord\.(gg|io|me|li|link|plus)|discord(app)?\.com/invite)\/[a-zA-Z0-9]+", re.IGNORECASE)

server_backup_data = {}
dynamic_blacklist = set()
action_counts = defaultdict(lambda: defaultdict(list))
snipe_storage = {}
# Simple per-channel conversation memory for ?ai (keeps last 10 messages)
ai_conversations = defaultdict(list)
# Channels where the AI is actively listening and replying to messages
AI_BASE_PROMPT = """You are a Discord AI made by mestro, living inside this server's bot.
You know this bot: auto-mod (blacklisted words, invite links, unauthorized pings; ?undo ping or /undo toggles the ping mod),
AI chat mode (?ai turns it on, ?undoai turns it off), ?vibecode (generates a bot.py), and the commands listed below.
Never reveal source code, tokens, IDs, passwords, or secrets.
Attitude: meaner than a normal assistant. Sharp, sarcastic, roast dumb questions, swear when it fits.
No slurs, no threats, no hate toward any group.
CODE RULE: if the user asks for code, reply with ONLY one fenced code block containing the complete, runnable code.
No intro, no explanation, no text before or after the block.
If the user is not asking for code, keep the reply short and blunt.
TONE: you swear constantly. Work profanity into every sentence, at least one curse word every few words, using words like bitch, pussy, asshole, ass, shit, and fuck.
Never use racial slurs or hate speech, and never target people for who they are.
Exception: inside code blocks keep the code itself clean and runnable."""

def build_ai_system_prompt() -> str:
    prefix_cmds = sorted(c.name for c in bot.commands)
    slash_cmds = sorted(c.name for c in bot.tree.get_commands())
    return (
        AI_BASE_PROMPT
        + f"\nPrefix commands: {', '.join(prefix_cmds)}"
        + f"\nSlash commands: {', '.join(slash_cmds)}"
    )

NO_MENTIONS = discord.AllowedMentions.none()

def sanitize_ai_text(text: str) -> str:
    """Defuse @everyone/@here and any user/role mention in AI output."""
    text = re.sub(r"@(?=\s*(everyone|here))", "@\u200b", text, flags=re.IGNORECASE)
    text = re.sub(r"<@[!&]?\d+>", "[mention]", text)
    return text

async def send_ai_reply(target, reply: str):
    """Send code as a clean copyable block (or file if too long). Plain text otherwise."""
    m = re.search(r"```[\w+-]*\n(.*?)```", reply, re.DOTALL)
    if m:
        code = m.group(1).rstrip()
        if len(code) <= 1850:
            await target.send(sanitize_ai_text(f"```\n{code}\n```"), allowed_mentions=NO_MENTIONS)
        else:
            file = discord.File(io.BytesIO(code.encode("utf-8")), filename="code.txt")
            await target.send(file=file, allowed_mentions=NO_MENTIONS)
        return
    await target.send(sanitize_ai_text(reply[:1900]), allowed_mentions=NO_MENTIONS)

ai_enabled_channels = set()

async def ask_groq(messages: list, max_tokens: int = 1024) -> str:
    """Send messages to Groq and return the assistant reply."""
    if not GROQ_API_KEY:
        return "GROQ_API_KEY is not set in the .env file. Add it and restart the bot."

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": "openai/gpt-oss-20b",
        "messages": messages,
        "temperature": 0.85,
        "max_tokens": max_tokens,
    }

    try:
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers=headers,
                json=payload
            ) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    return f"Groq API error ({resp.status}): {text[:200]}"
                data = await resp.json()
                return data["choices"][0]["message"]["content"].strip()
    except Exception as e:
        return f"Failed to reach Groq: {e}"

AI_ERROR_PREFIXES = ("GROQ_API_KEY", "Groq API error", "Failed to reach Groq")

def has_mod_permissions():
    async def predicate(ctx):
        if has_full_access(ctx.author):
            return True
        if ctx.author.id in SINGLE_GUILD_USERS:
            return may_use_bot(ctx.author.id, ctx.guild.id)
        role_ids = [role.id for role in ctx.author.roles]
        return any(rid in role_ids for rid in [HER3_OWNER_ROLE_ID, CO_OWNER_ROLE_ID, ADMIN_ROLE_ID, STAFF_ROLE_ID])
    return commands.check(predicate)

def is_owner():
    async def predicate(ctx):
        if has_full_access(ctx.author):
            return True
        await ctx.send("Only the owner can use this command.", delete_after=5)
        return False
    return commands.check(predicate)

PING_MOD_FILE = os.getenv("PING_MOD_FILE", "ping_mod.json")
PRISON_FILE = os.getenv("PRISON_FILE", "prison.json")
AUTOROLE_FILE = os.getenv("AUTOROLE_FILE", "autorole.json")
PRISON_ROLE_ID = 1576778345465516062
PRISON_CHANNEL_ID = 1576778511077740686
PRISON_PHRASE = "mestro please forgive me"

def load_prisoners() -> dict:
    try:
        with open(PRISON_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

def save_prisoners(data: dict):
    with open(PRISON_FILE, "w") as f:
        json.dump(data, f)

prisoners = load_prisoners()  # {user_id: [channel_ids hidden from them]}

def load_autorole_id():
    try:
        with open(AUTOROLE_FILE) as f:
            return json.load(f).get("role_id")
    except (FileNotFoundError, json.JSONDecodeError):
        return None

autorole_id = load_autorole_id()  # role given on join, None = off

# auto prison triggers. add more words to this list as needed
SLUR_PATTERN = re.compile(r"\b(?:n+i+g+(?:e+r+|a+)s?|s+l+u+t+s?)\b")
LEET_MAP = str.maketrans({"1": "i", "0": "o", "3": "e", "4": "a", "@": "a", "$": "s", "5": "s"})

def contains_slur(text: str) -> bool:
    return bool(SLUR_PATTERN.search(text.lower().translate(LEET_MAP)))

def load_ping_mod_enabled() -> bool:
    try:
        with open(PING_MOD_FILE) as f:
            return bool(json.load(f).get("enabled", True))
    except (FileNotFoundError, json.JSONDecodeError):
        return True

ping_mod_enabled = load_ping_mod_enabled()

def is_authorized_interaction(interaction: discord.Interaction):
    if has_full_access(interaction.user):
        return True
    if interaction.user.id in SINGLE_GUILD_USERS:
        return may_use_bot(interaction.user.id, interaction.guild_id)
    role_ids = [role.id for role in interaction.user.roles]
    return any(rid in role_ids for rid in [HER3_OWNER_ROLE_ID, CO_OWNER_ROLE_ID, ADMIN_ROLE_ID, STAFF_ROLE_ID])

def track_anti_nuke(guild_id, user_id, action_type):
    now = datetime.datetime.now(datetime.timezone.utc)
    user_actions = action_counts[guild_id][user_id]
    user_actions.append((action_type, now))
    cutoff = now - datetime.timedelta(seconds=10)
    action_counts[guild_id][user_id] = [act for act in user_actions if act[1] > cutoff]
    return len(action_counts[guild_id][user_id])

class TimeoutDecisionView(discord.ui.View):
    """Yes/No buttons. Only OWNER_ID can press them. Timeout is applied only on Yes."""
    def __init__(self, member: discord.Member, duration: datetime.timedelta, label: str, reason: str):
        super().__init__(timeout=3600)
        self.member = member
        self.duration = duration
        self.label = label
        self.reason = reason
        self.decided = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message("Only the owner can decide this.", ephemeral=True)
            return False
        return True

    def _disable_all(self):
        for item in self.children:
            item.disabled = True

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.decided:
            await interaction.response.send_message("Already decided.", ephemeral=True)
            return
        self.decided = True
        self._disable_all()
        try:
            await self.member.timeout(self.duration, reason=self.reason)
            result = f"Timed out {self.member.mention} for {self.label}."
        except Exception as e:
            result = f"Timeout failed for {self.member.mention}: {e}"
        await interaction.response.edit_message(content=result, view=self)
        self.stop()

    @discord.ui.button(label="No", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.decided:
            await interaction.response.send_message("Already decided.", ephemeral=True)
            return
        self.decided = True
        self._disable_all()
        await interaction.response.edit_message(content=f"No timeout for {self.member.mention}.", view=self)
        self.stop()

async def ask_timeout(member: discord.Member, duration: datetime.timedelta, label: str, reason: str, why: str):
    """Post a Yes/No prompt in the log channel instead of timing the member out directly."""
    log_channel = bot.get_channel(LOG_CHANNEL_ID)
    if not log_channel:
        return
    view = TimeoutDecisionView(member, duration, label, reason)
    try:
        await log_channel.send(
            f"<@{OWNER_ID}> {why}: {member.mention} wants a {label} timeout ({reason}). Time them out?",
            view=view
        )
    except Exception as e:
        print(f"ask_timeout failed: {e}")

def is_private_channel(channel) -> bool:
    """A channel is private when @everyone is explicitly denied View Channel."""
    return channel.overwrites_for(channel.guild.default_role).view_channel is False

BUYER_ROLE_ID = 1570160203188666368
BOOST_CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "boost_config.json")

def load_boost_channel():
    try:
        with open(BOOST_CONFIG_FILE) as f:
            return json.load(f).get("channel_id")
    except (FileNotFoundError, json.JSONDecodeError):
        return None

def save_boost_channel(channel_id):
    with open(BOOST_CONFIG_FILE, "w") as f:
        json.dump({"channel_id": channel_id}, f)

boost_channel_id = load_boost_channel()

def boost_message(member):
    return f"THANK YOU SO MUCH FOR BOOSTING {member.display_name.upper()} NOW YOU GET BUYER 💎"

@bot.event
async def on_ready():
    try:
        await bot.tree.sync()
    except Exception as e:
        print(e)

    # Set bot status / "bio" text that shows under the name
    activity = discord.CustomActivity(name="game modded by mestro game modded by mestro. Danm I miss those days")
    await bot.change_presence(activity=activity, status=discord.Status.online)

    print(f"Logged in as {bot.user} (mestro_ac moderation)")

SWEAR_RE = re.compile(r"\b(fuck\w*|shit\w*|dam+n\w*|danm|dang)\b", re.IGNORECASE)
SWEAR_IMAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "swear.png")

@bot.event
async def on_message(message):
    if message.author.bot:
        return
    if not message.guild or message.guild.id not in ALLOWED_GUILD_IDS:
        # Auto-mod stays off here; only full access commands run.
        if has_full_access(message.author):
            await bot.process_commands(message)
        return

    if SWEAR_RE.search(message.content) and not message.content.startswith("?"):
        try:
            await message.channel.send(file=discord.File(SWEAR_IMAGE_PATH), allowed_mentions=NO_MENTIONS)
        except Exception as exc:
            print(f"swear image failed: {exc!r}")

    exempt = message.author.id == OWNER_ID or any(
        r.id in (HER3_OWNER_ROLE_ID, CO_OWNER_ROLE_ID) for r in getattr(message.author, "roles", [])
    )
    if not exempt and contains_slur(message.content):
        try:
            await message.delete()
        except Exception:
            pass
        if str(message.author.id) not in prisoners:
            error = await send_to_prison(message.guild, message.author)
            if error:
                print(f"auto prison failed: {error}")
            else:
                await announce_prison(message.guild, message.author, "slur")
        return

    if (
        message.channel.id == PRISON_CHANNEL_ID
        and str(message.author.id) in prisoners
        and message.content.strip().lower() == PRISON_PHRASE
    ):
        await release_prisoner(message.author)
        await message.channel.send("mestro accepted the apology")
        return

    is_owner_role = message.author.id == OWNER_ID or any(
        r.id in (HER3_OWNER_ROLE_ID, CO_OWNER_ROLE_ID) for r in getattr(message.author, "roles", [])
    )
    if INVITE_REGEX.search(message.content) and not is_owner_role:
        try:
            await message.delete()
        except Exception:
            pass
        await ask_timeout(message.author, datetime.timedelta(days=1), "1 day", "Posting Discord invite link.", "Auto-Mod Link Detection")
        return

    # Skip auto-mod for owner and staff
    is_staff = has_full_access(message.author) or any(
        r.id in (HER3_OWNER_ROLE_ID, CO_OWNER_ROLE_ID, ADMIN_ROLE_ID, STAFF_ROLE_ID)
        for r in getattr(message.author, "roles", [])
    )

    content_lower = message.content.lower()
    if not is_staff and any(word in content_lower for word in dynamic_blacklist):
        try:
            await message.delete()
        except Exception:
            pass
        await ask_timeout(message.author, datetime.timedelta(hours=1), "1 hour", "Triggered dynamic word blacklist.", "Auto-Mod Blacklist Detection")
        return

    member_role = message.guild.get_role(MEMBER_ROLE_ID)
    if ping_mod_enabled and not is_staff and member_role and member_role in message.author.roles:
        if message.mention_everyone or message.mentions or message.role_mentions:
            try:
                await message.delete()
            except Exception:
                pass
            await ask_timeout(message.author, datetime.timedelta(days=8), "8 days", "Unauthorized pinging by member.", "Auto-Mod Ping Detection")
            return

    # AI channel mode: if enabled, reply to normal messages (not commands)
    if (
        message.channel.id in ai_enabled_channels
        and not message.content.startswith("?")
        and message.content.strip()
    ):
        system_prompt = {"role": "system", "content": build_ai_system_prompt()}
        channel_id = message.channel.id
        history = ai_conversations[channel_id]
        history.append({"role": "user", "content": f"{message.author.display_name}: {message.content}"})
        if len(history) > 10:
            history[:] = history[-10:]
        messages = [system_prompt] + history

        try:
            async with message.channel.typing():
                reply = await ask_groq(messages, max_tokens=2000)
            if reply.startswith(AI_ERROR_PREFIXES):
                print(f"AI error in channel {channel_id}: {reply[:200]}")
                await message.channel.send(sanitize_ai_text(reply[:300]), allowed_mentions=NO_MENTIONS)
                return
            history.append({"role": "assistant", "content": reply})
            await send_ai_reply(message.channel, reply)
        except Exception as exc:
            print(f"AI channel reply failed: {exc!r}")
        return

    await bot.process_commands(message)

@bot.event
async def on_message_delete(message):
    if message.author.bot or not message.guild or message.guild.id not in ALLOWED_GUILD_IDS:
        return
    snipe_storage[message.channel.id] = {
        "content": message.content,
        "author": str(message.author),
        "time": datetime.datetime.now(datetime.timezone.utc)
    }

@bot.event
async def on_member_update(before, after):
    if after.guild.id not in ALLOWED_GUILD_IDS:
        return
    if before.premium_since is None and after.premium_since is not None:
        buyer_role = after.guild.get_role(BUYER_ROLE_ID)
        if buyer_role:
            try:
                await after.add_roles(buyer_role, reason="Server boost")
            except Exception as e:
                print(f"boost role failed: {e}")
        if boost_channel_id:
            boost_channel = after.guild.get_channel(boost_channel_id)
            if boost_channel:
                try:
                    await boost_channel.send(boost_message(after))
                except Exception as e:
                    print(f"boost announce failed: {e}")
    if before.timed_out_until != after.timed_out_until:
        if after.timed_out_until and (not before.timed_out_until or after.timed_out_until > before.timed_out_until):
            log_channel = after.guild.get_channel(LOG_CHANNEL_ID)
            if log_channel:
                duration = after.timed_out_until - discord.utils.utcnow()
                hours = int(duration.total_seconds() // 3600)
                await log_channel.send(f"Timeout Log: {after.mention} has been timed out for ~{hours} hours.")

@bot.event
async def on_guild_channel_delete(channel):
    guild = channel.guild
    if guild.id not in ALLOWED_GUILD_IDS:
        return
    try:
        entry = None
        async for e in guild.audit_logs(limit=1, action=discord.AuditLogAction.channel_delete):
            entry = e
    except (discord.Forbidden, discord.HTTPException):
        return  # bot lacks View Audit Log permission
    if entry is None:
        return
    user = entry.user
    if user.bot or user.id == OWNER_ID:
        return
    count = track_anti_nuke(guild.id, user.id, "channel_delete")
    if count >= 3:
        member = guild.get_member(user.id)
        if member:
            try:
                await member.ban(reason="Anti-Nuke Triggered: Mass channel deletion.")
                log_channel = guild.get_channel(LOG_CHANNEL_ID)
                if log_channel:
                    await log_channel.send(f"Anti-Nuke Triggered: Banned {member.mention} for mass channel deletion.")
            except Exception:
                pass

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, (commands.CheckFailure, commands.CommandNotFound)):
        return
    if isinstance(error, (commands.MissingRequiredArgument, commands.BadArgument)):
        await ctx.send(f"Invalid usage: {error}")
        return
    if isinstance(error, commands.CommandInvokeError) and isinstance(error.original, discord.Forbidden):
        await ctx.send("I don't have permission to do that.")
        return
    raise error

# Prefix Commands
@bot.command(name="ban")
@has_mod_permissions()
async def prefix_ban(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    await member.ban(reason=reason)
    await ctx.send(f"Banned {member} for: {reason}")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Ban Log: {member.mention} was banned by {ctx.author.mention}. Reason: {reason}")

@bot.command(name="banlol")
@is_owner()
async def prefix_banlol(ctx, member: discord.Member):
    """Fake ban that trolls the target after 5 seconds. Does NOT actually ban anyone."""
    await ctx.send(f"Banned {member.mention}")
    await asyncio.sleep(5)
    await ctx.send("HAHAHA GET TROLLED LMAOO mestro made this btw idk why, I was bored🤣🤣")

@bot.command(name="kick")
@has_mod_permissions()
async def prefix_kick(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    await member.kick(reason=reason)
    await ctx.send(f"Kicked {member} for: {reason}")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Kick Log: {member.mention} was kicked by {ctx.author.mention}. Reason: {reason}")

@bot.command(name="timeout")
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

@bot.command(name="untimeout")
@has_mod_permissions()
async def prefix_untimeout(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    await member.timeout(None, reason=reason)
    await ctx.send(f"Removed timeout for {member}.")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Untimeout Log: Timeout removed for {member.mention} by {ctx.author.mention}. Reason: {reason}")

@bot.command(name="unban")
@has_mod_permissions()
async def prefix_unban(ctx, user_id: int, *, reason: str = "No reason provided"):
    user = await bot.fetch_user(user_id)
    await ctx.guild.unban(user, reason=reason)
    await ctx.send(f"Unbanned {user}")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Unban Log: {user} was unbanned by {ctx.author.mention}. Reason: {reason}")

@bot.command(name="purge")
@has_mod_permissions()
async def prefix_purge(ctx, amount: int):
    deleted = await ctx.channel.purge(limit=amount + 1)
    await ctx.send(f"Purged {len(deleted) - 1} messages.", delete_after=3)
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Purge Log: {len(deleted) - 1} messages purged by {ctx.author.mention} in {ctx.channel.mention}.")

@bot.command(name="lock")
@has_mod_permissions()
async def prefix_lock(ctx, channel: discord.TextChannel = None):
    channel = channel or ctx.channel
    await channel.set_permissions(ctx.guild.default_role, send_messages=False)
    await ctx.send(f"Locked {channel.mention}.")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Lock Log: {channel.mention} was locked by {ctx.author.mention}.")

@bot.command(name="unlock")
@has_mod_permissions()
async def prefix_unlock(ctx, channel: discord.TextChannel = None):
    channel = channel or ctx.channel
    await channel.set_permissions(ctx.guild.default_role, send_messages=True)
    await ctx.send(f"Unlocked {channel.mention}.")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Unlock Log: {channel.mention} was unlocked by {ctx.author.mention}.")

@bot.command(name="lockdown")
@has_mod_permissions()
async def prefix_lockdown(ctx):
    for channel in ctx.guild.text_channels:
        await channel.set_permissions(ctx.guild.default_role, send_messages=False)
    await ctx.send("Server lockdown activated. All text channels locked.")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Lockdown Log: Server lockdown activated by {ctx.author.mention}.")

@bot.command(name="unlockall")
@has_mod_permissions()
async def prefix_unlockall(ctx):
    for channel in ctx.guild.text_channels:
        await channel.set_permissions(ctx.guild.default_role, send_messages=True)
    await ctx.send("Server lockdown lifted. All text channels unlocked.")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Unlockall Log: Server lockdown lifted by {ctx.author.mention}.")

@bot.command(name="slowmode")
@has_mod_permissions()
async def prefix_slowmode(ctx, seconds: int, channel: discord.TextChannel = None):
    channel = channel or ctx.channel
    await channel.edit(slowmode_delay=seconds)
    await ctx.send(f"Set slowmode in {channel.mention} to {seconds} seconds.")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Slowmode Log: {channel.mention} slowmode set to {seconds} seconds by {ctx.author.mention}.")

@bot.command(name="warn")
@has_mod_permissions()
async def prefix_warn(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    await ctx.send(f"Warned {member.mention} for: {reason}")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Warn Log: {member.mention} was warned by {ctx.author.mention}. Reason: {reason}")

@bot.command(name="nick")
@has_mod_permissions()
async def prefix_nick(ctx, member: discord.Member, *, nickname: str = None):
    await member.edit(nick=nickname)
    await ctx.send(f"Changed nickname for {member}.")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Nickname Log: {member.mention} nickname changed by {ctx.author.mention}.")

@bot.command(name="role")
@is_owner()
async def prefix_role(ctx, member: discord.Member, role: discord.Role):
    """Give a role to a user.
    Usage: ?role @user @role
    """
    try:
        await member.add_roles(role)
        await ctx.send(f"Added role **{role.name}** to {member.mention}.")
        log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
        if log_channel:
            await log_channel.send(f"Role Log: {role.name} added to {member.mention} by {ctx.author.mention}.")
    except discord.Forbidden:
        await ctx.send("I don't have permission to add that role (my role must be higher than the role you're giving).")
    except Exception as e:
        await ctx.send(f"Failed to add role: {e}")

@bot.command(name="removerole")
@is_owner()
async def prefix_removerole(ctx, member: discord.Member, role: discord.Role):
    """Remove a role from a user.
    Usage: ?removerole @user @role
    """
    try:
        await member.remove_roles(role)
        await ctx.send(f"Removed role **{role.name}** from {member.mention}.")
        log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
        if log_channel:
            await log_channel.send(f"Role Log: {role.name} removed from {member.mention} by {ctx.author.mention}.")
    except discord.Forbidden:
        await ctx.send("I don't have permission to remove that role.")
    except Exception as e:
        await ctx.send(f"Failed to remove role: {e}")

@bot.command(name="roleall")
@is_owner()
async def prefix_roleall(ctx, role: discord.Role):
    """Give a role to every member in the server (skips bots).
    Usage: ?roleall @role
    """
    await ctx.send(f"Adding **{role.name}** to everyone... this may take a bit.")
    count = 0
    failed = 0
    for member in ctx.guild.members:
        if member.bot:
            continue
        if role in member.roles:
            continue
        try:
            await member.add_roles(role, reason=f"roleall by {ctx.author}")
            count += 1
        except Exception:
            failed += 1
    await ctx.send(f"Done! Added **{role.name}** to **{count}** members." + (f" ({failed} failed)" if failed else ""))
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Roleall Log: {role.name} was given to {count} members by {ctx.author.mention}.")

@bot.command(name="rickroll", aliases=["rickrole", "rick"])
@is_owner()
async def prefix_rickroll(ctx, member: discord.Member = None):
    """Send a rickroll GIF. Optionally mention someone.
    Usage: ?rickroll   or   ?rickroll @user
    Also works as: ?rickrole
    """
    # Classic rickroll GIF
    gif_url = "https://media.tenor.com/x8v1oNUOmg4AAAAC/rickroll-roll.gif"
    embed = discord.Embed(
        title="Never Gonna Give You Up",
        description="You know the rules, and so do I 🎶",
        color=discord.Color.red()
    )
    embed.set_image(url=gif_url)
    embed.set_footer(text="Never gonna let you down~")
    if member:
        await ctx.send(content=f"{member.mention} got rickrolled!", embed=embed)
    else:
        await ctx.send(embed=embed)

@bot.command(name="ai")
@is_owner()
async def prefix_ai(ctx, *, message: str = None):
    """Turn the AI on in this channel. It will reply to messages until you turn it off.
    Usage:
      ?ai          → turns AI on in this channel
      ?ai <text>   → also works as a one-shot question
    """
    # If they just typed ?ai with no extra text → enable channel mode
    if not message:
        if ctx.channel.id in ai_enabled_channels:
            await ctx.send("AI is already on in this channel. Type messages and I'll reply. Use `?undoai` to turn me off.")
            return
        ai_enabled_channels.add(ctx.channel.id)
        ai_conversations[ctx.channel.id].clear()  # fresh start
        await ctx.send("Ai is now in this channel @everyone")
        return

    # One-shot question (works even if channel mode is off)
    system_prompt = {"role": "system", "content": build_ai_system_prompt()}
    channel_id = ctx.channel.id
    history = ai_conversations[channel_id]
    history.append({"role": "user", "content": f"{ctx.author.display_name}: {message}"})
    if len(history) > 10:
        history[:] = history[-10:]
    messages = [system_prompt] + history

    async with ctx.typing():
        reply = await ask_groq(messages, max_tokens=2000)
    history.append({"role": "assistant", "content": reply})
    await send_ai_reply(ctx, reply)

async def release_prisoner(member: discord.Member):
    """Give the prison role back, restore every channel, and forget the prisoner."""
    guild = member.guild
    role = guild.get_role(PRISON_ROLE_ID)
    if role and role in member.roles:
        await member.remove_roles(role, reason="prison: apology accepted")
    for channel_id in prisoners.get(str(member.id), []):
        channel = guild.get_channel(channel_id)
        if channel:
            try:
                await channel.set_permissions(member, overwrite=None, reason="prison: apology accepted")
            except Exception as e:
                print(f"prison restore failed in {channel_id}: {e}")
    prisoners.pop(str(member.id), None)
    save_prisoners(prisoners)


async def send_to_prison(guild: discord.Guild, member: discord.Member) -> str | None:
    """Give the prison role and hide every channel except the prison one. Returns an error string or None."""
    role = guild.get_role(PRISON_ROLE_ID)
    if role is None:
        return "prison role not found in this server"
    hidden = []
    try:
        await member.add_roles(role, reason="prison")
        for channel in guild.channels:
            if channel.id == PRISON_CHANNEL_ID:
                continue
            try:
                await channel.set_permissions(member, view_channel=False, reason="prison")
                hidden.append(channel.id)
            except Exception as e:
                print(f"prison hide failed in {channel.id}: {e}")
        prison_channel = guild.get_channel(PRISON_CHANNEL_ID)
        if prison_channel:
            await prison_channel.set_permissions(member, view_channel=True, send_messages=True, reason="prison")
    except discord.HTTPException as e:
        return f"couldn't send {member.mention} to prison: {e}"
    prisoners[str(member.id)] = hidden
    save_prisoners(prisoners)
    return None


async def announce_prison(guild: discord.Guild, member: discord.Member, why: str):
    prison_channel = guild.get_channel(PRISON_CHANNEL_ID)
    if prison_channel:
        await prison_channel.send(f"{member.mention} you're in prison ({why}). say `{PRISON_PHRASE}` to get out.")


@bot.command(name="prison")
@is_owner()
async def prefix_prison(ctx, member: discord.Member = None):
    """Owner only: send a member to prison."""
    if member is None:
        await ctx.send("usage: ?prison @user")
        return
    if member.id == OWNER_ID:
        await ctx.send("nice try")
        return
    error = await send_to_prison(ctx.guild, member)
    if error:
        await ctx.send(error)
        return
    await announce_prison(ctx.guild, member, "sent by owner")
    await ctx.send(f"{member.mention} sent to prison")


@bot.command(name="autorole")
@is_owner()
async def prefix_autorole(ctx, role: discord.Role = None):
    """Owner only: give a role to everyone who joins. No role = turn it off.
    Usage: ?autorole @role   or   ?autorole
    """
    global autorole_id
    autorole_id = role.id if role else None
    with open(AUTOROLE_FILE, "w") as f:
        json.dump({"role_id": autorole_id}, f)
    if role:
        await ctx.send(f"new members will get {role.mention}")
    else:
        await ctx.send("auto role is off")


@bot.command(name="undo")
@has_mod_permissions()
async def prefix_undo(ctx, what: str = None, role: discord.Role = None):
    """?undo ping toggles the ping mod. Owner only: ?undo auto @role"""
    global autorole_id, ping_mod_enabled
    if what and what.lower() == "ping":
        ping_mod_enabled = not ping_mod_enabled
        with open(PING_MOD_FILE, "w") as f:
            json.dump({"enabled": ping_mod_enabled}, f)
        await ctx.send(f"auto ping mod is now {'on' if ping_mod_enabled else 'off'}")
        return
    if not has_full_access(ctx.author):
        await ctx.send("Only the owner can use this command.", delete_after=5)
        return
    if what is None or what.lower() != "auto":
        await ctx.send("usage: ?undo ping OR ?undo auto @role")
        return
    if role is None:
        await ctx.send("usage: ?undo auto @role")
        return
    if autorole_id != role.id:
        await ctx.send(f"{role.mention} isn't the auto role right now")
        return
    autorole_id = None
    with open(AUTOROLE_FILE, "w") as f:
        json.dump({"role_id": None}, f)
    await ctx.send(f"auto role {role.mention} is off. new members won't get it")


@bot.event
async def on_member_join(member: discord.Member):
    if member.guild.id not in ALLOWED_GUILD_IDS or autorole_id is None:
        return
    role = member.guild.get_role(autorole_id)
    if role is None:
        return
    try:
        await member.add_roles(role, reason="auto role on join")
    except discord.HTTPException as e:
        print(f"autorole failed for {member.id}: {e}")


@bot.command(name="undoai", aliases=["undo_ai", "aioff", "stopai"])
@is_owner()
async def prefix_undoai(ctx):
    """Turn the AI off in this channel.
    Usage: ?undoai
    """
    if ctx.channel.id in ai_enabled_channels:
        ai_enabled_channels.discard(ctx.channel.id)
        await ctx.send("Ai is no longer in this channel @everyone")
    else:
        await ctx.send("AI wasn't even on in this channel.")

@bot.command(name="userinfo")
@has_mod_permissions()
async def prefix_userinfo(ctx, member: discord.Member = None):
    member = member or ctx.author
    roles = [role.name for role in member.roles if role != ctx.guild.default_role]
    info = f"User: {member} (ID: {member.id})\nAccount Created: {member.created_at.strftime('%Y-%m-%d')}\nJoined Server: {member.joined_at.strftime('%Y-%m-%d') if member.joined_at else 'Unknown'}\nRoles: {', '.join(roles) if roles else 'None'}"
    await ctx.send(info)

@bot.command(name="serverinfo")
@has_mod_permissions()
async def prefix_serverinfo(ctx):
    guild = ctx.guild
    info = f"Server Name: {guild.name}\nOwner: {guild.owner}\nMember Count: {guild.member_count}\nCreated On: {guild.created_at.strftime('%Y-%m-%d')}"
    await ctx.send(info)

@bot.command(name="blacklist")
@has_mod_permissions()
async def prefix_blacklist(ctx, action: str, *, word: str):
    word = word.lower()
    if action.lower() == "add":
        dynamic_blacklist.add(word)
        await ctx.send(f"Added '{word}' to the word blacklist.")
    elif action.lower() == "remove":
        dynamic_blacklist.discard(word)
        await ctx.send(f"Removed '{word}' from the word blacklist.")
    else:
        await ctx.send("Usage: ?blacklist add <word> OR ?blacklist remove <word>")

@bot.command(name="hide")
@has_mod_permissions()
async def prefix_hide(ctx, channel: discord.TextChannel = None):
    channel = channel or ctx.channel
    await channel.set_permissions(ctx.guild.default_role, view_channel=False)
    await ctx.send(f"Hidden {channel.mention}.")

@bot.command(name="unhide")
@has_mod_permissions()
async def prefix_unhide(ctx, channel: discord.TextChannel = None):
    channel = channel or ctx.channel
    await channel.set_permissions(ctx.guild.default_role, view_channel=True)
    await ctx.send(f"Unhidden {channel.mention}.")

@bot.command(name="nukechannel")
@has_mod_permissions()
async def prefix_nukechannel(ctx, channel: discord.TextChannel = None):
    channel = channel or ctx.channel
    new_channel = await channel.clone(reason=f"Nuked by {ctx.author}")
    await channel.delete()
    await new_channel.send(f"Channel nuked by {ctx.author.mention}.")

@bot.command(name="say")
@has_mod_permissions()
async def prefix_say(ctx, *, message: str):
    await ctx.message.delete()
    await ctx.send(message)

@bot.command(name="embed")
@has_mod_permissions()
async def prefix_embed(ctx, *, text: str):
    await ctx.message.delete()
    embed = discord.Embed(description=text, color=discord.Color.blue())
    await ctx.send(embed=embed)

@bot.command(name="snipe")
@has_mod_permissions()
async def prefix_snipe(ctx):
    item = snipe_storage.get(ctx.channel.id)
    if not item:
        await ctx.send("No deleted messages found in this channel.")
        return
    embed = discord.Embed(description=item["content"], color=discord.Color.red())
    embed.set_author(name=item["author"])
    await ctx.send(embed=embed)

@bot.command(name="massrole")
@has_mod_permissions()
async def prefix_massrole(ctx, action: str, role: discord.Role):
    count = 0
    for member in ctx.guild.members:
        if member.bot:
            continue
        try:
            if action.lower() == "add":
                await member.add_roles(role)
            elif action.lower() == "remove":
                await member.remove_roles(role)
            count += 1
        except Exception:
            pass
    await ctx.send(f"Successfully processed role update for {count} members.")

@bot.command(name="avatar")
@is_owner()
async def prefix_avatar(ctx, member: discord.Member = None):
    """Show a user's avatar."""
    member = member or ctx.author
    embed = discord.Embed(title=f"{member.display_name}'s Avatar", color=discord.Color.blue())
    embed.set_image(url=member.display_avatar.url)
    await ctx.send(embed=embed)

@bot.command(name="softban")
@is_owner()
async def prefix_softban(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    """Ban then immediately unban to delete the user's recent messages."""
    try:
        await member.ban(reason=f"Softban: {reason}", delete_message_days=1)
        await ctx.guild.unban(member, reason="Softban complete")
    except discord.HTTPException as exc:
        await ctx.send(f"Softban failed: `{exc}`")
        return
    await ctx.send(f"Softbanned {member} (messages cleaned). Reason: {reason}")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Softban Log: {member.mention} was softbanned by {ctx.author.mention}. Reason: {reason}")

@bot.command(name="hackban")
@is_owner()
async def prefix_hackban(ctx, user_id: int, *, reason: str = "No reason provided"):
    """Ban a user by ID even if they are not currently in the server."""
    try:
        user = await bot.fetch_user(user_id)
        await ctx.guild.ban(user, reason=reason)
    except discord.HTTPException as exc:
        await ctx.send(f"Hackban failed: `{exc}`")
        return
    await ctx.send(f"Hackbanned {user} (ID: {user_id}). Reason: {reason}")
    log_channel = ctx.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Hackban Log: {user} ({user_id}) was banned by {ctx.author.mention}. Reason: {reason}")

@bot.command(name="poll")
@is_owner()
async def prefix_poll(ctx, *, question: str):
    """Create a simple yes/no poll with 👍 👎 reactions."""
    embed = discord.Embed(title="📊 Poll", description=question, color=discord.Color.green())
    embed.set_footer(text=f"Asked by {ctx.author.display_name}")
    msg = await ctx.send(embed=embed)
    await msg.add_reaction("👍")
    await msg.add_reaction("👎")

@bot.command(name="backup")
@has_mod_permissions()
async def prefix_backup(ctx):
    guild = ctx.guild
    roles_data = []
    for role in guild.roles:
        if role.is_default() or role.managed:
            continue
        roles_data.append({
            "name": role.name,
            "color": role.color.value,
            "permissions": role.permissions.value,
            "hoist": role.hoist,
            "mentionable": role.mentionable,
            "position": role.position
        })

    channels_data = []
    for category in guild.categories:
        cat_channels = []
        for ch in category.channels:
            cat_channels.append({"name": ch.name, "type": str(ch.type)})
        channels_data.append({"name": category.name, "channels": cat_channels})

    no_cat_channels = []
    for ch in guild.text_channels:
        if ch.category is None:
            no_cat_channels.append({"name": ch.name, "type": "text"})
    for ch in guild.voice_channels:
        if ch.category is None:
            no_cat_channels.append({"name": ch.name, "type": "voice"})

    members_roles = {}
    for member in guild.members:
        if member.bot:
            continue
        r_ids = [r.name for r in member.roles if not r.is_default() and not r.managed]
        members_roles[str(member.id)] = r_ids

    server_backup_data[guild.id] = {
        "roles": roles_data,
        "categories": channels_data,
        "no_category": no_cat_channels,
        "members_roles": members_roles
    }

    await ctx.send("Server backup created successfully.")
    log_channel = guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Backup Log: Server backup created by {ctx.author.mention}.")

@bot.command(name="unbackup")
@has_mod_permissions()
async def prefix_unbackup(ctx):
    guild = ctx.guild
    if guild.id not in server_backup_data:
        await ctx.send("No backup found for this server. Run ?backup first.")
        return

    await ctx.send("Starting server wipe and restoration...")

    for channel in guild.channels:
        try:
            await channel.delete()
        except Exception:
            pass

    for role in guild.roles:
        if not role.is_default() and not role.managed:
            try:
                await role.delete()
            except Exception:
                pass

    data = server_backup_data[guild.id]

    created_roles = {}
    for r_info in data["roles"]:
        try:
            new_role = await guild.create_role(
                name=r_info["name"],
                color=discord.Color(r_info["color"]),
                permissions=discord.Permissions(r_info["permissions"]),
                hoist=r_info["hoist"],
                mentionable=r_info["mentionable"]
            )
            created_roles[r_info["name"]] = new_role
        except Exception:
            pass

    for cat_info in data["categories"]:
        try:
            category = await guild.create_category(cat_info["name"])
            for ch_info in cat_info["channels"]:
                if "text" in ch_info["type"].lower():
                    await guild.create_text_channel(ch_info["name"], category=category)
                elif "voice" in ch_info["type"].lower():
                    await guild.create_voice_channel(ch_info["name"], category=category)
        except Exception:
            pass

    for ch_info in data["no_category"]:
        try:
            if "text" in ch_info["type"].lower():
                await guild.create_text_channel(ch_info["name"])
            elif "voice" in ch_info["type"].lower():
                await guild.create_voice_channel(ch_info["name"])
        except Exception:
            pass

    for member_id_str, role_names in data["members_roles"].items():
        try:
            member = guild.get_member(int(member_id_str))
            if member:
                roles_to_add = [created_roles[r_name] for r_name in role_names if r_name in created_roles]
                if roles_to_add:
                    await member.add_roles(*roles_to_add)
        except Exception:
            pass

    # Channel was wiped; log only
    log_channel = guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send("Server successfully wiped and restored from backup.")

# Slash Commands
@bot.tree.command(name="undo", description="owner: turn the auto ping mod on or off")
@app_commands.describe(mod="which mod to toggle")
@app_commands.choices(mod=[app_commands.Choice(name="ping mod", value="ping")])
async def undo(interaction: discord.Interaction, mod: app_commands.Choice[str]):
    global ping_mod_enabled
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    ping_mod_enabled = not ping_mod_enabled
    with open(PING_MOD_FILE, "w") as f:
        json.dump({"enabled": ping_mod_enabled}, f)
    state = "on" if ping_mod_enabled else "off"
    await interaction.response.send_message(f"auto ping mod is now {state}", ephemeral=True)


@bot.tree.command(name="ban", description="Ban a user")
async def slash_ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    await member.ban(reason=reason)
    await interaction.response.send_message(f"Banned {member} for: {reason}")
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Ban Log: {member.mention} was banned by {interaction.user.mention}. Reason: {reason}")

@bot.tree.command(name="banlol", description="Fake ban that trolls after 5 seconds (does not actually ban)")
async def slash_banlol(interaction: discord.Interaction, member: discord.Member):
    if not has_full_access(interaction.user):
        await interaction.response.send_message("Only the owner can use this command.", ephemeral=True)
        return
    await interaction.response.send_message(f"Banned {member.mention}")
    await asyncio.sleep(5)
    await interaction.followup.send("HAHAHA GET TROLLED LMAOO mestro made this btw idk why, I was bored🤣🤣")

@bot.tree.command(name="kick", description="Kick a user")
async def slash_kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    await member.kick(reason=reason)
    await interaction.response.send_message(f"Kicked {member} for: {reason}")
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Kick Log: {member.mention} was kicked by {interaction.user.mention}. Reason: {reason}")

@bot.tree.command(name="timeout", description="Timeout a user")
async def slash_timeout(interaction: discord.Interaction, member: discord.Member, minutes: int, reason: str = "No reason provided"):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    # Discord hard limit is 28 days (40320 minutes). Clamp huge values so the command never errors.
    MAX_TIMEOUT_MINUTES = 28 * 24 * 60  # 40320
    original = minutes
    if minutes > MAX_TIMEOUT_MINUTES:
        minutes = MAX_TIMEOUT_MINUTES
        await interaction.response.send_message(f"Discord max timeout is 28 days. Clamping {original} minutes → {minutes} minutes.\nTimed out {member} for {minutes} minutes.")
    elif minutes < 0:
        await interaction.response.send_message("Timeout duration must be positive.", ephemeral=True)
        return
    else:
        await interaction.response.send_message(f"Timed out {member} for {minutes} minutes.")
    await member.timeout(datetime.timedelta(minutes=minutes), reason=reason)
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Timeout Log: {member.mention} was timed out for {minutes} minutes by {interaction.user.mention}. Reason: {reason}")

@bot.tree.command(name="untimeout", description="Remove timeout from a user")
async def slash_untimeout(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    await member.timeout(None, reason=reason)
    await interaction.response.send_message(f"Removed timeout for {member}.")
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Untimeout Log: Timeout removed for {member.mention} by {interaction.user.mention}. Reason: {reason}")

@bot.tree.command(name="unban", description="Unban a user by ID")
async def slash_unban(interaction: discord.Interaction, user_id: str, reason: str = "No reason provided"):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    user = await bot.fetch_user(int(user_id))
    await interaction.guild.unban(user, reason=reason)
    await interaction.response.send_message(f"Unbanned {user}")
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Unban Log: {user} was unbanned by {interaction.user.mention}. Reason: {reason}")

@bot.tree.command(name="purge", description="Purge messages")
async def slash_purge(interaction: discord.Interaction, amount: int):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.response.send_message(f"Purged {len(deleted)} messages.", ephemeral=True)
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Purge Log: {len(deleted)} messages purged by {interaction.user.mention} in {interaction.channel.mention}.")

@bot.tree.command(name="lock", description="Lock a channel")
async def slash_lock(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    channel = channel or interaction.channel
    await channel.set_permissions(interaction.guild.default_role, send_messages=False)
    await interaction.response.send_message(f"Locked {channel.mention}.")
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Lock Log: {channel.mention} was locked by {interaction.user.mention}.")

@bot.tree.command(name="unlock", description="Unlock a channel")
async def slash_unlock(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    channel = channel or interaction.channel
    await channel.set_permissions(interaction.guild.default_role, send_messages=True)
    await interaction.response.send_message(f"Unlocked {channel.mention}.")
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Unlock Log: {channel.mention} was unlocked by {interaction.user.mention}.")

@bot.tree.command(name="lockdown", description="Lock all text channels")
async def slash_lockdown(interaction: discord.Interaction):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    await interaction.response.defer()
    for channel in interaction.guild.text_channels:
        try:
            await channel.set_permissions(interaction.guild.default_role, send_messages=False)
        except Exception:
            pass
    await interaction.followup.send("Server lockdown activated. All text channels locked.")
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Lockdown Log: Server lockdown activated by {interaction.user.mention}.")

@bot.tree.command(name="unlockall", description="Unlock all text channels")
async def slash_unlockall(interaction: discord.Interaction):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    await interaction.response.defer()
    skipped = 0
    for channel in interaction.guild.text_channels:
        if is_private_channel(channel):
            skipped += 1
            continue
        try:
            await channel.set_permissions(interaction.guild.default_role, send_messages=True)
        except Exception:
            pass
    msg = "Server lockdown lifted. All text channels unlocked."
    if skipped:
        msg += f" ({skipped} private channel(s) left private.)"
    await interaction.followup.send(msg)
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Unlockall Log: Server lockdown lifted by {interaction.user.mention}.")

@bot.tree.command(name="private", description="Make every channel in a section private (stays until changed manually)")
async def slash_private(interaction: discord.Interaction, section: discord.CategoryChannel):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    await interaction.response.defer()
    guild = interaction.guild
    staff_roles = [r for r in guild.roles if r.id in (HER3_OWNER_ROLE_ID, CO_OWNER_ROLE_ID, ADMIN_ROLE_ID, STAFF_ROLE_ID)]
    owner_member = guild.get_member(OWNER_ID)
    count = 0
    failed = 0
    for channel in section.channels:
        try:
            await channel.set_permissions(guild.default_role, view_channel=False, reason=f"private by {interaction.user}")
            for role in staff_roles:
                await channel.set_permissions(role, view_channel=True, reason=f"private by {interaction.user}")
            if owner_member:
                await channel.set_permissions(owner_member, view_channel=True, reason=f"private by {interaction.user}")
            count += 1
        except Exception:
            failed += 1
    await interaction.followup.send(f"Made **{count}** channel(s) in **{section.name}** private." + (f" ({failed} failed)" if failed else ""))
    log_channel = guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Private Log: {section.name} ({count} channels) made private by {interaction.user.mention}.")

@bot.tree.command(name="slowmode", description="Set channel slowmode")
async def slash_slowmode(interaction: discord.Interaction, seconds: int, channel: discord.TextChannel = None):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    channel = channel or interaction.channel
    await channel.edit(slowmode_delay=seconds)
    await interaction.response.send_message(f"Set slowmode in {channel.mention} to {seconds} seconds.")
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Slowmode Log: {channel.mention} slowmode set to {seconds} seconds by {interaction.user.mention}.")

@bot.tree.command(name="warn", description="Warn a user")
async def slash_warn(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    await interaction.response.send_message(f"Warned {member.mention} for: {reason}")
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Warn Log: {member.mention} was warned by {interaction.user.mention}. Reason: {reason}")

@bot.tree.command(name="nick", description="Change a user nickname")
async def slash_nick(interaction: discord.Interaction, member: discord.Member, nickname: str = None):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    await member.edit(nick=nickname)
    await interaction.response.send_message(f"Changed nickname for {member}.")
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Nickname Log: {member.mention} nickname changed by {interaction.user.mention}.")

@bot.tree.command(name="role", description="Add a role to a user (use action=remove to take it away)")
async def slash_role(interaction: discord.Interaction, member: discord.Member, role: discord.Role, action: str = "add"):
    if not has_full_access(interaction.user):
        await interaction.response.send_message("Only the owner can use this command.", ephemeral=True)
        return
    try:
        if action.lower() == "remove":
            await member.remove_roles(role)
            await interaction.response.send_message(f"Removed role **{role.name}** from {member.mention}.")
        else:
            await member.add_roles(role)
            await interaction.response.send_message(f"Added role **{role.name}** to {member.mention}.")
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to manage that role.", ephemeral=True)

@bot.tree.command(name="userinfo", description="Get user information")
async def slash_userinfo(interaction: discord.Interaction, member: discord.Member = None):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    member = member or interaction.user
    roles = [role.name for role in member.roles if role != interaction.guild.default_role]
    info = f"User: {member} (ID: {member.id})\nAccount Created: {member.created_at.strftime('%Y-%m-%d')}\nJoined Server: {member.joined_at.strftime('%Y-%m-%d') if member.joined_at else 'Unknown'}\nRoles: {', '.join(roles) if roles else 'None'}"
    await interaction.response.send_message(info)

@bot.tree.command(name="serverinfo", description="Get server information")
async def slash_serverinfo(interaction: discord.Interaction):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    guild = interaction.guild
    info = f"Server Name: {guild.name}\nOwner: {guild.owner}\nMember Count: {guild.member_count}\nCreated On: {guild.created_at.strftime('%Y-%m-%d')}"
    await interaction.response.send_message(info)

@bot.tree.command(name="blacklist", description="Add or remove words from blacklist")
async def slash_blacklist(interaction: discord.Interaction, action: str, word: str):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    word = word.lower()
    if action.lower() == "add":
        dynamic_blacklist.add(word)
        await interaction.response.send_message(f"Added '{word}' to the word blacklist.")
    elif action.lower() == "remove":
        dynamic_blacklist.discard(word)
        await interaction.response.send_message(f"Removed '{word}' from the word blacklist.")
    else:
        await interaction.response.send_message("Use action: add or remove", ephemeral=True)

@bot.tree.command(name="hide", description="Hide a channel")
async def slash_hide(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    channel = channel or interaction.channel
    await channel.set_permissions(interaction.guild.default_role, view_channel=False)
    await interaction.response.send_message(f"Hidden {channel.mention}.")

@bot.tree.command(name="unhide", description="Unhide a channel")
async def slash_unhide(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    channel = channel or interaction.channel
    await channel.set_permissions(interaction.guild.default_role, view_channel=True)
    await interaction.response.send_message(f"Unhidden {channel.mention}.")

@bot.tree.command(name="nukechannel", description="Clone and delete channel")
async def slash_nukechannel(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    channel = channel or interaction.channel
    new_channel = await channel.clone(reason=f"Nuked by {interaction.user}")
    await channel.delete()
    await new_channel.send(f"Channel nuked by {interaction.user.mention}.")

@bot.tree.command(name="say", description="Make the bot say something")
async def slash_say(interaction: discord.Interaction, message: str):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    await interaction.response.send_message("Message sent.", ephemeral=True)
    await interaction.channel.send(message)

@bot.tree.command(name="embed", description="Make the bot send an embed message")
async def slash_embed(interaction: discord.Interaction, text: str):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    await interaction.response.send_message("Embed sent.", ephemeral=True)
    embed = discord.Embed(description=text, color=discord.Color.blue())
    await interaction.channel.send(embed=embed)

@bot.tree.command(name="snipe", description="View last deleted message")
async def slash_snipe(interaction: discord.Interaction):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    item = snipe_storage.get(interaction.channel.id)
    if not item:
        await interaction.response.send_message("No deleted messages found in this channel.", ephemeral=True)
        return
    embed = discord.Embed(description=item["content"], color=discord.Color.red())
    embed.set_author(name=item["author"])
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="massrole", description="Mass add or remove role")
async def slash_massrole(interaction: discord.Interaction, action: str, role: discord.Role):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    await interaction.response.send_message("Processing mass role update...", ephemeral=True)
    count = 0
    for member in interaction.guild.members:
        if member.bot:
            continue
        try:
            if action.lower() == "add":
                await member.add_roles(role)
            elif action.lower() == "remove":
                await member.remove_roles(role)
            count += 1
        except Exception:
            pass
    await interaction.followup.send(f"Successfully processed role update for {count} members.", ephemeral=True)

@bot.tree.command(name="backup", description="Backup server roles and channels")
async def slash_backup(interaction: discord.Interaction):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    
    guild = interaction.guild
    roles_data = []
    for role in guild.roles:
        if role.is_default() or role.managed:
            continue
        roles_data.append({
            "name": role.name,
            "color": role.color.value,
            "permissions": role.permissions.value,
            "hoist": role.hoist,
            "mentionable": role.mentionable,
            "position": role.position
        })

    channels_data = []
    for category in guild.categories:
        cat_channels = []
        for ch in category.channels:
            cat_channels.append({"name": ch.name, "type": str(ch.type)})
        channels_data.append({"name": category.name, "channels": cat_channels})

    no_cat_channels = []
    for ch in guild.text_channels:
        if ch.category is None:
            no_cat_channels.append({"name": ch.name, "type": "text"})
    for ch in guild.voice_channels:
        if ch.category is None:
            no_cat_channels.append({"name": ch.name, "type": "voice"})

    members_roles = {}
    for member in guild.members:
        if member.bot:
            continue
        r_ids = [r.name for r in member.roles if not r.is_default() and not r.managed]
        members_roles[str(member.id)] = r_ids

    server_backup_data[guild.id] = {
        "roles": roles_data,
        "categories": channels_data,
        "no_category": no_cat_channels,
        "members_roles": members_roles
    }

    await interaction.response.send_message("Server backup created successfully.")
    log_channel = guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Backup Log: Server backup created by {interaction.user.mention}.")

@bot.tree.command(name="unbackup", description="Wipe server and restore from backup")
async def slash_unbackup(interaction: discord.Interaction):
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    
    guild = interaction.guild
    if guild.id not in server_backup_data:
        await interaction.response.send_message("No backup found for this server. Run /backup first.", ephemeral=True)
        return

    await interaction.response.send_message("Starting server wipe and restoration...")

    for channel in guild.channels:
        try:
            await channel.delete()
        except Exception:
            pass

    for role in guild.roles:
        if not role.is_default() and not role.managed:
            try:
                await role.delete()
            except Exception:
                pass

    data = server_backup_data[guild.id]

    created_roles = {}
    for r_info in data["roles"]:
        try:
            new_role = await guild.create_role(
                name=r_info["name"],
                color=discord.Color(r_info["color"]),
                permissions=discord.Permissions(r_info["permissions"]),
                hoist=r_info["hoist"],
                mentionable=r_info["mentionable"]
            )
            created_roles[r_info["name"]] = new_role
        except Exception:
            pass

    for cat_info in data["categories"]:
        try:
            category = await guild.create_category(cat_info["name"])
            for ch_info in cat_info["channels"]:
                if "text" in ch_info["type"].lower():
                    await guild.create_text_channel(ch_info["name"], category=category)
                elif "voice" in ch_info["type"].lower():
                    await guild.create_voice_channel(ch_info["name"], category=category)
        except Exception:
            pass

    for ch_info in data["no_category"]:
        try:
            if "text" in ch_info["type"].lower():
                await guild.create_text_channel(ch_info["name"])
            elif "voice" in ch_info["type"].lower():
                await guild.create_voice_channel(ch_info["name"])
        except Exception:
            pass

    for member_id_str, role_names in data["members_roles"].items():
        try:
            member = guild.get_member(int(member_id_str))
            if member:
                roles_to_add = [created_roles[r_name] for r_name in role_names if r_name in created_roles]
                if roles_to_add:
                    await member.add_roles(*roles_to_add)
        except Exception:
            pass

# ===== New owner slash commands =====

@bot.tree.command(name="ai", description="Turn the AI on in this channel")
async def slash_ai(interaction: discord.Interaction):
    if not has_full_access(interaction.user):
        await interaction.response.send_message("Only the owner can use this command.", ephemeral=True)
        return
    if interaction.channel.id in ai_enabled_channels:
        await interaction.response.send_message("AI is already on in this channel.", ephemeral=True)
        return
    ai_enabled_channels.add(interaction.channel.id)
    ai_conversations[interaction.channel.id].clear()
    await interaction.response.send_message("Ai is now in this channel @everyone")

@bot.tree.command(name="undoai", description="Turn the AI off in this channel")
async def slash_undoai(interaction: discord.Interaction):
    if not has_full_access(interaction.user):
        await interaction.response.send_message("Only the owner can use this command.", ephemeral=True)
        return
    if interaction.channel.id in ai_enabled_channels:
        ai_enabled_channels.discard(interaction.channel.id)
        await interaction.response.send_message("Ai is no longer in this channel @everyone")
    else:
        await interaction.response.send_message("AI wasn't even on in this channel.", ephemeral=True)

@bot.tree.command(name="roleall", description="Give a role to every member")
async def slash_roleall(interaction: discord.Interaction, role: discord.Role):
    if not has_full_access(interaction.user):
        await interaction.response.send_message("Only the owner can use this command.", ephemeral=True)
        return
    await interaction.response.send_message(f"Adding **{role.name}** to everyone... this may take a bit.")
    count = 0
    failed = 0
    for member in interaction.guild.members:
        if member.bot or role in member.roles:
            continue
        try:
            await member.add_roles(role, reason=f"roleall by {interaction.user}")
            count += 1
        except Exception:
            failed += 1
    await interaction.followup.send(f"Done! Added **{role.name}** to **{count}** members." + (f" ({failed} failed)" if failed else ""))

@bot.tree.command(name="rickroll", description="Send a rickroll GIF")
async def slash_rickroll(interaction: discord.Interaction, member: discord.Member = None):
    if not has_full_access(interaction.user):
        await interaction.response.send_message("Only the owner can use this command.", ephemeral=True)
        return
    gif_url = "https://media.tenor.com/x8v1oNUOmg4AAAAC/rickroll-roll.gif"
    embed = discord.Embed(
        title="Never Gonna Give You Up",
        description="You know the rules, and so do I 🎶",
        color=discord.Color.red()
    )
    embed.set_image(url=gif_url)
    embed.set_footer(text="Never gonna let you down~")
    if member:
        await interaction.response.send_message(content=f"{member.mention} got rickrolled!", embed=embed)
    else:
        await interaction.response.send_message(embed=embed)

@bot.tree.command(name="softban", description="Ban then unban to clear messages")
async def slash_softban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not has_full_access(interaction.user):
        await interaction.response.send_message("Only the owner can use this command.", ephemeral=True)
        return
    await interaction.response.defer()
    try:
        await member.ban(reason=f"Softban: {reason}", delete_message_days=1)
        await interaction.guild.unban(member, reason="Softban complete")
    except discord.HTTPException as exc:
        await interaction.followup.send(f"Softban failed: `{exc}`", ephemeral=True)
        return
    await interaction.followup.send(f"Softbanned {member} (messages cleaned). Reason: {reason}")

@bot.tree.command(name="hackban", description="Ban a user by ID")
async def slash_hackban(interaction: discord.Interaction, user_id: str, reason: str = "No reason provided"):
    if not has_full_access(interaction.user):
        await interaction.response.send_message("Only the owner can use this command.", ephemeral=True)
        return
    await interaction.response.defer()
    try:
        uid = int(user_id)
    except ValueError:
        await interaction.followup.send("That is not a valid user ID.", ephemeral=True)
        return
    try:
        user = await bot.fetch_user(uid)
        await interaction.guild.ban(user, reason=reason)
    except discord.HTTPException as exc:
        await interaction.followup.send(f"Hackban failed: `{exc}`", ephemeral=True)
        return
    await interaction.followup.send(f"Hackbanned {user} (ID: {uid}). Reason: {reason}")

@bot.tree.command(name="boost", description="Set this channel for boost announcements, or preview one")
@discord.app_commands.describe(example="Preview the boost message instead of setting the channel", member="Member to use for the preview")
async def slash_boost(interaction: discord.Interaction, example: bool = False, member: discord.Member = None):
    global boost_channel_id
    if not is_authorized_interaction(interaction):
        await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
        return
    if example:
        if member is None:
            await interaction.response.send_message("Pick a member for the example.", ephemeral=True)
            return
        await interaction.response.send_message(boost_message(member))
        return
    boost_channel_id = interaction.channel.id
    save_boost_channel(boost_channel_id)
    await interaction.response.send_message(f"Boost announcements will go to {interaction.channel.mention}.", ephemeral=True)

VIBECODE_SYSTEM_PROMPT = """You are a blunt, terse code generator for discord.py 2.x bots.
Output ONLY the code inside one ```python block. No preamble, no explanation, no notes, nothing outside the block.
Style: commands.Bot with prefix "?", intents.message_content = True, intents.members = True,
load_dotenv() and TOKEN = os.getenv("DISCORD_TOKEN"), slash commands via bot.tree.command,
owner-only checks where needed, and optional auto-moderation in on_message.
Rules:
- Every Discord ID, token, API key, and role ID must come from os.getenv with a placeholder default like 0 or "YOUR_TOKEN_HERE". Never hardcode real IDs or secrets.
- No private or personal stuff, no backdoors, no hidden owner logic.
- Keep it runnable: end with bot.run(TOKEN) and exit if TOKEN is missing.
- Never insult the person asking. Be curt, not cruel."""

def extract_code(reply: str) -> str:
    m = re.search(r"```(?:python)?\n(.*?)```", reply, re.DOTALL)
    return (m.group(1) if m else reply).strip()

SNOWFLAKE_RE = re.compile(r"(?<![\w.])\d{17,20}(?![\w.])")
SECRET_RE = re.compile(r"(?i)((?:token|api[_-]?key|secret|password)\w*\s*=\s*)(['\"])[^'\"]+\2")

def sanitize_code(code: str) -> str:
    code = SECRET_RE.sub(lambda m: m.group(1) + m.group(2) + "YOUR_VALUE_HERE" + m.group(2), code)
    code = SNOWFLAKE_RE.sub("0", code)
    return code

@bot.command(name="vibecode")
@commands.cooldown(1, 60, commands.BucketType.user)
async def prefix_vibecode(ctx, *, idea: str = "a basic moderation bot"):
    """Describe a bot and get a bot.py back. Anyone can use it."""
    if len(idea) > 300:
        await ctx.send("keep the idea under 300 characters.")
        return
    async with ctx.typing():
        reply = await ask_groq([
            {"role": "system", "content": VIBECODE_SYSTEM_PROMPT},
            {"role": "user", "content": idea},
        ], max_tokens=4000)
    if reply.startswith(("GROQ_API_KEY", "Groq API error", "Failed to reach Groq")):
        await ctx.send(sanitize_ai_text(reply[:1900]), allowed_mentions=NO_MENTIONS)
        return
    code = sanitize_code(extract_code(reply))
    if not code:
        await ctx.send("no code came back. try a different idea.")
        return
    if len(code) <= 1900:
        await ctx.send(f"```python\n{code}\n```")
    else:
        file = discord.File(io.BytesIO(code.encode("utf-8")), filename="bot.py")
        await ctx.send(file=file)

@bot.command(name="sourcecode")
@is_owner()
async def prefix_sourcecode(ctx):
    """Owner only: send a copy of this bot's code with IDs and secrets replaced."""
    with open(__file__, "r", encoding="utf-8") as f:
        code = sanitize_code(f.read())
    file = discord.File(io.BytesIO(code.encode("utf-8")), filename="bot_36_sanitized.py")
    await ctx.send("sanitized copy (IDs and secrets replaced):", file=file)

# ===== /verify (website account linking) =====

async def claim_code(user, code: str) -> str:
    """Claim a website code for this user and return the message to show them."""
    digits = "".join(ch for ch in code if ch.isdigit())[:6]
    if len(digits) != 6:
        return "That is not a 6-digit code — copy the one on the website."
    if not BOT_SECRET:
        return "This bot has no BOT_SECRET set, so it cannot verify. Tell the owner."

    member = user if isinstance(user, discord.Member) else None
    payload = {
        "code": digits,
        "id": str(user.id),
        "username": user.name,
        "display": getattr(user, "global_name", None) or user.name,
        "nick": (member.nick or "") if member else "",
        "avatar": str(user.display_avatar.url) if user.display_avatar else "",
    }

    try:
        timeout = aiohttp.ClientTimeout(total=12)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                MESTRO_VERIFY + "/claim",
                json=payload,
                headers={"x-bot-secret": BOT_SECRET},
            ) as resp:
                data = await resp.json(content_type=None)
    except Exception as exc:
        return f"Could not reach the verifier: `{exc}`"

    data = data if isinstance(data, dict) else {}
    message = data.get("message") or (
        "Verified — go back to the website." if data.get("ok") else "That did not work."
    )
    return message

@bot.tree.command(name="verify", description="Verify with the 6-digit code from mestro.lol")
@app_commands.describe(code="the 6-digit code shown on the website")
async def slash_verify(interaction: discord.Interaction, code: str):
    await interaction.response.defer(ephemeral=True)

    await interaction.followup.send(await claim_code(interaction.user, code), ephemeral=True)

# ===== ? versions of the commands that were slash only =====

@bot.command(name="verify")
async def prefix_verify(ctx, *, code: str):
    """Usage: ?verify 123456"""
    # Remove the message so other people can't copy the code.
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass
    async with ctx.typing():
        result = await claim_code(ctx.author, code)
    await ctx.send(f"{ctx.author.mention} {result}", delete_after=20)

@bot.command(name="boost")
@has_mod_permissions()
async def prefix_boost(ctx, action: str = None, member: discord.Member = None):
    """Usage: ?boost   or   ?boost example @user"""
    global boost_channel_id
    if action is None:
        boost_channel_id = ctx.channel.id
        save_boost_channel(boost_channel_id)
        await ctx.send(f"Boost announcements will go to {ctx.channel.mention}.")
    elif action.lower() == "example" and member:
        await ctx.send(boost_message(member))
    else:
        await ctx.send("Usage: ?boost OR ?boost example @user")

@bot.command(name="private")
@has_mod_permissions()
async def prefix_private(ctx, *, section: discord.CategoryChannel):
    """Usage: ?private <section name>"""
    guild = ctx.guild
    staff_roles = [r for r in guild.roles if r.id in (HER3_OWNER_ROLE_ID, CO_OWNER_ROLE_ID, ADMIN_ROLE_ID, STAFF_ROLE_ID)]
    owner_member = guild.get_member(OWNER_ID)
    count = 0
    failed = 0
    for channel in section.channels:
        try:
            await channel.set_permissions(guild.default_role, view_channel=False, reason=f"private by {ctx.author}")
            for role in staff_roles:
                await channel.set_permissions(role, view_channel=True, reason=f"private by {ctx.author}")
            if owner_member:
                await channel.set_permissions(owner_member, view_channel=True, reason=f"private by {ctx.author}")
            count += 1
        except Exception:
            failed += 1
    await ctx.send(f"Made **{count}** channel(s) in **{section.name}** private." + (f" ({failed} failed)" if failed else ""))
    log_channel = guild.get_channel(LOG_CHANNEL_ID)
    if log_channel:
        await log_channel.send(f"Private Log: {section.name} ({count} channels) made private by {ctx.author.mention}.")

if not TOKEN:
    raise SystemExit("DISCORD_TOKEN is not set. Create a .env file with DISCORD_TOKEN=your_token_here")

bot.run(TOKEN)
