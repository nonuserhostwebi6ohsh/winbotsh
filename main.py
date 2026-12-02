"""
Telegram passcode giveaway bot - PUBLIC CHANNEL + PUBLIC CHAT version
- /newround (in DM with the bot) posts the announcement in your channel
- People guess in your public chat group by sending a 4-digit number (unlimited guesses)
- First correct guess wins, round closes instantly -> only ONE winner per round
- Winner's name is shown ONLY in a styled post in the channel; the group just gets "round closed"
- You get a DM with the winner's @ and ID, and you message the winner yourself
- People who /start the bot in DM also get a "someone won, check @shop" DM

Setup:
  pip install "python-telegram-bot>=20"
  export BOT_TOKEN="123456:ABC..."        # from @BotFather
  export OWNER_ID="123456789"             # your numeric ID (@userinfobot)
  export SHOP_USERNAME="yourusername"     # your @ without the @
  export CHANNEL_ID="@yourchannel"        # public channel (or -100... id)
  export GROUP_ID="-1001234567890"        # your public chat group id (use /chatid in the group)
  export GROUP_USERNAME="yourchatgroup"   # group @ without the @ (shown in announcements)
  python passcode_bot_public.py

Telegram setup:
  1. Add the bot as ADMIN in the channel (permission: post messages).
  2. Add the bot to the chat group and make it ADMIN (so it can read every message).
     Also in @BotFather: /setprivacy -> choose your bot -> Disable.
  3. Message the bot once in DM (/start) so it can DM you winner alerts.

Owner commands (DM the bot):
  /newround 4821        -> new round, random prize from PRIZES
  /newround 4821 50     -> new round, fixed $50
  /closeround           -> close round with no winner
  /status               -> current round info
  /chatid               -> (works in any chat) shows that chat's ID
  (the commands above work for the owner AND any admins you add)

Owner-only commands (DM the bot):
  /addadmin 123456789   -> make that Telegram user ID a bot admin
  /removeadmin 123456789
  /admins               -> list owner + admins
Admins get the same winner alerts as you. Everyone else can only play.
"""
import asyncio
import functools
import html
import logging
import os
import random
import re
import sqlite3
import time

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application, CommandHandler, ContextTypes, MessageHandler, filters,
)

TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
SHOP = os.environ.get("SHOP_USERNAME", "shopusername").lstrip("@")
_ch = os.environ["CHANNEL_ID"]
CHANNEL_ID = int(_ch) if _ch.lstrip("-").isdigit() else _ch
GROUP_ID = int(os.environ["GROUP_ID"])
GROUP_USERNAME = os.environ.get("GROUP_USERNAME", "").lstrip("@")

PRIZES = [20, 30, 50, 75, 100]   # random prize pool
SHOW_PRIZE = True                # announce the prize in the channel? (False = reveal only on win)
COOLDOWN_SECONDS = 1.0           # min gap between one user's guesses (guesses stay unlimited). 0 = off

ANON_ADMIN_ID = 1087968824        # "GroupAnonymousBot"
TELEGRAM_SERVICE_ID = 777000      # auto-forwards from the channel

logging.basicConfig(level=logging.INFO)
db = sqlite3.connect("bot.db", check_same_thread=False)
db.execute("""CREATE TABLE IF NOT EXISTS users(
    chat_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT)""")
db.execute("""CREATE TABLE IF NOT EXISTS round(
    id INTEGER PRIMARY KEY CHECK (id = 1),
    code TEXT, prize INTEGER, active INTEGER DEFAULT 0)""")
db.execute("INSERT OR IGNORE INTO round(id, code, prize, active) VALUES (1, '', 0, 0)")
db.execute("CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY)")
db.commit()

win_lock = asyncio.Lock()   # guarantees only ONE winner
last_guess = {}             # user_id -> timestamp (for cooldown)


def admin_ids():
    """Owner + every admin added with /addadmin."""
    return {OWNER_ID} | {r[0] for r in db.execute("SELECT user_id FROM admins")}


def admin_only(fn):
    """Owner and admins can run it; everyone else is silently ignored."""
    @functools.wraps(fn)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if update.effective_user and update.effective_user.id in admin_ids():
            return await fn(update, ctx)
    return wrapper


def owner_only(fn):
    """Only the owner can run it (used for managing admins)."""
    @functools.wraps(fn)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if update.effective_user and update.effective_user.id == OWNER_ID:
            return await fn(update, ctx)
    return wrapper


def mention(user):
    if user.username:
        return f"@{user.username}"
    return f'<a href="tg://user?id={user.id}">{html.escape(user.first_name or "Winner")}</a>'


# ---------------- user side ----------------
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    u = update.effective_user
    db.execute(
        """INSERT INTO users(chat_id, username, first_name) VALUES (?,?,?)
           ON CONFLICT(chat_id) DO UPDATE SET username=excluded.username,
           first_name=excluded.first_name""",
        (u.id, u.username, u.first_name),
    )
    db.commit()
    where = f"@{GROUP_USERNAME}" if GROUP_USERNAME else "the public chat"
    await update.message.reply_text(
        f"🎰 Guess the 4-digit passcode and win cash!\n\n"
        f"Send your guesses in {where}. Unlimited guesses, first correct one wins.\n"
        f"You'll get a message here when someone wins. Instructions for each round: @{SHOP}"
    )


async def guess(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user = msg.from_user
    if (
        not user or user.is_bot or msg.sender_chat or msg.is_automatic_forward
        or user.id in (ANON_ADMIN_ID, TELEGRAM_SERVICE_ID)
    ):
        return
    text = (msg.text or "").strip()
    if not re.fullmatch(r"\d{4}", text):
        return  # normal chat message, ignore

    now = time.monotonic()
    if COOLDOWN_SECONDS and now - last_guess.get(user.id, 0) < COOLDOWN_SECONDS:
        return
    last_guess[user.id] = now

    async with win_lock:
        code, prize, active = db.execute("SELECT code, prize, active FROM round WHERE id=1").fetchone()
        if not active or text != code:
            return  # wrong guess / no live round: stay silent (no group spam)
        # WINNER -> close the round immediately
        db.execute("UPDATE round SET active=0 WHERE id=1")
        db.commit()

    winner = mention(user)
    # 1) styled winner announcement in the CHANNEL (the only place the winner's name is shown)
    try:
        await ctx.bot.send_message(
            CHANNEL_ID,
            "🏆 <b>WE HAVE A WINNER!</b> 🏆\n"
            "━━━━━━━━━━━━━━━\n"
            f"👤 <b>Winner:</b> {winner}\n"
            f"💰 <b>Prize:</b> ${prize}\n"
            f"🔑 <b>Passcode:</b> <code>{text}</code>\n"
            "━━━━━━━━━━━━━━━\n"
            "🔒 This round is now closed.\n"
            f"📩 Next round? Check @{SHOP} for instructions.",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError as e:
        logging.warning("Channel post failed: %s", e)
    # 2) short, name-free pointer in the guessing group
    await msg.reply_text("🔒 Round closed! A winner was just announced in the channel.")
    # 3) notify the owner AND all admins (you / they message the winner)
    note = "" if user.username else "\n(⚠️ no @username — tap their name to open the chat)"
    for aid in admin_ids():
        try:
            await ctx.bot.send_message(
                aid,
                f"🏆 <b>WINNER!</b>\nUser: {winner}\nID: <code>{user.id}</code>\n"
                f"Prize: <b>${prize}</b>\nGuess: <code>{text}</code>{note}",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError as e:
            logging.warning("Could not DM admin %s (they must /start the bot first): %s", aid, e)
    # 4) tell everyone who started the bot in DM
    over = f"🚨 Someone just won the passcode game! Check @{SHOP} for instructions for the next one."
    await broadcast_dm(ctx, over, exclude={user.id})


async def broadcast_dm(ctx, text, exclude=frozenset()):
    skip = set(exclude) | admin_ids()
    for (cid,) in db.execute("SELECT chat_id FROM users").fetchall():
        if cid in skip:
            continue
        try:
            await ctx.bot.send_message(cid, text)
        except TelegramError:
            pass
        await asyncio.sleep(0.05)  # stay under Telegram rate limits


# ---------------- admin commands (owner + added admins) ----------------
@admin_only
async def newround(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    args = ctx.args
    if not args or not re.fullmatch(r"\d{4}", args[0]):
        await update.message.reply_text("Usage: /newround 4821 [prize]")
        return
    prize = int(args[1]) if len(args) > 1 and args[1].isdigit() else random.choice(PRIZES)
    db.execute("UPDATE round SET code=?, prize=?, active=1 WHERE id=1", (args[0], prize))
    db.commit()

    where = f"@{GROUP_USERNAME}" if GROUP_USERNAME else "the chat group"
    prize_text = f"<b>${prize}</b>" if SHOW_PRIZE else "<b>a surprise cash amount</b>"
    try:
        await ctx.bot.send_message(
            CHANNEL_ID,
            "🎰 <b>PASSCODE GIVEAWAY</b> 🎰\n"
            "━━━━━━━━━━━━━━━\n"
            f"💰 <b>Prize:</b> {prize_text}\n"
            "🔐 <b>Passcode:</b> 4 digits (0000–9999)\n"
            "♾️ <b>Guesses:</b> unlimited\n"
            "━━━━━━━━━━━━━━━\n"
            f"👇 Send your guess in {where}\n"
            "⚡ First correct guess wins!\n\n"
            f"❓ Questions: @{SHOP}",
            parse_mode=ParseMode.HTML,
        )
        await update.message.reply_text(f"✅ Round live (code {args[0]}, ${prize}) and posted in the channel.")
    except TelegramError as e:
        await update.message.reply_text(
            f"✅ Round live (code {args[0]}, ${prize}) but the channel post FAILED: {e}\n"
            "Make sure the bot is an admin of the channel."
        )


@admin_only
async def closeround(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    db.execute("UPDATE round SET active=0 WHERE id=1")
    db.commit()
    await update.message.reply_text("Round closed.")


@admin_only
async def status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    code, prize, active = db.execute("SELECT code, prize, active FROM round WHERE id=1").fetchone()
    users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    await update.message.reply_text(
        f"Round: {'LIVE' if active else 'closed'}\nCode: {code}\nPrize: ${prize}\nDM subscribers: {users}"
    )


@admin_only
async def chatid(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Chat ID: {update.effective_chat.id}")


# ---------------- owner-only: manage admins ----------------
@owner_only
async def addadmin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args or not ctx.args[0].isdigit():
        await update.message.reply_text("Usage: /addadmin 123456789  (their numeric Telegram ID)")
        return
    uid = int(ctx.args[0])
    if uid == OWNER_ID:
        await update.message.reply_text("You're already the owner.")
        return
    db.execute("INSERT OR IGNORE INTO admins(user_id) VALUES (?)", (uid,))
    db.commit()
    await update.message.reply_text(
        f"✅ {uid} is now an admin.\nAsk them to send /start to the bot so they receive winner alerts."
    )
    try:
        await ctx.bot.send_message(uid, "✅ You've been added as an admin. Commands: /newround /closeround /status")
    except TelegramError:
        pass  # they haven't started the bot yet


@owner_only
async def removeadmin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args or not ctx.args[0].isdigit():
        await update.message.reply_text("Usage: /removeadmin 123456789")
        return
    cur = db.execute("DELETE FROM admins WHERE user_id=?", (int(ctx.args[0]),))
    db.commit()
    await update.message.reply_text("✅ Admin removed." if cur.rowcount else "That ID isn't an admin.")


@owner_only
async def listadmins(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    rows = [str(r[0]) for r in db.execute("SELECT user_id FROM admins")]
    await update.message.reply_text(
        f"👑 Owner: {OWNER_ID}\n🛡 Admins: " + (", ".join(rows) if rows else "none")
    )


def main():
    app = Application.builder().token(TOKEN).build()
    dm = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("newround", newround, filters=dm))
    app.add_handler(CommandHandler("closeround", closeround, filters=dm))
    app.add_handler(CommandHandler("status", status, filters=dm))
    app.add_handler(CommandHandler("chatid", chatid))
    app.add_handler(CommandHandler("addadmin", addadmin, filters=dm))
    app.add_handler(CommandHandler("removeadmin", removeadmin, filters=dm))
    app.add_handler(CommandHandler("admins", listadmins, filters=dm))
    app.add_handler(MessageHandler(
        filters.Chat(GROUP_ID) & filters.TEXT & ~filters.COMMAND & filters.UpdateType.MESSAGE,
        guess,
    ))
    app.run_polling()


if __name__ == "__main__":
    main()
