import asyncio
import io
import logging
import os
import re

import httpx
from google import genai
from google.genai import types
from PIL import Image, ImageFilter, ImageOps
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
MAX_RASM_HAJMI = 15 * 1024 * 1024  # 15 MB

SYSTEM_PROMPT = (
    "Sen foydalanuvchining Telegram'dagi aqlli AI yordamchisisan. "
    "Foydalanuvchi qaysi tilda yozsa, o'sha tilda javob ber (asosan o'zbek tilida). "
    "Javoblaring aniq, do'stona va tushunarli bo'lsin. Telegram uchun juda uzun yozma."
)

# Rasmga yozilgan izohda shu so'zlar bo'lsa, rasm tiniqlashtiriladi (Gemini'ga yuborilmaydi)
YAXSHILASH_SOZLARI = re.compile(r"tiniq|aniqlash|yaxshila|ravshan|sharpen|enhance|unblur", re.I)
STANDART_RASM_SAVOLI = (
    "Bu rasmda nima borligini qisqa tushuntir. "
    "Agar rasmda matn bo'lsa, uni o'qib, o'zbek tiliga tarjima qil."
)

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # tokenni logda ko'rsatmaslik uchun

client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options=types.HttpOptions(timeout=60000),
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


def tarixni_qisqartir(tarix: list[types.Content]):
    # Oxirgi MAX_HISTORY ta xabarni qoldiramiz (birinchi xabar doim "user" bo'lishi kerak)
    del tarix[:-MAX_HISTORY]
    while tarix and tarix[0].role != "user":
        tarix.pop(0)


async def gemini_javob(contents):
    oxirgi_xato = None
    for model in MODELLAR:
        for urinish in range(3):
            try:
                response = await client.aio.models.generate_content(
                    model=model,
                    contents=contents,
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
                await asyncio.sleep(3 * (urinish + 1))
    raise oxirgi_xato or ValueError("Model bo'sh javob qaytardi")


async def javob_yubor(update: Update, matn: str):
    # Telegram bitta xabarda 4096 belgidan ko'pini qabul qilmaydi
    for i in range(0, len(matn), 4000):
        await update.message.reply_text(matn[i : i + 4000])


# ====== ODDIY FOYDALANUVCHI BUYRUQLARI ======
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await foydalanuvchi_qosh(update.effective_user.id)
    await update.message.reply_text(
        "Salom! 👋 Men AI yordamchiman 🤖\n"
        "Menga istalgan savolingizni yozing yoki rasm yuboring:\n"
        "• rasm yuborsangiz, men uni tushuntiraman yoki undagi matnni tarjima qilaman\n"
        "• rasmga \"tiniqlashtir\" deb yozsangiz, uni tiniqlashtiraman\n\n"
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
    tarixni_qisqartir(tarix)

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
    await javob_yubor(update, javob_matni)


# ====== RASMLAR ======
def rasmni_yaxshila(data: bytes) -> bytes:
    """Oddiy tiniqlashtirish: kontrast + o'tkirlik (+ kichik rasmni 2x kattalashtirish).
    Yo'qolgan detallarni tiklay olmaydi, faqat ozgina xira rasmni yaxshilaydi."""
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img).convert("RGB")

    if max(img.size) <= 1600:
        img = img.resize((img.width * 2, img.height * 2), Image.LANCZOS)

    img = ImageOps.autocontrast(img, cutoff=0.5)
    img = img.filter(ImageFilter.UnsharpMask(radius=2, percent=160, threshold=2))

    chiqish = io.BytesIO()
    img.save(chiqish, format="JPEG", quality=95)
    return chiqish.getvalue()


async def rasm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    await foydalanuvchi_qosh(user_id)

    if msg.photo:
        fayl_obyekti = msg.photo[-1]
        mime = "image/jpeg"
    else:
        fayl_obyekti = msg.document
        mime = fayl_obyekti.mime_type or "image/jpeg"

    if fayl_obyekti.file_size and fayl_obyekti.file_size > MAX_RASM_HAJMI:
        await msg.reply_text("Rasm juda katta (15 MB gacha bo'lsin).")
        return

    try:
        fayl = await fayl_obyekti.get_file()
        data = bytes(await fayl.download_as_bytearray())
    except Exception as e:
        logging.exception("Rasmni yuklab olib bo'lmadi: %s", e)
        await msg.reply_text("Rasmni yuklab ola olmadim 😔 Qayta yuborib ko'ring.")
        return

    sarlavha = (msg.caption or "").strip()

    # 1) Tiniqlashtirish
    if sarlavha and YAXSHILASH_SOZLARI.search(sarlavha):
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
        try:
            natija = await asyncio.to_thread(rasmni_yaxshila, data)
        except Exception as e:
            logging.exception("Rasmni qayta ishlashda xato: %s", e)
            await msg.reply_text("Rasmni qayta ishlab bo'lmadi 😔 Boshqa rasm yuborib ko'ring.")
            return
        await msg.reply_document(
            document=io.BytesIO(natija),
            filename="tiniq.jpg",
            caption=(
                "✅ Tayyor! Eslatma: bu oddiy tiniqlashtirish, "
                "juda xira rasmdagi yo'qolgan detallarni tiklay olmaydi."
            ),
        )
        return

    # 2) Rasmni tushunish / matnni tarjima qilish (Gemini)
    savol = sarlavha or STANDART_RASM_SAVOLI
    tarix = suhbatlar.setdefault(user_id, [])
    rasm_xabari = types.Content(
        role="user",
        parts=[types.Part.from_bytes(data=data, mime_type=mime), types.Part(text=savol)],
    )

    await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    try:
        javob_matni = await gemini_javob(tarix + [rasm_xabari])
    except Exception as e:
        logging.exception("Gemini API xatosi (rasm): %s", e)
        await msg.reply_text(
            "Kechirasiz, rasmni hozir ko'rib chiqa olmadim 😔 Birozdan keyin qayta urinib ko'ring."
        )
        return

    # Tarixda rasmning o'zini emas, faqat matnni saqlaymiz (xotira tejash uchun)
    tarix.append(xabar("user", f"[Foydalanuvchi rasm yubordi] {savol}"))
    tarix.append(xabar("model", javob_matni))
    tarixni_qisqartir(tarix)
    await javob_yubor(update, javob_matni)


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
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, rasm))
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
