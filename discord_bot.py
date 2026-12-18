#!/usr/bin/env python3
"""
discord_bot.py  --  The same date-range queries as bot.py, as Discord slash
commands.

    /sales  period:last week
    /items  period:yesterday
    /weekly
    /history

Slash commands rather than "!sales" messages: they need no privileged
Message Content intent, Discord suggests them as you type, and every one is
acknowledged straight away, so a 30-second scrape never looks like silence.

Setup: create an application at discord.com/developers, add a Bot, copy its
token into DISCORD_BOT_TOKEN, and invite it with the "bot" and
"applications.commands" scopes plus Send Messages / Attach Files. Put the
channel it should answer in into DISCORD_CHANNEL_ID (Developer Mode on, then
right-click the channel > Copy Channel ID). The same two values let notify.py
post the scheduled digests through this bot.

SECURITY
--------
This answers with live business revenue. Commands are only honoured in the
channel(s) listed in DISCORD_CHANNEL_ID; anywhere else gets a private "not
here" and a log line. Lock the channel itself down to the people who should
see the numbers -- the bot cannot tell who can read the channel.

Run as a long-lived service (systemd unit silver-discord.service).
"""

from __future__ import annotations

import asyncio
import csv
import html
import logging
import os
import re
import sys
from datetime import date, timedelta

import discord
from discord import app_commands

import bot as tg            # parse_range: one date grammar for both bots
import notify
import silver_report as sr

log = logging.getLogger("silver.discord")

PERIODS = ["today", "yesterday", "this week", "last week", "last 7 days",
           "last 30 days", "this month", "last month", "ytd", "last year",
           "2026-10-01 to 2026-10-15", "2026-10"]

HELP = """**Sales bot** -- both shops, numbers straight from Silver.

`/sales [period]` -- gross, net, tax, tickets, and each employee's net sales
`/items [period]` -- best sellers per shop, plus a spreadsheet of every item
`/weekly [week_ending]` -- the Sunday report on demand (Mon-Sun)
`/history` -- the last week of nightly totals already on file

Periods: `today` `yesterday` `this week` `last week` `last 10 days`
`this month` `last month` `january` `2026-10` `ytd`
`2026-10-01 to 2026-10-15`

A pull takes 20-60 seconds. One runs at a time; others wait their turn."""

intents = discord.Intents.none()
intents.guilds = True       # enough to see which servers to register commands in
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)

# One portal session at a time. Two scrapes logging in to the same store
# account at once is untested territory -- queue them instead.
PORTAL = asyncio.Lock()


def allowed_channels() -> set[int]:
    out = set()
    for c in notify._env_list("DISCORD_CHANNEL_ID"):
        try:
            out.add(int(c))
        except ValueError:
            log.error("DISCORD_CHANNEL_ID entry %r is not a channel id", c)
    return out


async def gate(interaction: discord.Interaction) -> bool:
    """True if this channel may use the bot; otherwise answer privately."""
    if interaction.channel_id in allowed_channels():
        return True
    log.warning("refused /%s from %s in channel %s",
                interaction.command.name if interaction.command else "?",
                interaction.user, interaction.channel_id)
    await interaction.response.send_message(
        "This bot only answers in its own channel.", ephemeral=True)
    return False


async def say(interaction: discord.Interaction, content: str = "",
              file: discord.File | None = None) -> None:
    """
    Follow up on a deferred command. The follow-up token lasts 15 minutes; a
    pull that queued behind a long one can outlive it, so fall back to a
    plain channel message.
    """
    kw = {"allowed_mentions": discord.AllowedMentions.none()}
    if file is not None:
        kw["file"] = file
    try:
        await interaction.followup.send(content or discord.utils.MISSING, **kw)
    except (discord.NotFound, discord.HTTPException) as e:
        log.warning("follow-up failed (%s) -- posting to the channel", e)
        await interaction.channel.send(content or None, **kw)


async def say_report(interaction: discord.Interaction, subject: str,
                     body: str) -> None:
    for chunk in notify._discord_chunks(subject, body):
        await say(interaction, chunk)


def html_to_discord(text: str) -> str:
    """build_items_digest writes Telegram HTML; turn it into Discord markdown."""
    text = re.sub(r"</?pre>", "```", text)
    text = re.sub(r"</?b>", "**", text)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text)


def parse_period(period: str) -> tuple[date, date, str] | str:
    """(start, end, label), or an error message to show instead."""
    phrase = (period or "today").strip()
    parsed = tg.parse_range(phrase, date.today())
    if not parsed:
        return (f"Couldn't read `{phrase}` as a date range. Try `last week`, "
                f"`last 10 days`, `october` or `2026-10-01 to 2026-10-15`.")
    if parsed[0] > date.today():
        return "That range is in the future."
    return parsed


async def period_autocomplete(interaction: discord.Interaction,
                              current: str) -> list[app_commands.Choice[str]]:
    cur = current.lower().strip()
    hits = [p for p in PERIODS if cur in p] or ([current] if current else [])
    return [app_commands.Choice(name=p, value=p) for p in hits[:25]]


async def run_locked(interaction: discord.Interaction, fn, *args):
    """Run a blocking scrape in a worker thread, one at a time."""
    if PORTAL.locked():
        await say(interaction, "Another pull is running -- yours is next.")
    async with PORTAL:
        return await asyncio.to_thread(fn, *args)


# ---------------------------------------------------------------------------
#  Blocking work (runs in a thread -- Playwright's sync API cannot run on the
#  event loop's own thread)
# ---------------------------------------------------------------------------

def _pull_sales(start: date, end: date, label: str) -> tuple[str, str]:
    results = []
    for store in sr.get_stores():
        try:
            results.append(sr.run_store(store, start, end, headless=True))
        except Exception as e:
            log.error("sales: %s failed: %s", store.name, e)
            results.append(sr.StoreResult(
                store=store.name, business_day=f"{start}..{end}",
                ok=False, error=f"{type(e).__name__}: {e}"))
    # Like bot.py, ad-hoc pulls never write history: those files hold one row
    # per store per DAY, and a range aggregate would corrupt every total.
    subject, _short, long_body = sr.build_digest(results, start, label=label)
    if not all(r.ok for r in results):
        subject = "[CHECK] " + subject
    return subject, long_body


def _pull_items(start: date, end: date, label: str):
    results = []
    for store in sr.get_stores():
        try:
            results.append(sr.run_store_items(store, start, end, headless=True))
        except Exception as e:
            log.error("items: %s failed: %s", store.name, e)
            results.append(sr.StoreResult(
                store=store.name, business_day=f"{start}..{end}",
                ok=False, error=f"{type(e).__name__}: {e}"))
    subject, body = sr.build_items_digest(results, label)
    return subject, body, sr.write_items_file(results, start, end)


# ---------------------------------------------------------------------------
#  Commands
# ---------------------------------------------------------------------------

@tree.command(name="sales", description="Sales for any period, both shops, "
                                        "with each employee's net")
@app_commands.describe(period="today, yesterday, last week, last 10 days, "
                              "this month, 2026-10-01 to 2026-10-15 ...")
@app_commands.autocomplete(period=period_autocomplete)
async def sales_cmd(interaction: discord.Interaction, period: str = "today"):
    if not await gate(interaction):
        return
    parsed = parse_period(period)
    if isinstance(parsed, str):
        await interaction.response.send_message(parsed, ephemeral=True)
        return
    start, end, label = parsed
    await interaction.response.defer(thinking=True)
    log.info("/sales %r from %s", period, interaction.user)
    subject, body = await run_locked(interaction, _pull_sales, start, end, label)
    await say_report(interaction, subject, body)


@tree.command(name="items", description="Best sellers per shop, plus a "
                                        "spreadsheet of every item")
@app_commands.describe(period="today, yesterday, last week, last 7 days, "
                              "this month ...")
@app_commands.autocomplete(period=period_autocomplete)
async def items_cmd(interaction: discord.Interaction, period: str = "today"):
    if not await gate(interaction):
        return
    parsed = parse_period(period)
    if isinstance(parsed, str):
        await interaction.response.send_message(parsed, ephemeral=True)
        return
    start, end, label = parsed
    await interaction.response.defer(thinking=True)
    log.info("/items %r from %s", period, interaction.user)
    subject, body, sheet = await run_locked(interaction, _pull_items,
                                            start, end, label)
    for chunk in _split(html_to_discord(body)):
        await say(interaction, chunk)
    if sheet:
        await say(interaction, f"Every item sold, {label}",
                  file=discord.File(str(sheet)))


@tree.command(name="weekly", description="The Sunday report on demand: staff "
                                         "net per shop, combined, item sheet")
@app_commands.describe(week_ending="A date in the week you want (YYYY-MM-DD); "
                                   "blank = the last full Mon-Sun week")
async def weekly_cmd(interaction: discord.Interaction, week_ending: str = ""):
    if not await gate(interaction):
        return
    # Blank means the last full week; a date means the Mon-Sun week holding it.
    if not week_ending.strip():
        end = sr.last_sunday(date.today())
    else:
        try:
            when = date.fromisoformat(week_ending.strip())
        except ValueError:
            await interaction.response.send_message(
                "Give the date as YYYY-MM-DD, e.g. 2026-10-25.", ephemeral=True)
            return
        end = when + timedelta(days=6 - when.weekday())
    if end > date.today():
        await interaction.response.send_message(
            "That week hasn't finished yet -- try `/sales this week`.",
            ephemeral=True)
        return
    await interaction.response.defer(thinking=True)
    log.info("/weekly %s from %s", end, interaction.user)
    subject, body, _ok, sheet = await run_locked(
        interaction, sr.weekly_report, end, True)
    await say_report(interaction, subject, body)
    if sheet:
        await say(interaction, "Item sales, both shops",
                  file=discord.File(str(sheet)))


@tree.command(name="history", description="The last week of nightly totals "
                                          "already on file")
async def history_cmd(interaction: discord.Interaction):
    if not await gate(interaction):
        return
    if not sr.HISTORY.exists():
        await interaction.response.send_message(
            "No history file yet -- it fills up as the nightly job runs.")
        return
    with sr.HISTORY.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    days = sorted({r["business_day"] for r in rows})[-7:]
    lines = [f"{'Day':<11}{'Store':<10}{'Gross':>10}{'Net':>10}"]
    for d in days:
        for r in (r for r in rows if r["business_day"] == d):
            g, n = sr.to_float(r.get("gross_sales", "")), sr.to_float(r.get("net_sales", ""))
            lines.append(f"{d:<11}{r['store'][:9]:<10}"
                         f"{f'${g:,.2f}' if g is not None else '?':>10}"
                         f"{f'${n:,.2f}' if n is not None else '?':>10}")
    await interaction.response.send_message(
        notify._discord_chunks("Nightly totals on file", "\n".join(lines))[0],
        allowed_mentions=discord.AllowedMentions.none())


@tree.command(name="help", description="What this bot can do")
async def help_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(HELP, ephemeral=True)


def _split(text: str, limit: int = notify.DISCORD_LIMIT) -> list[str]:
    """Split pre-formatted markdown on line boundaries without breaking a
    ``` block: a chunk that ends inside one is closed and the next reopened."""
    out, cur, open_block = [], "", False
    for line in text.splitlines():
        if len(cur) + len(line) + 8 > limit and cur:
            out.append(cur + ("\n```" if open_block else ""))
            cur = "```\n" if open_block else ""
        cur += line + "\n"
        open_block ^= line.count("```") % 2 == 1
    if cur.strip():
        out.append(cur)
    return out


@tree.error
async def on_command_error(interaction: discord.Interaction,
                           error: app_commands.AppCommandError):
    log.error("command failed: %r", error, exc_info=error)
    msg = f"That failed: {type(error.__cause__ or error).__name__}. Check the bot log."
    try:
        if interaction.response.is_done():
            await say(interaction, msg)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except Exception:
        pass


@client.event
async def on_ready():
    # Registered per server rather than globally: per-server commands appear
    # immediately, global ones can take up to an hour.
    for guild in client.guilds:
        tree.copy_global_to(guild=guild)
        synced = await tree.sync(guild=guild)
        log.info("commands registered in %s: %s", guild.name,
                 ", ".join(c.name for c in synced))
    log.info("discord bot %s up; answering only in channel(s) %s",
             client.user, ", ".join(map(str, sorted(allowed_channels()))))


def main() -> int:
    sr.setup_logging(sr.DATA / "discord_bot.log")
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        log.critical("DISCORD_BOT_TOKEN is not set -- nothing to log in with")
        return 1
    if not allowed_channels():
        log.critical("DISCORD_CHANNEL_ID is not set -- refusing to start. "
                     "Without it the bot would answer in any channel.")
        return 1
    client.run(token, log_handler=None)   # use the logging set up above
    return 0


if __name__ == "__main__":
    sys.exit(main())
