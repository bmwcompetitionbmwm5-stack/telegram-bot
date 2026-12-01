import asyncio
import logging
import os
import re

import httpx
from google import genai
from google.genai import types
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import Forbidden, RetryAfter
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

# ====== SOZLAMALAR ======
# Tokenlar kod ichida emas, serverning maxfiy sozlamalarida (environment variables) turadi
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)

if not TELEGRAM_TOKEN or not GEMINI_API_KEY:
    raise SystemExit(
        "TELEGRAM_TOKEN va GEMINI_API_KEY sozlanmagan. "
        "Ularni Render'dagi Environment bo'limiga kiriting."
    )

# Birinchisi ishlamasa, bot keyingisini sinaydi
MODELLAR = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash"]
MAX_HISTORY = 20  # har bir foydalanuvchi uchun saqlanadigan oxirgi xabarlar soni

SYSTEM_PROMPT = (
    "Sen foydalanuvchining Telegram'dagi aqlli AI yordamchisisan. "
    "Foydalanuvchi qaysi tilda yozsa, o'sha tilda javob ber (asosan o'zbek tilida). "
    "Javoblaring aniq, do'stona va tushunarli bo'lsin. Telegram uchun juda uzun yozma."
)

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # tokenni logda ko'rsatmaslik uchun

client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options=types.HttpOptions(timeout=30000),
)

# Har bir foydalanuvchi uchun suhbat tarixi (bot qayta ishga tushsa, tozalanadi)
suhbatlar: dict[int, list[types.Content]] = {}


# ====== FOYDALANUVCHILAR BAZASI (Supabase) ======
http = httpx.AsyncClient(timeout=15)
bazadagilar: set[int] = set()  # shu ishga tushishda bazaga yozilganlar (keshi)


def baza_ulangan() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY)


def baza_headers() -> dict:
    headers = {"apikey": SUPABASE_KEY, "Content-Type": "application/json"}
    if SUPABASE_KEY.startswith("eyJ"):  # eski turdagi (JWT) kalit
        headers["Authorization"] = f"Bearer {SUPABASE_KEY}"
    return headers


async def foydalanuvchi_qosh(user_id: int):
    if not baza_ulangan() or user_id in bazadagilar:
        return
    try:
        r = await http.post(
            f"{SUPABASE_URL}/rest/v1/users?on_conflict=id",
            headers={
                **baza_headers(),
                "Prefer": "resolution=ignore-duplicates,return=minimal",
            },
            json={"id": user_id},
        )
        r.raise_for_status()
        bazadagilar.add(user_id)
    except Exception as e:
        logging.warning("Bazaga yozib bo'lmadi: %s", e)


async def hamma_foydalanuvchilar() -> list[int]:
    ids: list[int] = []
    offset = 0
    while True:
        r = await http.get(
            f"{SUPABASE_URL}/rest/v1/users",
            headers=baza_headers(),
            params={"select": "id", "order": "id", "limit": 1000, "offset": offset},
        )
        r.raise_for_status()
        qatorlar = r.json()
        ids += [q["id"] for q in qatorlar]
        if len(qatorlar) < 1000:
            break
        offset += 1000
    return ids


# ====== GEMINI ======
def xabar(rol: str, matn: str) -> types.Content:
    return types.Content(role=rol, parts=[types.Part(text=matn)])


async def gemini_javob(tarix):
    oxirgi_xato = None
    for model in MODELLAR:
        for urinish in range(2):
            try:
                response = await client.aio.models.generate_content(
                    model=model,
                    contents=tarix,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_PROMPT,
                        max_output_tokens=1024,
                    ),
                )
                if response.text:
                    return response.text
            except Exception as e:
                oxirgi_xato = e
                logging.warning("%s modeli xato berdi: %s", model, e)
                await asyncio.sleep(2)
    raise oxirgi_xato or ValueError("Model bo'sh javob qaytardi")


# ====== ODDIY FOYDALANUVCHI BUYRUQLARI ======
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await foydalanuvchi_qosh(update.effective_user.id)
    await update.message.reply_text(
        "Salom! 👋 Men AI yordamchiman 🤖\n"
        "Menga istalgan savolingizni yozing.\n\n"
        "/reset - suhbatni noldan boshlash"
    )


async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    suhbatlar.pop(update.effective_user.id, None)
    await update.message.reply_text("Suhbat tozalandi ✅ Yangidan boshlaymiz!")


async def javob(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    matn = update.message.text
    await foydalanuvchi_qosh(user_id)

    tarix = suhbatlar.setdefault(user_id, [])
    tarix.append(xabar("user", matn))

    # Tarixni qisqartirish (birinchi xabar doim "user" bo'lishi kerak)
    del tarix[:-MAX_HISTORY]
    while tarix and tarix[0].role != "user":
        tarix.pop(0)

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action=ChatAction.TYPING
    )

    try:
        javob_matni = await gemini_javob(tarix)
    except Exception as e:
        logging.exception("Gemini API xatosi: %s", e)
        tarix.pop()  # xato bo'lgan xabarni tarixdan olib tashlaymiz
        await update.message.reply_text(
            "Kechirasiz, hozir javob bera olmadim 😔 Birozdan keyin qayta urinib ko'ring."
        )
        return

    tarix.append(xabar("model", javob_matni))

    # Telegram bitta xabarda 4096 belgidan ko'pini qabul qilmaydi
    for i in range(0, len(javob_matni), 4000):
        await update.message.reply_text(javob_matni[i : i + 4000])


# ====== ADMIN BUYRUQLARI (faqat ADMIN_ID uchun) ======
def admin_mi(update: Update) -> bool:
    return bool(ADMIN_ID) and update.effective_user.id == ADMIN_ID


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_mi(update):
        return
    if not baza_ulangan():
        await update.message.reply_text("Baza ulanmagan (SUPABASE_URL va SUPABASE_KEY yo'q).")
        return
    try:
        soni = len(await hamma_foydalanuvchilar())
    except Exception as e:
        logging.exception("Statistika xatosi: %s", e)
        await update.message.reply_text("Bazadan o'qib bo'lmadi. Loglarni tekshiring.")
        return
    await update.message.reply_text(f"👥 Foydalanuvchilar soni: {soni}")


async def reklama(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/reklama Matn... -> oldindan ko'rsatadi va tasdiq so'raydi."""
    if not admin_mi(update):
        return
    if not baza_ulangan():
        await update.message.reply_text("Baza ulanmagan (SUPABASE_URL va SUPABASE_KEY yo'q).")
        return

    matn = re.sub(r"^/reklama(@\w+)?\s*", "", update.message.text).strip()
    if not matn:
        await update.message.reply_text(
            "Reklama matnini buyruqdan keyin yozing:\n/reklama Salom, yangi aksiya boshlandi!"
        )
        return
    if len(matn) > 4000:
        await update.message.reply_text("Matn juda uzun (4000 belgigacha bo'lsin).")
        return

    context.bot_data["reklama"] = matn
    tugmalar = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Hammaga yuborish", callback_data="reklama_yuborish"),
            InlineKeyboardButton("❌ Bekor qilish", callback_data="reklama_bekor"),
        ]]
    )
    await update.message.reply_text(f"Mana shunday ko'rinadi:\n\n{matn}", reply_markup=tugmalar)


async def reklama_tugma(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not ADMIN_ID or q.from_user.id != ADMIN_ID:
        return

    if q.data == "reklama_bekor":
        context.bot_data.pop("reklama", None)
        await q.edit_message_text("Bekor qilindi.")
        return

    matn = context.bot_data.pop("reklama", None)
    if not matn:
        await q.edit_message_text("Matn topilmadi. /reklama ni qaytadan yuboring.")
        return

    await q.edit_message_text("Yuborilmoqda... ⏳")
    try:
        ids = await hamma_foydalanuvchilar()
    except Exception as e:
        logging.exception("Bazadan o'qishda xato: %s", e)
        await context.bot.send_message(ADMIN_ID, "Bazadan o'qib bo'lmadi. Loglarni tekshiring.")
        return

    yuborildi = bloklagan = xato = 0
    for uid in ids:
        try:
            await context.bot.send_message(uid, matn)
            yuborildi += 1
        except Forbidden:  # foydalanuvchi botni bloklagan
            bloklagan += 1
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            try:
                await context.bot.send_message(uid, matn)
                yuborildi += 1
            except Exception:
                xato += 1
        except Exception:
            xato += 1
        await asyncio.sleep(0.06)  # Telegram limiti (soniyasiga ~30 ta) dan oshmaslik uchun

    await context.bot.send_message(
        ADMIN_ID,
        f"✅ Tugadi.\nYuborildi: {yuborildi}\nBloklagan: {bloklagan}\nXato: {xato}",
    )


def main():
    app = (
        ApplicationBuilder()
        .token(TELEGRAM_TOKEN)
        .concurrent_updates(True)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("reset", reset))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("reklama", reklama))
    app.add_handler(CallbackQueryHandler(reklama_tugma, pattern=r"^reklama_(yuborish|bekor)$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, javob))

    # Render o'zi RENDER_EXTERNAL_URL va PORT beradi -> webhook rejimi.
    # Kompyuteringizda bu o'zgaruvchilar yo'q -> oddiy polling rejimi.
    base_url = os.environ.get("RENDER_EXTERNAL_URL")
    if base_url:
        secret = os.environ.get("WEBHOOK_SECRET")
        if not secret:
            raise SystemExit("WEBHOOK_SECRET sozlanmagan (Render > Environment).")
        port = int(os.environ.get("PORT", "10000"))
        print("✅ Bot ishga tushdi (webhook rejimi)!")
        app.run_webhook(
            listen="0.0.0.0",
            port=port,
            url_path="telegram-webhook",
            webhook_url=f"{base_url}/telegram-webhook",
            secret_token=secret,
        )
    else:
        print("✅ Bot ishga tushdi (polling rejimi)!")
        app.run_polling()


if __name__ == "__main__":
    main()
