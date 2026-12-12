import asyncio
import json
import logging
import os
import re
import time
from io import BytesIO
from PIL import Image, ImageEnhance, ImageOps
from telegram import InputMediaPhoto, InputMediaVideo, Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TimedOut, NetworkError
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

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
COURSE_MRP = "299"
TARGET_AMOUNT = float(COURSE_PRICE)
APPROVE_CLEANUP_DELAY_SECONDS = 7200  # 2 ghante baad approved/custom msg auto-delete
SOCIAL_PROOF_CLEANUP_DELAY_SECONDS = 7200  # 2 ghante baad social proof msg auto-delete
CONFIG_FILE = "bot_config.json"

# Reject wale customer ke liye reminder intervals (seconds):
# 1st: 5 min (300s) -> 2nd: 20 min (1200s) -> 3rd: 1 hour (3600s) -> 4th+: every 4 hours (14400s)
REJECT_REMINDER_STEPS = [300, 1200, 3600, 14400]


def strike_text(val: str) -> str:
    return "".join(ch + "\u0336" for ch in str(val).strip())


def calc_off_percent(mrp_str: str, offer_str: str) -> int:
    try:
        mrp_val = float(mrp_str)
        offer_val = float(offer_str)
        if mrp_val > offer_val > 0:
            pct = round(((mrp_val - offer_val) / mrp_val) * 100)
            return max(5, min(95, pct))
    except Exception:
        pass
    return 50


def format_price_discount(mrp: str, offer: str, off_pct: int | None = None) -> str:
    pct = off_pct if off_pct is not None else calc_off_percent(mrp, offer)
    return f"₹{strike_text(mrp)} ₹{offer} ({pct}% OFF)"


DEFAULT_EXTRA_BUTTONS = [
    {
        "title": "Mo0n&son",
        "amount": "79",
        "mrp": "159",
        "off_pct": 75,
        "details": "Full v!deo 50,000 direct",
    },
    {
        "title": "Child pack",
        "amount": "89",
        "mrp": "179",
        "off_pct": 50,
        "details": "Full v!deo 40,000 direct",
    },
    {
        "title": "Indian Desi",
        "amount": "79",
        "mrp": "159",
        "off_pct": 50,
        "details": "Full v!deo 55,000 direct",
    },
    {
        "title": "R4P₹ IND!AN",
        "amount": "89",
        "mrp": "179",
        "off_pct": 50,
        "details": "Full v!deo 35,000 direct",
    },
    {
        "title": "BROTHER& S!STER",
        "amount": "99",
        "mrp": "199",
        "off_pct": 50,
        "details": "Full v!deo 45,000 direct",
    },
    {
        "title": "All in one",
        "amount": "200",
        "mrp": "800",
        "off_pct": 75,
        "details": "Full v!deo 1,00,000+ direct — All Bundles Ek Saath",
    },
]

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
    f"💎 FULL ACCESS ONLY AT: {format_price_discount(COURSE_MRP, COURSE_PRICE, 67)} ✅\n"
    "👇 Ya neeche se koi bhi special bundle chunein:"
)

bot_config = {
    "start_text": DEFAULT_START_TEXT,
    "media_items": [],  # [{"type": "photo"|"video", "file_id": "..."}]
    "extra_buttons": [dict(b) for b in DEFAULT_EXTRA_BUTTONS],
}

orders = {}
known_users = set()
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


async def safe_answer_query(query):
    if not query:
        return
    try:
        await query.answer()
    except BadRequest:
        pass
    except Exception:
        pass


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    if isinstance(err, BadRequest):
        msg_low = str(err).lower()
        if any(k in msg_low for k in ("query is too old", "query id is invalid", "message is not modified", "message to delete not found", "message can't be deleted")):
            return
    if isinstance(err, (TimedOut, NetworkError)):
        logger.warning("Transient Telegram network/timeout error: %s", err)
        return
    logger.exception("Unhandled error in bot: %s", err)


def register_user(user_id: int | None):
    if user_id and user_id != ADMIN_ID:
        known_users.add(user_id)


def format_amount(val: float) -> str:
    return f"{val:.2f}".rstrip("0").rstrip(".")


def build_check_payment_message(price: str = COURSE_PRICE) -> str:
    return (
        f"📸 Apna payment screenshot yahan bhejein (jisme ₹{price} paid dikh raha ho).\n\n"
        "Hamara system isko automatically verify karta hai — access turant unlock ho jata hai.\n\n"
        f"📸 Send your payment screenshot here (the one showing ₹{price} paid).\n\n"
        "Our system verifies it automatically — access unlocks instantly."
    )


def build_wrong_amount_message(detected_amount: float, expected_price: str = COURSE_PRICE) -> str:
    detected_str = format_amount(detected_amount)
    return (
        f"❌ Aapke screenshot mein ₹{detected_str} dikh raha hai, lekin is order ke liye exact ₹{expected_price} chahiye.\n\n"
        f"QR scan karke exact ₹{expected_price} pay karein, phir UPI app ki success screen ka screenshot bhejein — access turant unlock ho jayega.\n\n"
        f"❌ Your screenshot shows ₹{detected_str} but this order needs exactly ₹{expected_price}.\n\n"
        f"Pay exactly ₹{expected_price} by scanning the QR, then send the success screen from your UPI app — access unlocks instantly."
    )


def build_order_id() -> str:
    ts_part = int(time.time() * 1000) % 10000000000000
    return f"OD{ADMIN_ID}T{ts_part}"


def build_qr_caption(
    order_id: str,
    price: str = COURSE_PRICE,
    mrp: str = COURSE_MRP,
    off_pct: int | None = None,
    title: str = "Main Bundle",
    details: str = "Full v!deo 50,000 direct",
) -> str:
    price_line = format_price_discount(mrp, price, off_pct)
    clean_details = details.strip() or "Full v!deo 50,000 direct"
    return (
        f"{title}\n\n"
        f"💰 Price: {price_line}\n"
        f"📝 📌 {clean_details}\n"
        f"⬇️ Tap below to pay & get your link instantly!.\n\n"
        f"🧾 Order: {order_id}\n"
        "⏳ Valid for 10 minutes\n"
        "Scan with any UPI app (screenshot QR → UPI app → Scan from gallery)."
    )


def _format_button_label(title: str, amt: str, mrp: str, off_pct: int | None = None) -> str:
    clean_title = re.sub(r"\s*—\s*₹.*$", "", title.strip()).strip()
    price_part = format_price_discount(mrp, amt, off_pct)
    return f"{clean_title} — {price_part}"


def build_stacked_buy_keyboard(include_back: bool = False) -> InlineKeyboardMarkup:
    main_label = _format_button_label("Buy Now", COURSE_PRICE, COURSE_MRP, 67)
    rows = [
        [InlineKeyboardButton(main_label, callback_data=f"buy_now:{COURSE_PRICE}:{COURSE_MRP}:67")]
    ]
    extra_buttons = bot_config.get("extra_buttons") or []
    for idx, btn in enumerate(extra_buttons):
        title = (btn.get("title") or btn.get("label") or "").strip()
        amt = str(btn.get("amount") or COURSE_PRICE).strip()
        mrp = str(btn.get("mrp") or str(max(int(float(amt)) * 2, int(float(amt)) + 80))).strip()
        off_pct = btn.get("off_pct")
        if title:
            label = _format_button_label(title, amt, mrp, off_pct)
            rows.append([InlineKeyboardButton(label, callback_data=f"buy_now_idx:{idx}:{amt}")])
    if include_back:
        rows.append([InlineKeyboardButton("⬅️ Back to Plans", callback_data="back_to_offer")])
    return InlineKeyboardMarkup(rows)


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

                if isinstance(data.get("extra_buttons"), list):
                    clean_btns = []
                    for b in data["extra_buttons"]:
                        if isinstance(b, dict) and (b.get("title") or b.get("label")):
                            amt = str(b.get("amount") or COURSE_PRICE).strip()
                            mrp = str(b.get("mrp") or str(max(int(float(amt)) * 2, int(float(amt)) + 80))).strip()
                            title = str(b.get("title") or b.get("label")).strip()
                            off_val = b.get("off_pct")
                            clean_btns.append({
                                "title": title,
                                "label": _format_button_label(title, amt, mrp, off_val),
                                "amount": amt,
                                "mrp": mrp,
                                "off_pct": off_val,
                                "details": str(b.get("details") or "").strip(),
                            })
                    bot_config["extra_buttons"] = clean_btns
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


async def cleanup_social_proof_message(context: ContextTypes.DEFAULT_TYPE):
    job_data = context.job.data or {}
    chat_id = job_data.get("chat_id")
    message_id = job_data.get("message_id")
    if chat_id and message_id:
        await safe_delete_message(context, chat_id, message_id)


def schedule_social_proof_cleanup(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int):
    if context.job_queue and chat_id and message_id:
        context.job_queue.run_once(
            cleanup_social_proof_message,
            when=SOCIAL_PROOF_CLEANUP_DELAY_SECONDS,
            data={"chat_id": chat_id, "message_id": message_id},
            name=f"social_proof_{chat_id}_{message_id}",
        )


async def send_purchase_social_proof(context: ContextTypes.DEFAULT_TYPE, buyer_user_id: int):
    proof_text = (
        "🔥 NEW PURCHASE SUCCESS! 🔥\n\n"
        f"Someone just bought ₹{COURSE_PRICE} Viral Video Bundle and got instant access! 🚀\n\n"
        "👇 Buy Now to get your access:"
    )
    proof_kb = build_stacked_buy_keyboard(include_back=True)

    # Approve hue ('verified') customers aur ADMIN_ID ko chhod kar sabhi ko bhejein
    all_candidates = (set(known_users) | set(orders.keys())) - {buyer_user_id, ADMIN_ID}
    recipients = [
        uid
        for uid in all_candidates
        if (orders.get(uid) or {}).get("status") != "verified"
    ]

    for uid in recipients:
        try:
            sent_proof = await context.bot.send_message(
                chat_id=uid,
                text=proof_text,
                reply_markup=proof_kb,
            )
            if sent_proof:
                schedule_social_proof_cleanup(context, uid, sent_proof.message_id)
            await asyncio.sleep(0.05)
        except Exception:
            pass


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


async def send_bundle_offer(target_message, context: ContextTypes.DEFAULT_TYPE, include_media: bool = True):
    reply_markup = build_stacked_buy_keyboard(include_back=False)
    text = bot_config.get("start_text") or DEFAULT_START_TEXT
    items = bot_config.get("media_items") or []

    if include_media and items:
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

    await context.bot.send_message(
        chat_id=target_message.chat_id,
        text=text,
        reply_markup=reply_markup,
    )


async def grant_channel_access(context: ContextTypes.DEFAULT_TYPE, user_id: int, reply_target=None):
    existing = orders.get(user_id) or {}
    await safe_delete_message(context, user_id, existing.get("last_reminder_msg_id"))

    order = {
        "order_id": existing.get("order_id") or build_order_id(),
        "amount": existing.get("amount") or COURSE_PRICE,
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
    register_user(user_id)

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

    # Approve hue customers ko chhod kar sabhi ko social proof bhejein (2 ghante baad auto-delete hoga)
    await send_purchase_social_proof(context, user_id)


async def send_reject_to_user(context: ContextTypes.DEFAULT_TYPE, user_id: int, reason: str):
    existing = orders.get(user_id) or {}
    amt = existing.get("amount") or COURSE_PRICE
    orders[user_id] = {
        "order_id": existing.get("order_id") or build_order_id(),
        "amount": amt,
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
    register_user(user_id)

    awaiting_screenshot.discard(user_id)
    cancel_approved_cleanup_job(context, user_id)

    keyboard = [
        [InlineKeyboardButton(f"🛒 Buy Now — ₹{amt}", callback_data=f"buy_now:{amt}:{COURSE_MRP}:67")]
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

    amt = order.get("amount") or COURSE_PRICE
    keyboard = [
        [InlineKeyboardButton("💳 Buy Now", callback_data=f"buy_now:{amt}:{COURSE_MRP}:67")]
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


async def add_btn_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return

    raw_text = update.message.text or ""
    parts = raw_text.split(None, 1)
    if len(parts) < 2 or "|" not in parts[1]:
        await update.message.reply_text(
            "Use karo:\n/addbtn Bundle Ka Naam | OfferPrice | MRP\nExample:\n/addbtn Combo Pack | 99 | 199"
        )
        return

    segments = [s.strip() for s in parts[1].split("|")]
    title = segments[0]
    amt_clean = re.sub(r"[^\d.]", "", segments[1]) if len(segments) >= 2 else ""
    if not title or not amt_clean:
        await update.message.reply_text("Sahi format likho:\n/addbtn Bundle Ka Naam | 99 | 199")
        return

    mrp_clean = re.sub(r"[^\d.]", "", segments[2]) if len(segments) >= 3 and segments[2] else ""
    if not mrp_clean:
        mrp_clean = str(max(int(float(amt_clean)) * 2, int(float(amt_clean)) + 80))

    pct = calc_off_percent(mrp_clean, amt_clean)
    formatted_label = _format_button_label(title, amt_clean, mrp_clean, pct)
    btns = list(bot_config.get("extra_buttons") or [])
    btns.append({
        "title": title,
        "label": formatted_label,
        "amount": amt_clean,
        "mrp": mrp_clean,
        "off_pct": pct,
        "details": f"Full v!deo 50,000 direct — {title}",
    })
    bot_config["extra_buttons"] = btns
    save_config()
    await update.message.reply_text(f"✅ Button add ho gaya:\n{formatted_label}")


async def list_btns_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return

    btns = bot_config.get("extra_buttons") or []
    if not btns:
        await update.message.reply_text("Abhi koi extra button set nahi hai (sirf default ₹99 button hai).")
        return

    lines = ["🔘 Active Extra Buttons:"]
    for i, b in enumerate(btns, 1):
        amt = str(b.get("amount") or COURSE_PRICE)
        mrp = str(b.get("mrp") or str(max(int(float(amt)) * 2, int(float(amt)) + 80)))
        lines.append(f"{i}. {_format_button_label(b.get('title') or b.get('label', ''), amt, mrp, b.get('off_pct'))}")
    await update.message.reply_text("\n".join(lines))


async def clear_btns_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return

    bot_config["extra_buttons"] = []
    save_config()
    await update.message.reply_text("✅ Extra buttons hata diye gaye hain. Ab sirf main ₹99 button aayega.")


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


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return

    total_users = len(known_users | set(orders.keys()))
    verified_count = sum(1 for o in orders.values() if o.get("status") == "verified")
    rejected_count = sum(1 for o in orders.values() if o.get("status") == "rejected")
    pending_count = sum(
        1 for o in orders.values() if o.get("status") in ("pending_screenshot", "under_review", "approved_msg_sent")
    )

    await update.message.reply_text(
        "📊 Bot Stats\n\n"
        f"👥 Total Users: {total_users}\n"
        f"✅ Verified / Approved: {verified_count}\n"
        f"⏳ Pending / In Review: {pending_count}\n"
        f"🚫 Rejected: {rejected_count}\n"
        f"💰 Base Price: ₹{COURSE_PRICE}"
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    register_user(update.effective_user.id if update.effective_user else None)
    await send_bundle_offer(update.message, context, include_media=True)


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer_query(query)
    if not query or not query.from_user:
        return
    user = query.from_user
    data = query.data or ""
    register_user(user.id)

    if data == "back_to_offer":
        try:
            await query.message.delete()
        except Exception:
            pass
        await send_bundle_offer(query.message, context, include_media=False)

    elif data == "buy_now" or data.startswith("buy_now:"):
        selected_price = COURSE_PRICE
        selected_mrp = COURSE_MRP
        selected_pct = 67
        if data.startswith("buy_now:"):
            parts = data.split(":")
            if len(parts) >= 2 and parts[1].strip():
                selected_price = parts[1].strip()
            if len(parts) >= 3 and parts[2].strip():
                selected_mrp = parts[2].strip()
            if len(parts) >= 4 and parts[3].strip().isdigit():
                selected_pct = int(parts[3].strip())
        await _open_qr_for_user(
            query,
            context,
            user.id,
            selected_price,
            mrp=selected_mrp,
            off_pct=selected_pct,
            title="BIGGEST VIRAL VIDEO BUNDLE",
            details="Full v!deo 50,000 direct — Lifetime Access / Free Update",
        )

    elif data.startswith("buy_now_idx:"):
        parts = data.split(":", 2)
        selected_price = COURSE_PRICE
        selected_mrp = COURSE_MRP
        selected_pct = None
        title = "Selected Bundle"
        details = "Full v!deo 50,000 direct"
        if len(parts) == 3:
            try:
                idx = int(parts[1])
                btns = bot_config.get("extra_buttons") or []
                if 0 <= idx < len(btns):
                    btn_obj = btns[idx]
                    selected_price = str(btn_obj.get("amount") or parts[2] or COURSE_PRICE)
                    selected_mrp = str(btn_obj.get("mrp") or str(max(int(float(selected_price)) * 2, int(float(selected_price)) + 80)))
                    selected_pct = btn_obj.get("off_pct")
                    title = str(btn_obj.get("title") or btn_obj.get("label") or title)
                    details = str(btn_obj.get("details") or details)
                else:
                    selected_price = parts[2] or COURSE_PRICE
            except Exception:
                selected_price = parts[2] or COURSE_PRICE
        await _open_qr_for_user(
            query,
            context,
            user.id,
            selected_price,
            mrp=selected_mrp,
            off_pct=selected_pct,
            title=title,
            details=details,
        )

    elif data == "check_payment":
        order = orders.get(user.id)
        if order and order.get("status") == "verified":
            await grant_channel_access(context, user.id, reply_target=query.message)
            return

        amt = (order.get("amount") if order else None) or COURSE_PRICE
        awaiting_screenshot.add(user.id)
        check_msg = await query.message.reply_text(build_check_payment_message(amt))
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
        amt = (orders.get(target_user_id) or {}).get("amount") or COURSE_PRICE
        if code == "wrong_amount":
            reason = f"Amount galat hai. Kripya exact ₹{amt} pay karein."
        else:
            reason = "Screenshot clear nahi hai ya payment verify nahi ho saka. Kripya sahi screenshot bhejein."

        admin_pending_reject.pop(ADMIN_ID, None)
        await send_reject_to_user(context, target_user_id, reason)
        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await query.message.reply_text(f"🚫 User {target_user_id} reject ho gaya.\nReason: {reason}")


async def _open_qr_for_user(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    selected_price: str,
    mrp: str = COURSE_MRP,
    off_pct: int | None = None,
    title: str = "Main Bundle",
    details: str = "Full v!deo 50,000 direct",
):
    # Sirf offer text message ko auto-delete karo
    try:
        await query.message.delete()
    except Exception:
        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

    existing = orders.get(user_id) or {}
    await safe_delete_message(context, query.message.chat_id, existing.get("last_reminder_msg_id"))
    cancel_reminder_job(context, user_id)

    order_id = existing.get("order_id") or build_order_id()
    orders[user_id] = {
        "order_id": order_id,
        "amount": selected_price,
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
    awaiting_screenshot.discard(user_id)

    keyboard = [
        [InlineKeyboardButton("✅ Verify Payment", callback_data="check_payment")],
        [InlineKeyboardButton("⬅️ Back to Plans", callback_data="back_to_offer")],
    ]

    with open(QR_IMAGE_PATH, "rb") as qr_file:
        qr_msg = await context.bot.send_photo(
            chat_id=query.message.chat_id,
            photo=qr_file,
            caption=build_qr_caption(
                order_id,
                selected_price,
                mrp=mrp,
                off_pct=off_pct,
                title=title,
                details=details,
            ),
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        orders[user_id]["qr_msg_id"] = qr_msg.message_id


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.message
    if not msg or not msg.text:
        return
    register_user(user.id if user else None)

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
    register_user(user.id if user else None)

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

    existing_order = orders.get(user.id) or {}
    expected_price = str(existing_order.get("amount") or COURSE_PRICE)
    try:
        target_amt = float(expected_price)
    except ValueError:
        target_amt = TARGET_AMOUNT

    matched_exact = any(abs(a - target_amt) < 0.01 for a in amounts)
    wrong_val = None
    if not matched_exact and amounts:
        wrong_val = amounts[0]

    order_id = existing_order.get("order_id") or build_order_id()

    if wrong_val is not None:
        status_msg = await msg.reply_text(build_wrong_amount_message(wrong_val, expected_price))
    else:
        status_msg = await msg.reply_text(
            "📸 Screenshot mil gaya! Admin verify karega — Verify Payment dabate rahein."
        )

    orders[user.id] = {
        "order_id": order_id,
        "amount": expected_price,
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
            f"Required: ₹{expected_price}\n"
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
    register_user(user.id if user else None)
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

    amt = (orders.get(target_user_id) or {}).get("amount") or COURSE_PRICE
    reason = parts[2].strip() if len(parts) > 2 and parts[2].strip() else (
        f"Payment verify nahi ho saka. Kripya sahi ₹{amt} ka payment screenshot bhejein."
    )

    admin_pending_reject.pop(ADMIN_ID, None)
    await send_reject_to_user(context, target_user_id, reason)
    await update.message.reply_text(
        f"🚫 User {target_user_id} ka payment decline kar diya gaya.\nReason: {reason}"
    )


def main():
    load_config()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_error_handler(error_handler)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("setmsg", set_msg_cmd))
    app.add_handler(CommandHandler("addbtn", add_btn_cmd))
    app.add_handler(CommandHandler("listbtns", list_btns_cmd))
    app.add_handler(CommandHandler("clearbtns", clear_btns_cmd))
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
