"""
telegram_bot.py
Registration Bot — handles ONLY account registration.
Uses TELEGRAM_REG_BOT_TOKEN (a SEPARATE bot from OpenClaw's chat bot).

This bot:
1. /start — collects phone number via contact button
2. /register — submits phone to backend (no pairing code needed)
3. /status — checks registration status

DO NOT use the same token as OpenClaw's chat bot.
Set TELEGRAM_REG_BOT_TOKEN in .env for this bot.
"""

import os
import logging
import requests
from telegram import Update, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    ContextTypes, filters
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ── IMPORTANT: This uses the REGISTRATION bot token, NOT the OpenClaw chat bot token ──
TELEGRAM_TOKEN = os.getenv("TELEGRAM_REG_BOT_TOKEN")
if not TELEGRAM_TOKEN:
    raise ValueError(
        "TELEGRAM_REG_BOT_TOKEN is not set.\n"
        "Create a second Telegram bot via @BotFather and set TELEGRAM_REG_BOT_TOKEN in .env.\n"
        "Do NOT reuse the same token as OpenClaw's chat bot."
    )

BACKEND_URL   = os.getenv("BACKEND_URL", "http://localhost:8000")
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "openclaw-admin-secret")


# ── Helpers ────────────────────────────────────────────────────────────────────

def call_backend(method: str, path: str, **kwargs) -> dict:
    headers = kwargs.pop("headers", {})
    headers["x-api-key"] = ADMIN_API_KEY
    try:
        resp = getattr(requests, method)(
            f"{BACKEND_URL}{path}",
            headers=headers,
            timeout=10,
            **kwargs
        )
        return resp.json()
    except Exception as e:
        logger.error(f"Backend error: {e}")
        return {"success": False, "message": "Backend connection failed"}


def check_user_status(telegram_id: int) -> dict:
    try:
        resp = requests.get(
            f"{BACKEND_URL}/user/{telegram_id}",
            timeout=10
        )
        if resp.status_code == 200:
            return resp.json()
        return None
    except Exception:
        return None


# ── Command Handlers ───────────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /start — Entry point. Asks user to share phone number.
    """
    user = update.effective_user
    telegram_id = user.id

    # Check if already registered
    existing = check_user_status(telegram_id)
    if existing and existing.get("success"):
        u = existing["user"]
        if u["status"] == "active":
            await update.message.reply_text(
                f"✅ Welcome back, *{u['full_name'] or user.first_name}*!\n\n"
                f"Your role: *{u['role'].upper()}*\n\n"
                f"Your account is active. Go to the *OpenClaw assistant bot* to start chatting.",
                parse_mode="Markdown"
            )
            return
        elif u["status"] == "pending":
            await update.message.reply_text(
                "⏳ Your registration is *pending admin approval*.\n\n"
                "You will be notified here once your account is activated.\n\n"
                "Please wait — this usually takes a few minutes.",
                parse_mode="Markdown"
            )
            return

    # New user flow
    keyboard = [[KeyboardButton("📱 Share My Phone Number", request_contact=True)]]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

    await update.message.reply_text(
        f"👋 Welcome to the *OpenClaw Registration Bot*!\n\n"
        f"This bot handles *account registration only*.\n"
        f"Once approved, you will use a separate bot to chat with the assistant.\n\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"*Step 1 of 2:* Share your phone number\n\n"
        f"Tap the button below to share your registered phone number.\n"
        f"Your number must exist in our telecom system.",
        parse_mode="Markdown",
        reply_markup=reply_markup
    )


async def handle_contact(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles phone number shared via contact button."""
    contact = update.message.contact
    phone = contact.phone_number.replace("+", "").replace(" ", "")
    context.user_data["phone_number"] = phone

    await update.message.reply_text(
        f"✅ Phone number received: *{phone}*\n\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"*Last step:* Submit your registration\n\n"
        f"Type `/register` to send your registration request to the admin.\n\n"
        f"Once approved, you will be notified here and can start chatting on the OpenClaw assistant bot.",
        parse_mode="Markdown"
    )


async def register(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /register
    Submits registration request to backend using the phone number already shared.
    No pairing code needed.
    """
    user = update.effective_user
    telegram_id = user.id

    phone = context.user_data.get("phone_number")

    if not phone:
        await update.message.reply_text(
            "⚠️ I don't have your phone number yet.\n\n"
            "Please use /start first and share your phone number, then send /register.",
            parse_mode="Markdown"
        )
        return

    await update.message.reply_text("⏳ Submitting your registration request...")

    result = call_backend("post", "/register", json={
        "telegram_id": telegram_id,
        "telegram_username": user.username,
        "phone_number": phone,
    })

    if result.get("success"):
        name = result.get("customer_name", user.first_name)
        await update.message.reply_text(
            f"✅ *Registration submitted successfully!*\n\n"
            f"Name: *{name}*\n"
            f"Phone: *{phone}*\n"
            f"Status: *Pending admin approval*\n\n"
            f"You will be notified here once your account is activated.",
            parse_mode="Markdown"
        )
    else:
        detail = result.get("detail", result)
        if isinstance(detail, dict):
            msg = detail.get("message", "Registration failed")
            code = detail.get("code", "")
        else:
            msg = str(detail)
            code = ""

        emoji = "❌"
        if code == "ALREADY_REGISTERED":
            emoji = "✅"
        elif code == "PENDING_APPROVAL":
            emoji = "⏳"
        elif code == "PHONE_NOT_FOUND":
            emoji = "🚫"

        await update.message.reply_text(
            f"{emoji} *{msg}*",
            parse_mode="Markdown"
        )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/status — Check registration status."""
    telegram_id = update.effective_user.id
    result = check_user_status(telegram_id)

    if not result or not result.get("success"):
        await update.message.reply_text(
            "You are not registered yet. Use /start to begin registration."
        )
        return

    u = result["user"]
    status_emoji = {"active": "✅", "pending": "⏳", "rejected": "❌", "suspended": "🚫"}.get(u["status"], "❓")

    await update.message.reply_text(
        f"{status_emoji} *Account Status*\n\n"
        f"Name: {u.get('full_name') or 'N/A'}\n"
        f"Phone: {u.get('phone_number')}\n"
        f"Role: {u.get('role') or 'Not assigned'}\n"
        f"Status: {u['status'].upper()}",
        parse_mode="Markdown"
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/help — Show available commands."""
    await update.message.reply_text(
        "*Available Commands*\n\n"
        "/start — Begin registration (share your phone number)\n"
        "/register — Submit your registration request\n"
        "/status — Check your registration status\n"
        "/help — Show this message",
        parse_mode="Markdown"
    )


async def notify_user(bot, telegram_id: int, message: str):
    """Utility to send notification to a user. Called externally by admin actions."""
    try:
        await bot.send_message(chat_id=telegram_id, text=message, parse_mode="Markdown")
    except Exception as e:
        logger.error(f"Failed to notify user {telegram_id}: {e}")


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()

    app.add_handler(CommandHandler("start",    start))
    app.add_handler(CommandHandler("register", register))
    app.add_handler(CommandHandler("status",   status))
    app.add_handler(CommandHandler("help",     help_cmd))
    app.add_handler(MessageHandler(filters.CONTACT, handle_contact))

    logger.info("Bot started. Listening for messages...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()