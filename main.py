import os
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "9121946303:AAFw5G1kMfghS9fAzAQdkZMNmtpTWl8l3Kc")
ADMIN_ID = 6346843948
PRIVATE_CHANNEL_ID = -1005690313640
QR_IMAGE_PATH = "upi_qr.jpg"
COURSE_PRICE = "199"
REMINDER_DELAY_SECONDS = 480  # 8 minute baad 'still waiting' reminder

orders = {}


def cancel_reminder_job(context: ContextTypes.DEFAULT_TYPE, user_id: int):
    job_name = f"reminder_{user_id}"
    for job in context.job_queue.get_jobs_by_name(job_name):
        job.schedule_removal()


async def send_waiting_reminder(context: ContextTypes.DEFAULT_TYPE):
    job_data = context.job.data
    user_id = job_data["user_id"]
    price = job_data["price"]

    order = orders.get(user_id)
    if not order or order["status"] == "verified":
        return

    keyboard = [
        [InlineKeyboardButton(f"🛒 Buy Now — ₹{price}", callback_data="buy_now")]
    ]
    await context.bot.send_message(
        chat_id=user_id,
        text=(
            "⏳ *Your Main Bundle is still waiting* — pay once and get lifetime access. "
            "Tap below for a fresh QR 👇"
        ),
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown",
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton(f"🛒 Buy Now — ₹{COURSE_PRICE}", callback_data="buy_now")]
    ]
    text = (
        "🎓 *Complete Course Bundle*\n\n"
        "• Full video lessons & notes\n"
        "• Payment check ke baad instant channel access\n\n"
        f"💰 *Price:* ₹{COURSE_PRICE}\n"
        "Shuru karne ke liye *Buy Now* dabao:"
    )
    await update.message.reply_text(
        text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown"
    )


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = query.from_user

    if query.data == "buy_now":
        orders[user.id] = {
            "amount": COURSE_PRICE,
            "status": "pending_screenshot",
            "screenshot_id": None,
        }

        cancel_reminder_job(context, user.id)
        context.job_queue.run_once(
            send_waiting_reminder,
            when=REMINDER_DELAY_SECONDS,
            data={"user_id": user.id, "price": COURSE_PRICE},
            name=f"reminder_{user.id}",
        )

        keyboard = [
            [InlineKeyboardButton("✅ Check Payment", callback_data="check_payment")]
        ]
        caption = (
            f"💳 *Exact Amount Pay Karo:* ₹{COURSE_PRICE}\n"
            "⏱ *Time Limit:* 10 minutes\n\n"
            "1. QR scan karke exact amount bhejo.\n"
            "2. Payment ka *screenshot* yahin bhejo.\n"
            "3. Phir *Check Payment* dabao."
        )

        with open(QR_IMAGE_PATH, "rb") as qr_file:
            await query.message.reply_photo(
                photo=qr_file,
                caption=caption,
                reply_markup=InlineKeyboardMarkup(keyboard),
                parse_mode="Markdown",
            )

    elif query.data == "check_payment":
        order = orders.get(user.id)
        if not order:
            await query.message.reply_text("Pehle *Buy Now* dabao.", parse_mode="Markdown")
            return

        if not order["screenshot_id"]:
            await query.message.reply_text(
                f"❌ Abhi screenshot nahi mila. Kripya *₹{order['amount']}* ka payment screenshot bhejo.",
                parse_mode="Markdown",
            )
            return

        if order["status"] == "verified":
            invite_link = await context.bot.create_chat_invite_link(
                chat_id=PRIVATE_CHANNEL_ID, member_limit=1
            )
            await query.message.reply_text(
                f"🎉 Payment verify ho gaya! Yeh raha tumhara course link:\n{invite_link.invite_link}"
            )
        else:
            await query.message.reply_text(
                "⏳ Screenshot check ho raha hai. Verify hote hi link mil jayega — thodi der baad *Check Payment* dabao.",
                parse_mode="Markdown",
            )


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    photo_file_id = update.message.photo[-1].file_id

    if user.id not in orders:
        orders[user.id] = {
            "amount": COURSE_PRICE,
            "status": "under_review",
            "screenshot_id": photo_file_id,
        }
    else:
        orders[user.id]["screenshot_id"] = photo_file_id
        orders[user.id]["status"] = "under_review"

    await update.message.reply_text(
        "📸 Screenshot mil gaya! Ab *Check Payment* par click karo.",
        parse_mode="Markdown",
    )

    await context.bot.send_photo(
        chat_id=ADMIN_ID,
        photo=photo_file_id,
        caption=(
            f"🧾 *New Payment Screenshot*\n"
            f"User: @{user.username or user.first_name}\n"
            f"User ID: `{user.id}`\n"
            f"Amount: ₹{orders[user.id]['amount']}\n\n"
            f"Approve karne ke liye bhejo:\n`/approve {user.id}`"
        ),
        parse_mode="Markdown",
    )


async def approve(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return

    if not context.args:
        await update.message.reply_text("Use karo: `/approve <user_id>`", parse_mode="Markdown")
        return

    try:
        target_user_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Sahi numeric `user_id` likho.", parse_mode="Markdown")
        return

    if target_user_id in orders:
        orders[target_user_id]["status"] = "verified"
        cancel_reminder_job(context, target_user_id)

        invite_link = await context.bot.create_chat_invite_link(
            chat_id=PRIVATE_CHANNEL_ID, member_limit=1
        )
        await update.message.reply_text(
            f"✅ User `{target_user_id}` approve ho gaya aur link bhej diya gaya hai.",
            parse_mode="Markdown",
        )
        await context.bot.send_message(
            chat_id=target_user_id,
            text=f"🎉 Payment verify ho gaya! Course channel join karo:\n{invite_link.invite_link}",
        )
    else:
        await update.message.reply_text("Is user ka koi order nahi mila.")


def main():
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(CommandHandler("approve", approve))
    print("Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
