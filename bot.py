import asyncio
import logging
import os

from google import genai
from google.genai import types
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

# ====== SOZLAMALAR ======
# Tokenlar kod ichida emas, serverning maxfiy sozlamalarida (environment variables) turadi
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")

if not TELEGRAM_TOKEN or not GEMINI_API_KEY:
    raise SystemExit(
        "TELEGRAM_TOKEN va GEMINI_API_KEY sozlanmagan. "
        "Ularni Render'dagi Environment bo'limiga kiriting."
    )

# Birinchisi band bo'lsa, bot keyingisini sinaydi
MODELLAR = ["gemini-2.5-flash", "gemini-flash-lite-latest", "gemini-flash-latest"]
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


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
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


def main():
    app = (
        ApplicationBuilder()
        .token(TELEGRAM_TOKEN)
        .concurrent_updates(True)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("reset", reset))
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
