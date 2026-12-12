import asyncio
import json
import os
import re
import time
from io import BytesIO
from PIL import Image, ImageEnhance, ImageOps
from telegram import InputMediaPhoto, InputMediaVideo, Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

try:
    import pytesseract
    HAS_OCR = True
except ImportError:
    HAS_OCR = False

BOT_TOKEN = os.getenv("BOT_TOKEN", "9121946303:AAFw5G1kMfghS9fAzAQdkZMNmtpTWl8l3Kc")
ADMIN_ID = 6346843948
PRIVATE_CHANNEL_ID = -1005690313640
QR_IMAGE_PATH = "upi_qr.jpg"
COURSE_PRICE = "99"
TARGET_AMOUNT = float(COURSE_PRICE)
APPROVE_CLEANUP_DELAY_SECONDS = 7200  # 2 ghante baad approved/custom msg auto-delete
CONFIG_FILE = "bot_config.json"

# Reject wale customer ke liye reminder intervals (seconds):
# 1st: 5 min (300s) -> 2nd: 20 min (1200s) -> 3rd: 1 hour (3600s) -> 4th+: every 4 hours (14400s)
REJECT_REMINDER_STEPS = [300, 1200, 3600, 14400]

APPROVE_2_MESSAGE = (
    "✅ Aapka ₹99 payment screenshot mil gaya hai!\n"
    "Aapke screenshot ko verify karte hi link mil jayegi — kripya panic na karein.\n\n"
    "⏳ Your ₹99 payment screenshot is received; your access link will be sent as soon as it is verified."
)

DEFAULT_START_TEXT = (
    "🔥 BIGGEST VIRAL VIDEO BUNDLE 🔥\n"
    "🔞 VVIP MEGA COLLECTION 2026 🔞\n"
    "✨ ALL PREMIUM CATEGORIES:\n\n"
    "Latest 10,000+ Desi Hindi Videos 🥵\n\n"
    "🔸 MOM-SON \n"
    "🔸 DESI BHABHI \n"
    "🔸 INSTAGR@M LEAKS\n"
    "🔸 BR@THER-SISTER \n"
    "🔸 AUNTY-P*RN \n"
    "🔸 COLLEGE ROM@NCE \n"
    "🔸 Aunty & Housewife \n\n"
    "Lifetime Access / Free Update\n\n"
    "💎 FULL ACCESS ONLY AT: ₹99/- ✅"
)

bot_config = {
    "start_text": DEFAULT_START_TEXT,
    "media_items": [],  # [{"type": "photo"|"video", "file_id": "..."}]
}

orders = {}
awaiting_screenshot = set()
admin_pending_reject = {}  # {admin_id: target_user_id}
admin_pending_approve_msg = {}  # {admin_id: target_user_id}

# Album / batch state
active_media_group_id = None
pending_media_batch = {
    "items": [],
    "task": None,
    "chat_id": None,
    "caption_text": "",
    "append": False,
}


def format_amount(val: float) -> str:
    return f"{val:.2f}".rstrip("0").rstrip(".")


def build_check_payment_message() -> str:
    return (
        f"📸 Apna payment screenshot yahan bhejein (jisme ₹{COURSE_PRICE} paid dikh raha ho).\n\n"
        "Hamara system isko automatically verify karta hai — access turant unlock ho jata hai.\n\n"
        f"📸 Send your payment screenshot here (the one showing ₹{COURSE_PRICE} paid).\n\n"
        "Our system verifies it automatically — access unlocks instantly."
    )


def build_wrong_amount_message(detected_amount: float) -> str:
    detected_str = format_amount(detected_amount)
    return (
        f"❌ Aapke screenshot mein ₹{detected_str} dikh raha hai, lekin is order ke liye exact ₹{COURSE_PRICE} chahiye.\n\n"
        f"QR scan karke exact ₹{COURSE_PRICE} pay karein, phir UPI app ki success screen ka screenshot bhejein — access turant unlock ho jayega.\n\n"
        f"❌ Your screenshot shows ₹{detected_str} but this order needs exactly ₹{COURSE_PRICE}.\n\n"
        f"Pay exactly ₹{COURSE_PRICE} by scanning the QR, then send the success screen from your UPI app — access unlocks instantly."
    )


def build_order_id() -> str:
    ts_part = int(time.time() * 1000) % 10000000000000
    return f"OD{ADMIN_ID}T{ts_part}"


def build_qr_caption(order_id: str) -> str:
    return (
        "Main Bundle\n\n"
        f"💰 Amount: ₹{COURSE_PRICE} (pay this exact amount)\n"
        f"🧾 Order: {order_id}\n\n"
        "Scan with any UPI app.\n"
        "On this same phone? Screenshot the QR → open UPI app → Scan → upload from gallery.\n"
        "⏳ Valid for 10 minutes\n\n"
        "✅ After paying, tap Check Payment and send your payment screenshot — our system verifies it automatically and unlocks access instantly."
    )


async def safe_delete_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int | None):
    if not message_id:
        return
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


def load_config():
    global bot_config
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                if data.get("start_text"):
                    bot_config["start_text"] = data["start_text"]

                items = []
                if isinstance(data.get("media_items"), list):
                    for item in data["media_items"]:
                        if isinstance(item, dict) and item.get("type") in ("photo", "video") and item.get("file_id"):
                            items.append({"type": item["type"], "file_id": item["file_id"]})
                elif data.get("media_type") in ("photo", "video") and data.get("media_file_id"):
                    items.append({"type": data["media_type"], "file_id": data["media_file_id"]})

                bot_config["media_items"] = items
        except Exception:
            pass


def save_config():
    tmp_file = f"{CONFIG_FILE}.tmp"
    try:
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(bot_config, f, ensure_ascii=False, indent=2)
        os.replace(tmp_file, CONFIG_FILE)
    except Exception:
        if os.path.exists(tmp_file):
            try:
                os.remove(tmp_file)
            except Exception:
                pass


def cancel_reminder_job(context: ContextTypes.DEFAULT_TYPE, user_id: int):
    job_name = f"reminder_{user_id}"
    if context.job_queue:
        for job in context.job_queue.get_jobs_by_name(job_name):
            job.schedule_removal()


def get_reject_delay_for_step(step_index: int) -> int:
    if step_index < len(REJECT_REMINDER_STEPS):
        return REJECT_REMINDER_STEPS[step_index]
    return REJECT_REMINDER_STEPS[-1]


def schedule_reject_reminder(context: ContextTypes.DEFAULT_TYPE, user_id: int, step_index: int = 0):
    cancel_reminder_job(context, user_id)
    order = orders.get(user_id)
    if not order or order.get("status") != "rejected":
        return

    delay = get_reject_delay_for_step(step_index)
    if context.job_queue:
        context.job_queue.run_once(
            send_waiting_reminder,
            when=delay,
            data={"user_id": user_id, "step": step_index},
            name=f"reminder_{user_id}",
        )


def cancel_approved_cleanup_job(context: ContextTypes.DEFAULT_TYPE, user_id: int):
    job_name = f"approved_cleanup_{user_id}"
    if context.job_queue:
        for job in context.job_queue.get_jobs_by_name(job_name):
            job.schedule_removal()


async def cleanup_approved_customer_messages(context: ContextTypes.DEFAULT_TYPE):
    job_data = context.job.data or {}
    user_id = job_data.get("user_id")
    if not user_id:
        return

    order = orders.get(user_id)
    if not order:
        return

    msg_ids = [
        order.get("qr_msg_id"),
        order.get("check_msg_id"),
        order.get("screenshot_msg_id"),
        order.get("status_msg_id"),
        order.get("approve_msg_id"),
        order.get("approve_custom_msg_id"),
        order.get("last_reminder_msg_id"),
    ]
    for mid in msg_ids:
        await safe_delete_message(context, user_id, mid)

    order["qr_msg_id"] = None
    order["check_msg_id"] = None
    order["screenshot_msg_id"] = None
    order["status_msg_id"] = None
    order["approve_msg_id"] = None
    order["approve_custom_msg_id"] = None
    order["last_reminder_msg_id"] = None


def schedule_approved_cleanup(context: ContextTypes.DEFAULT_TYPE, user_id: int):
    cancel_approved_cleanup_job(context, user_id)
    if context.job_queue:
        context.job_queue.run_once(
            cleanup_approved_customer_messages,
            when=APPROVE_CLEANUP_DELAY_SECONDS,
            data={"user_id": user_id},
            name=f"approved_cleanup_{user_id}",
        )


def parse_amounts_from_text(text: str) -> list[float]:
    amounts = []

    for m in re.findall(r"(?:₹|rs\.?|inr)\s*[:\-]?\s*(\d+(?:\.\d{1,2})?)", text, flags=re.IGNORECASE):
        val = float(m)
        if 1.0 <= val <= 100000.0 and val not in amounts:
            amounts.append(val)

    for m in re.findall(r"\b(\d+\.\d{1,2})\b", text):
        val = float(m)
        if 1.0 <= val <= 100000.0 and val not in amounts:
            amounts.append(val)

    if not amounts:
        cleaned = re.sub(r"\b(?:utr|ref|txn|id|order|od)\b[^\n]*", "", text, flags=re.IGNORECASE)
        for m in re.findall(r"(?<!\d)(\d{1,5})(?!\d)", cleaned):
            val = float(m)
            if 1.0 <= val <= 50000.0 and val not in amounts:
                amounts.append(val)

    return amounts


def extract_amounts_from_image(image_bytes: bytes) -> list[float]:
    if not HAS_OCR:
        return []
    try:
        base_img = Image.open(BytesIO(image_bytes)).convert("L")
        w, h = base_img.size
        if max(w, h) < 1600:
            base_img = base_img.resize((w * 2, h * 2))

        variants = [
            ImageEnhance.Contrast(base_img).enhance(2.2),
            ImageEnhance.Contrast(ImageOps.invert(base_img)).enhance(2.2),
        ]

        collected = []
        for variant in variants:
            try:
                text = pytesseract.image_to_string(variant, config="--psm 6")
            except Exception:
                text = pytesseract.image_to_string(variant)
            for val in parse_amounts_from_text(text):
                if val not in collected:
                    collected.append(val)
        return collected
    except Exception:
        return []


async def send_bundle_offer(target_message, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton(f"🛒 Buy Now — ₹{COURSE_PRICE}", callback_data="buy_now")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    text = bot_config.get("start_text") or DEFAULT_START_TEXT
    items = bot_config.get("media_items") or []

    if items:
        media_group = []
        for item in items[:10]:
            if item["type"] == "photo":
                media_group.append(InputMediaPhoto(media=item["file_id"]))
            elif item["type"] == "video":
                media_group.append(InputMediaVideo(media=item["file_id"]))
        if media_group:
            await context.bot.send_media_group(
                chat_id=target_message.chat_id,
                media=media_group,
            )

    # Offer text + Buy Now button alag message mein taaki click par sirf offer text auto-delete ho
    await target_message.reply_text(
        text,
        reply_markup=reply_markup,
    )


async def grant_channel_access(context: ContextTypes.DEFAULT_TYPE, user_id: int, reply_target=None):
    existing = orders.get(user_id) or {}
    await safe_delete_message(context, user_id, existing.get("last_reminder_msg_id"))

    order = {
        "order_id": existing.get("order_id") or build_order_id(),
        "amount": COURSE_PRICE,
        "status": "verified",
        "screenshot_id": existing.get("screenshot_id"),
        "wrong_amount": None,
        "qr_msg_id": existing.get("qr_msg_id"),
        "check_msg_id": existing.get("check_msg_id"),
        "screenshot_msg_id": existing.get("screenshot_msg_id"),
        "status_msg_id": existing.get("status_msg_id"),
        "approve_msg_id": existing.get("approve_msg_id"),
        "approve_custom_msg_id": existing.get("approve_custom_msg_id"),
        "last_reminder_msg_id": None,
        "verified_at": int(time.time()),
    }
    orders[user_id] = order

    awaiting_screenshot.discard(user_id)
    admin_pending_reject.pop(ADMIN_ID, None)
    admin_pending_approve_msg.pop(ADMIN_ID, None)
    cancel_reminder_job(context, user_id)

    invite_link = await context.bot.create_chat_invite_link(
        chat_id=PRIVATE_CHANNEL_ID, member_limit=1
    )
    msg_text = f"🎉 Payment verify ho gaya! Channel join karo:\n{invite_link.invite_link}"
    if reply_target:
        sent_msg = await reply_target.reply_text(msg_text)
    else:
        sent_msg = await context.bot.send_message(chat_id=user_id, text=msg_text)

    if sent_msg:
        order["approve_msg_id"] = sent_msg.message_id

    # Approved customer ke messages 2 ghante baad auto-delete honge
    schedule_approved_cleanup(context, user_id)


async def send_reject_to_user(context: ContextTypes.DEFAULT_TYPE, user_id: int, reason: str):
    existing = orders.get(user_id) or {}
    orders[user_id] = {
        "order_id": existing.get("order_id") or build_order_id(),
        "amount": COURSE_PRICE,
        "status": "rejected",
        "screenshot_id": None,
        "wrong_amount": existing.get("wrong_amount"),
        "qr_msg_id": existing.get("qr_msg_id"),
        "check_msg_id": existing.get("check_msg_id"),
        "screenshot_msg_id": existing.get("screenshot_msg_id"),
        "status_msg_id": existing.get("status_msg_id"),
        "approve_msg_id": None,
        "approve_custom_msg_id": existing.get("approve_custom_msg_id"),
        "last_reminder_msg_id": existing.get("last_reminder_msg_id"),
    }

    awaiting_screenshot.discard(user_id)
    cancel_approved_cleanup_job(context, user_id)

    keyboard = [
        [InlineKeyboardButton(f"🛒 Buy Now — ₹{COURSE_PRICE}", callback_data="buy_now")]
    ]
    await context.bot.send_message(
        chat_id=user_id,
        text=(
            "❌ Payment Decline Ho Gaya\n\n"
            f"Reason: {reason}\n\n"
            "Dobara try karne ke liye neeche Buy Now dabayein ya sahi screenshot bhejein."
        ),
        reply_markup=InlineKeyboardMarkup(keyboard),
    )

    # Reject wale customer ke liye reminder sequence shuru: 5m -> 20m -> 1h -> har 4h
    schedule_reject_reminder(context, user_id, step_index=0)


async def send_waiting_reminder(context: ContextTypes.DEFAULT_TYPE):
    job_data = context.job.data or {}
    user_id = job_data.get("user_id")
    step_index = int(job_data.get("step", 0))
    if not user_id:
        return

    order = orders.get(user_id)
    # Sirf 'rejected' customer ke liye still-pending reminder chalega
    if not order or order.get("status") != "rejected":
        return

    # Pehle ka still-pending msg auto-delete karein
    prev_msg_id = order.get("last_reminder_msg_id")
    await safe_delete_message(context, user_id, prev_msg_id)

    keyboard = [
        [InlineKeyboardButton("💳 Buy Now", callback_data="buy_now")]
    ]
    sent_msg = await context.bot.send_message(
        chat_id=user_id,
        text="❌ Your payment was not completed and is still pending. Tap Buy Now to complete your order.",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    order["last_reminder_msg_id"] = sent_msg.message_id if sent_msg else None

    # Agla reminder schedule karein (5m -> 20m -> 1h -> every 4h)
    schedule_reject_reminder(context, user_id, step_index=step_index + 1)


async def _flush_media_batch(context: ContextTypes.DEFAULT_TYPE):
    global active_media_group_id
    await asyncio.sleep(2.2)
    new_items = list(pending_media_batch["items"])
    chat_id = pending_media_batch["chat_id"]
    caption_text = pending_media_batch["caption_text"]
    append_mode = pending_media_batch["append"]

    pending_media_batch["items"] = []
    pending_media_batch["task"] = None
    pending_media_batch["chat_id"] = None
    pending_media_batch["caption_text"] = ""
    pending_media_batch["append"] = False
    active_media_group_id = None

    if not new_items:
        return

    if append_mode:
        existing = list(bot_config.get("media_items") or [])
        existing.extend(new_items)
        bot_config["media_items"] = existing[:10]
    else:
        bot_config["media_items"] = new_items[:10]

    if caption_text:
        bot_config["start_text"] = caption_text
    save_config()

    total_count = len(bot_config["media_items"])
    if chat_id:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"✅ /start ke saath {total_count} photo/video save ho gayi!",
        )


async def queue_setmedia_item(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    media_type: str,
    file_id: str,
    append: bool = False,
):
    msg = update.message
    caption_text = ""
    if msg.caption:
        caption_parts = msg.caption.split(None, 1)
        if len(caption_parts) > 1 and caption_parts[1].strip():
            caption_text = caption_parts[1].strip()

    pending_media_batch["items"].append({"type": media_type, "file_id": file_id})
    pending_media_batch["chat_id"] = msg.chat_id
    pending_media_batch["append"] = append
    if caption_text:
        pending_media_batch["caption_text"] = caption_text

    if pending_media_batch["task"] and not pending_media_batch["task"].done():
        pending_media_batch["task"].cancel()

    pending_media_batch["task"] = asyncio.create_task(_flush_media_batch(context))


async def set_msg_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return

    raw_text = update.message.text or ""
    parts = raw_text.split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        await update.message.reply_text("Use karo:\n/setmsg Naya text yahan likho")
        return

    bot_config["start_text"] = parts[1].strip()
    save_config()
    await update.message.reply_text("✅ /start ka message text save ho gaya!")


async def set_media_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global active_media_group_id
    if update.effective_user.id != ADMIN_ID:
        return

    msg = update.message
    if context.args and context.args[0].lower() in ("clear", "reset"):
        await clear_media_cmd(update, context)
        return

    if msg.media_group_id:
        active_media_group_id = msg.media_group_id

    if msg.photo:
        await queue_setmedia_item(update, context, "photo", msg.photo[-1].file_id, append=False)
        return

    if msg.video:
        await queue_setmedia_item(update, context, "video", msg.video.file_id, append=False)
        return

    await msg.reply_text(
        "Ek ya multiple photo/video select karke caption mein /setmedia likh kar bhejo (optional mein naya offer text bhi saath likh sakte ho)."
    )


async def add_media_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global active_media_group_id
    if update.effective_user.id != ADMIN_ID:
        return

    msg = update.message
    if msg.media_group_id:
        active_media_group_id = msg.media_group_id

    if msg.photo:
        await queue_setmedia_item(update, context, "photo", msg.photo[-1].file_id, append=True)
        return

    if msg.video:
        await queue_setmedia_item(update, context, "video", msg.video.file_id, append=True)
        return

    await msg.reply_text(
        "Purani media mein aur photo/video jodne ke liye caption mein /addmedia likh kar bhejo."
    )


async def clear_media_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global active_media_group_id
    if update.effective_user.id != ADMIN_ID:
        return

    active_media_group_id = None
    pending_media_batch["items"] = []
    if pending_media_batch["task"] and not pending_media_batch["task"].done():
        pending_media_batch["task"].cancel()
    pending_media_batch["task"] = None

    bot_config["media_items"] = []
    save_config()
    await update.message.reply_text("✅ Photo/Video hata diya gaya hai. Ab sirf text aayega.")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_bundle_offer(update.message, context)


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = query.from_user
    data = query.data or ""

    if data == "buy_now":
        # Sirf offer text message ko auto-delete karo
        try:
            await query.message.delete()
        except Exception:
            try:
                await query.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass

        existing = orders.get(user.id) or {}
        await safe_delete_message(context, query.message.chat_id, existing.get("last_reminder_msg_id"))
        cancel_reminder_job(context, user.id)

        order_id = existing.get("order_id") or build_order_id()
        orders[user.id] = {
            "order_id": order_id,
            "amount": COURSE_PRICE,
            "status": "pending_screenshot",
            "screenshot_id": None,
            "wrong_amount": None,
            "qr_msg_id": None,
            "check_msg_id": None,
            "screenshot_msg_id": None,
            "status_msg_id": None,
            "approve_msg_id": None,
            "approve_custom_msg_id": None,
            "last_reminder_msg_id": None,
        }
        awaiting_screenshot.discard(user.id)

        keyboard = [
            [InlineKeyboardButton("✅ Check Payment", callback_data="check_payment")]
        ]

        with open(QR_IMAGE_PATH, "rb") as qr_file:
            qr_msg = await context.bot.send_photo(
                chat_id=query.message.chat_id,
                photo=qr_file,
                caption=build_qr_caption(order_id),
                reply_markup=InlineKeyboardMarkup(keyboard),
            )
            orders[user.id]["qr_msg_id"] = qr_msg.message_id

    elif data == "check_payment":
        order = orders.get(user.id)
        if order and order.get("status") == "verified":
            await grant_channel_access(context, user.id, reply_target=query.message)
            return

        awaiting_screenshot.add(user.id)
        check_msg = await query.message.reply_text(build_check_payment_message())
        if user.id in orders:
            orders[user.id]["check_msg_id"] = check_msg.message_id

    elif data.startswith("adm_approve:"):
        if user.id != ADMIN_ID:
            return
        target_user_id = int(data.split(":", 1)[1])
        await grant_channel_access(context, target_user_id)
        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await query.message.reply_text(f"✅ User {target_user_id} approve ho gaya aur link bhej diya gaya hai.")

    elif data.startswith("adm_approve_2:"):
        if user.id != ADMIN_ID:
            return
        target_user_id = int(data.split(":", 1)[1])
        cancel_reminder_job(context, target_user_id)
        admin_pending_reject.pop(ADMIN_ID, None)
        admin_pending_approve_msg.pop(ADMIN_ID, None)

        existing = orders.get(target_user_id)
        if existing is None:
            existing = {
                "order_id": build_order_id(),
                "amount": COURSE_PRICE,
                "status": "approved_msg_sent",
                "screenshot_id": None,
                "wrong_amount": None,
                "qr_msg_id": None,
                "check_msg_id": None,
                "screenshot_msg_id": None,
                "status_msg_id": None,
                "approve_msg_id": None,
                "approve_custom_msg_id": None,
                "last_reminder_msg_id": None,
            }
            orders[target_user_id] = existing

        await safe_delete_message(context, target_user_id, existing.get("last_reminder_msg_id"))
        existing["last_reminder_msg_id"] = None

        sent_custom = await context.bot.send_message(
            chat_id=target_user_id,
            text=APPROVE_2_MESSAGE,
        )
        if sent_custom:
            existing["approve_custom_msg_id"] = sent_custom.message_id

        # 2 ghante baad auto-delete schedule karein
        schedule_approved_cleanup(context, target_user_id)

        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

        await query.message.reply_text(
            f"✉️ Approve 2 msg user {target_user_id} ko bhej diya gaya hai (2 ghante baad auto-delete hoga; link ke liye /approve {target_user_id} use karein)."
        )

    elif data.startswith("adm_reject:"):
        if user.id != ADMIN_ID:
            return
        target_user_id = int(data.split(":", 1)[1])
        admin_pending_approve_msg.pop(ADMIN_ID, None)
        admin_pending_reject[ADMIN_ID] = target_user_id
        quick_buttons = [
            [
                InlineKeyboardButton(
                    "❌ Wrong Amount",
                    callback_data=f"adm_rej_reason:{target_user_id}:wrong_amount",
                ),
                InlineKeyboardButton(
                    "❌ Blur / Invalid SS",
                    callback_data=f"adm_rej_reason:{target_user_id}:invalid_ss",
                ),
            ]
        ]
        await query.message.reply_text(
            f"User {target_user_id} ka payment reject karne ke liye reason likh kar bhejo ya neeche se reason chuno:",
            reply_markup=InlineKeyboardMarkup(quick_buttons),
        )

    elif data.startswith("adm_rej_reason:"):
        if user.id != ADMIN_ID:
            return
        _, uid_str, code = data.split(":", 2)
        target_user_id = int(uid_str)
        if code == "wrong_amount":
            reason = f"Amount galat hai. Kripya exact ₹{COURSE_PRICE} pay karein."
        else:
            reason = "Screenshot clear nahi hai ya payment verify nahi ho saka. Kripya sahi screenshot bhejein."

        admin_pending_reject.pop(ADMIN_ID, None)
        await send_reject_to_user(context, target_user_id, reason)
        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await query.message.reply_text(f"🚫 User {target_user_id} reject ho gaya.\nReason: {reason}")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.message
    if not msg or not msg.text:
        return

    if user.id == ADMIN_ID:
        text = msg.text.strip()
        if text.startswith("/"):
            return

        if ADMIN_ID in admin_pending_approve_msg:
            target_user_id = admin_pending_approve_msg.pop(ADMIN_ID)
            try:
                sent_custom = await context.bot.send_message(chat_id=target_user_id, text=text)
                existing = orders.get(target_user_id)
                if existing is None:
                    existing = {
                        "order_id": build_order_id(),
                        "amount": COURSE_PRICE,
                        "status": "approved_msg_sent",
                        "screenshot_id": None,
                        "wrong_amount": None,
                        "qr_msg_id": None,
                        "check_msg_id": None,
                        "screenshot_msg_id": None,
                        "status_msg_id": None,
                        "approve_msg_id": None,
                        "approve_custom_msg_id": None,
                        "last_reminder_msg_id": None,
                    }
                    orders[target_user_id] = existing
                if sent_custom:
                    existing["approve_custom_msg_id"] = sent_custom.message_id
                schedule_approved_cleanup(context, target_user_id)
                await msg.reply_text(
                    f"✅ User {target_user_id} ko custom msg bhej diya gaya (2 ghante baad auto-delete ho jayega):\n{text}"
                )
            except Exception as e:
                await msg.reply_text(f"❌ Message bhejne mein error aaya: {e}")
            return

        if ADMIN_ID in admin_pending_reject:
            target_user_id = admin_pending_reject.pop(ADMIN_ID)
            await send_reject_to_user(context, target_user_id, text)
            await msg.reply_text(f"🚫 User {target_user_id} ko reason bhej diya gaya:\n{text}")


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.message
    photo_file_id = msg.photo[-1].file_id

    if user.id == ADMIN_ID:
        if msg.caption:
            cap = msg.caption.strip()
            if cap.startswith("/setmedia"):
                await set_media_cmd(update, context)
                return
            if cap.startswith("/addmedia"):
                await add_media_cmd(update, context)
                return
        if active_media_group_id and msg.media_group_id == active_media_group_id:
            await queue_setmedia_item(
                update,
                context,
                "photo",
                photo_file_id,
                append=pending_media_batch["append"],
            )
            return

    tg_file = await context.bot.get_file(photo_file_id)
    img_bytes = await tg_file.download_as_bytearray()
    amounts = extract_amounts_from_image(bytes(img_bytes))

    matched_exact = any(abs(a - TARGET_AMOUNT) < 0.01 for a in amounts)
    wrong_val = None
    if not matched_exact and amounts:
        wrong_val = amounts[0]

    existing_order = orders.get(user.id) or {}
    order_id = existing_order.get("order_id") or build_order_id()

    if wrong_val is not None:
        status_msg = await msg.reply_text(build_wrong_amount_message(wrong_val))
    else:
        status_msg = await msg.reply_text(
            "📸 Screenshot mil gaya! Admin verify karega — Check Payment dabate rahein."
        )

    orders[user.id] = {
        "order_id": order_id,
        "amount": COURSE_PRICE,
        "status": "under_review",
        "screenshot_id": photo_file_id,
        "wrong_amount": wrong_val,
        "qr_msg_id": existing_order.get("qr_msg_id"),
        "check_msg_id": existing_order.get("check_msg_id"),
        "screenshot_msg_id": msg.message_id,
        "status_msg_id": status_msg.message_id if status_msg else None,
        "approve_msg_id": existing_order.get("approve_msg_id"),
        "approve_custom_msg_id": existing_order.get("approve_custom_msg_id"),
        "last_reminder_msg_id": existing_order.get("last_reminder_msg_id"),
    }

    awaiting_screenshot.discard(user.id)

    detected_str = f"₹{format_amount(amounts[0])}" if amounts else f"Manual check required (OCR: {HAS_OCR})"
    admin_kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Approve", callback_data=f"adm_approve:{user.id}"),
            InlineKeyboardButton("✉️ Approve 2", callback_data=f"adm_approve_2:{user.id}"),
        ],
        [
            InlineKeyboardButton("❌ Reject", callback_data=f"adm_reject:{user.id}"),
        ],
    ])

    await context.bot.send_photo(
        chat_id=ADMIN_ID,
        photo=photo_file_id,
        caption=(
            "🧾 New Payment Screenshot\n"
            f"Order ID: {order_id}\n"
            f"User: @{user.username or user.first_name}\n"
            f"User ID: {user.id}\n"
            f"Required: ₹{COURSE_PRICE}\n"
            f"Detected: {detected_str}\n\n"
            "Neeche button dabayein ya command use karein:\n"
            f"/approve {user.id}\n"
            f"/reject {user.id} <reason>"
        ),
        reply_markup=admin_kb,
    )


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.message
    if user.id == ADMIN_ID:
        if msg.caption:
            cap = msg.caption.strip()
            if cap.startswith("/setmedia"):
                await set_media_cmd(update, context)
                return
            if cap.startswith("/addmedia"):
                await add_media_cmd(update, context)
                return
        if active_media_group_id and msg.media_group_id == active_media_group_id:
            await queue_setmedia_item(
                update,
                context,
                "video",
                msg.video.file_id,
                append=pending_media_batch["append"],
            )


async def approve(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return

    if not context.args:
        await update.message.reply_text("Use karo: /approve <user_id>")
        return

    try:
        target_user_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Sahi numeric user_id likho.")
        return

    await grant_channel_access(context, target_user_id)
    await update.message.reply_text(
        f"✅ User {target_user_id} approve ho gaya aur link bhej diya gaya hai."
    )


async def reject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return

    raw_text = update.message.text or ""
    parts = raw_text.split(None, 2)
    if len(parts) < 2:
        await update.message.reply_text("Use karo:\n/reject <user_id> <reason>")
        return

    try:
        target_user_id = int(parts[1])
    except ValueError:
        await update.message.reply_text("Sahi numeric user_id likho.")
        return

    reason = parts[2].strip() if len(parts) > 2 and parts[2].strip() else (
        f"Payment verify nahi ho saka. Kripya sahi ₹{COURSE_PRICE} ka payment screenshot bhejein."
    )

    admin_pending_reject.pop(ADMIN_ID, None)
    await send_reject_to_user(context, target_user_id, reason)
    await update.message.reply_text(
        f"🚫 User {target_user_id} ka payment decline kar diya gaya.\nReason: {reason}"
    )


def main():
    load_config()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("setmsg", set_msg_cmd))
    app.add_handler(CommandHandler("setmedia", set_media_cmd))
    app.add_handler(CommandHandler("addmedia", add_media_cmd))
    app.add_handler(CommandHandler("clearmedia", clear_media_cmd))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.VIDEO, handle_video))
    app.add_handler(CommandHandler("approve", approve))
    app.add_handler(CommandHandler("reject", reject))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    print("Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
