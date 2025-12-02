import os
import sqlite3
import asyncio
import logging
import random
import re
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    InputMediaPhoto
)
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    ConversationHandler,
    filters,
    PreCheckoutQueryHandler
)
import aiohttp
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

# === CONFIG ===
BOT_TOKEN = os.getenv("BOT_TOKEN")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")
DEEPSEEK_API_URL = "https://api.deepseek.com/v1/chat/completions"  # без пробелов!
PROVIDER_TOKEN = os.getenv("PROVIDER_TOKEN")  # от @BotFather

FREE_LIMIT = 3
API_TIMEOUT = 60

# === DB ===
def init_db():
    conn = sqlite3.connect("users.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            free_used INTEGER DEFAULT 0,
            is_premium BOOLEAN DEFAULT 0
        )
    """)
    conn.commit()
    conn.close()

def get_user(user_id):
    conn = sqlite3.connect("users.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("SELECT free_used, is_premium FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    conn.close()
    return row if row else (0, False)

def update_user(user_id, free_used=None, is_premium=None):
    conn = sqlite3.connect("users.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
    if free_used is not None:
        c.execute("UPDATE users SET free_used = ? WHERE user_id = ?", (free_used, user_id))
    if is_premium is not None:
        c.execute("UPDATE users SET is_premium = ? WHERE user_id = ?", (is_premium, user_id))
    conn.commit()
    conn.close()

# === Constants ===
SELECTING_FORTUNE, HANDLE_FORTUNE = range(2)

FORTUNE_TYPES = {
    "1": "🔮 Классическое гадание",
    "2": "🌟 По дате рождения", 
    "3": "💑 Совместимость",
    "4": "🃏 Карты Таро",
    "5": "📜 Книга судеб",
    "6": "🔢 По числам",
    "7": "🌙 Лунное",
    "8": "🌀 На ситуацию",
    "9": "✨ На желание",
    "10": "♈ Гороскоп",
}

LOADING_MESSAGES = [
    "🔮 Связываюсь с духами...",
    "✨ Настраиваюсь на космические вибрации...",
    "🌙 Консультируюсь с луной...",
    "💫 Читаю звездные скрижали...",
]

LOCAL_FORTUNES = {
    "1": ["Да!", "Нет...", "Возможно.", "Подождите.", "Знаки благоприятны."],
    "2": ["Удача в творчестве!", "Год перемен!", "Слушайте интуицию."],
    "3": ["Гармония!", "Есть потенциал.", "Требуется терпение."],
}
FALLBACK_RESPONSES = ["Духи молчат... но верят в вас!", "Попробуйте позже."]

# === Helpers ===
def create_main_keyboard():
    keyboard = []
    items = list(FORTUNE_TYPES.items())
    for i in range(0, len(items), 2):
        row = []
        if i < len(items):
            k, t = items[i]
            row.append(InlineKeyboardButton(t, callback_data=k))
        if i + 1 < len(items):
            k, t = items[i + 1]
            row.append(InlineKeyboardButton(t, callback_data=k))
        keyboard.append(row)
    return InlineKeyboardMarkup(keyboard)

async def send_message_safe(chat_id, text, context, reply_markup=None):
    try:
        await context.bot.send_message(chat_id=chat_id, text=text[:4000], parse_mode="HTML", reply_markup=reply_markup)
    except Exception as e:
        logging.error(f"Send error: {e}")
        await context.bot.send_message(chat_id=chat_id, text=text[:4000])

# === API ===
@retry(stop=stop_after_attempt(2), wait=wait_exponential(multiplier=1, min=2, max=6))
async def ask_deepseek(prompt: str) -> str:
    headers = {
        "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
        "Content-Type": "application/json"
    }
    data = {
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.7,
        "max_tokens": 600
    }
    timeout = aiohttp.ClientTimeout(total=API_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(DEEPSEEK_API_URL, json=data, headers=headers) as resp:
            if resp.status == 200:
                res = await resp.json()
                return res["choices"][0]["message"]["content"]
            else:
                logging.warning(f"API error: {resp.status}")
                return None

def get_local_fortune(ftype, user_input=""):
    fortunes = LOCAL_FORTUNES.get(ftype, FALLBACK_RESPONSES)
    return random.choice(fortunes)

# === Handlers ===
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "<b>🔮 Добро пожаловать в Бот-Оракул!</b>\n\nВыберите тип гадания:",
        reply_markup=create_main_keyboard(),
        parse_mode="HTML"
    )
    return SELECTING_FORTUNE

async def handle_fortune_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id

    free_used, is_premium = get_user(user_id)
    if not is_premium and free_used >= FREE_LIMIT:
        kb = [[InlineKeyboardButton("🔓 Купить полный доступ — 99₽", callback_data="buy_premium")]]
        await query.message.reply_text(
            "<b>✨ Бесплатные гадания закончились!</b>\n\nКупите доступ к полной версии.",
            reply_markup=InlineKeyboardMarkup(kb),
            parse_mode="HTML"
        )
        return SELECTING_FORTUNE

    choice = query.data
    context.user_data["current_fortune"] = choice

    if choice in ["1", "2", "3"]:
        prompts = {
            "1": "<b>📝 Задайте вопрос:</b>",
            "2": "<b>📅 Дата (ДД.ММ.ГГГГ):</b>",
            "3": "<b>👫 Имена через запятую:</b>"
        }
        await query.message.reply_text(prompts[choice], parse_mode="HTML")
        return HANDLE_FORTUNE
    else:
        await query.message.reply_text("⏳ Гадаю...")
        text = await generate_fortune(choice)
        if not is_premium:
            update_user(user_id, free_used=free_used + 1)
        kb = [[InlineKeyboardButton("⬅️ Назад", callback_data="back_to_menu")]]
        await send_message_safe(query.message.chat_id, f"<b>✨ Пророчество:</b>\n\n{text}", context, InlineKeyboardMarkup(kb))
        return SELECTING_FORTUNE

async def generate_fortune(ftype: str, user_input: str = "") -> str:
    prompt_map = {
        "4": "Ты — оракул. Вытяни 3 карты Таро и дай толкование.",
        "5": "Ты — хранитель Книги Судеб. Напиши предсказание.",
        "10": "Ты — астролог. Составь гороскоп на сегодня."
    }
    prompt = prompt_map.get(ftype, "Дай мудрое предсказание.")
    try:
        res = await ask_deepseek(prompt)
        if res and len(res) > 20:
            return res
    except Exception as e:
        logging.error(f"API failed: {e}")
    return get_local_fortune(ftype, user_input)

async def handle_user_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    free_used, is_premium = get_user(user_id)
    if not is_premium and free_used >= FREE_LIMIT:
        kb = [[InlineKeyboardButton("🔓 Купить полный доступ — 99₽", callback_data="buy_premium")]]
        await update.message.reply_text(
            "<b>✨ Бесплатные гадания закончились!</b>",
            reply_markup=InlineKeyboardMarkup(kb),
            parse_mode="HTML"
        )
        return SELECTING_FORTUNE

    user_text = update.message.text.strip()
    choice = context.user_data.get("current_fortune")
    if choice == "2" and not re.match(r"^\d{2}\.\d{2}\.\d{4}$", user_text):
        await update.message.reply_text("❌ Неверный формат даты.")
        return HANDLE_FORTUNE
    if choice == "3" and len(user_text.split(",")) != 2:
        await update.message.reply_text("❌ Введите два имени через запятую.")
        return HANDLE_FORTUNE

    await update.message.reply_text("⏳ Обрабатываю...")
    text = await generate_fortune(choice, user_text)
    if not is_premium:
        update_user(user_id, free_used=free_used + 1)
    kb = [[InlineKeyboardButton("⬅️ Назад", callback_data="back_to_menu")]]
    await send_message_safe(update.effective_user.id, f"<b>✨ Пророчество:</b>\n\n{text}", context, InlineKeyboardMarkup(kb))
    return SELECTING_FORTUNE

async def buy_premium(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not PROVIDER_TOKEN:
        await update.callback_query.message.reply_text("❌ Платежи временно недоступны.")
        return SELECTING_FORTUNE
    await context.bot.send_invoice(
        update.effective_chat.id,
        title="🔮 Полный доступ к Оракулу",
        description="Разблокируйте все виды гаданий навсегда!",
        payload="premium_1",
        provider_token=PROVIDER_TOKEN,
        currency="RUB",
        prices=[LabeledPrice("Доступ", 9900)],  # 99 руб
        start_parameter="premium"
    )

async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.pre_checkout_query.answer(ok=True)

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    update_user(user_id, is_premium=True)
    await update.message.reply_text("✅ Оплата прошла! Добро пожаловать в мир полных пророчеств! 🔮")

async def back_to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.message.reply_text(
        "<b>🔮 Выберите гадание:</b>", 
        reply_markup=create_main_keyboard(),
        parse_mode="HTML"
    )
    return SELECTING_FORTUNE

def main():
    logging.basicConfig(level=logging.INFO)
    init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            SELECTING_FORTUNE: [
                CallbackQueryHandler(handle_fortune_choice, pattern="^[1-9]$|^10$"),
                CallbackQueryHandler(buy_premium, pattern="^buy_premium$"),
                CallbackQueryHandler(back_to_menu, pattern="^back_to_menu$")
            ],
            HANDLE_FORTUNE: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_user_input)]
        },
        fallbacks=[CommandHandler("start", start)],
        per_user=True,
        per_chat=True
    )

    app.add_handler(conv_handler)
    app.add_handler(PreCheckoutQueryHandler(precheckout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))

    logging.info("🤖 Bot started")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()