import asyncio
import logging
import os
import ssl
from typing import Optional

import aiohttp
from aiohttp import web
import asyncpg
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
SELF_URL = os.getenv("SELF_URL", "").strip().rstrip("/")
PORT = int(os.getenv("PORT", "10000"))
KEEPALIVE_INTERVAL = int(os.getenv("KEEPALIVE_INTERVAL", "600"))
SEED_DEMO = os.getenv("SEED_DEMO", "0").strip() == "1"

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN ko'rsatilmagan!")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL ko'rsatilmagan!")

router = Router()
db_pool: Optional[asyncpg.Pool] = None

SECTION_LABELS = {
    "practical": "🧪 Amaliy ishlar",
    "independent": "📝 Mustaqil ishlar",
    "video": "🎬 Video darslar",
}


class AdminStates(StatesGroup):
    waiting_subject_name = State()
    waiting_material_title = State()
    waiting_material_content = State()
    waiting_new_admin_id = State()


def get_pool() -> asyncpg.Pool:
    if db_pool is None:
        raise RuntimeError("DB pool hali ishga tushmagan")
    return db_pool


def is_super_admin(user_id: Optional[int]) -> bool:
    return user_id is not None and user_id in ADMIN_IDS


async def get_admin_ids() -> set[int]:
    ids = set(ADMIN_IDS)
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM admins")
    for row in rows:
        ids.add(int(row["user_id"]))
    return ids


async def is_admin_async(user_id: Optional[int]) -> bool:
    if user_id is None:
        return False
    return user_id in await get_admin_ids()


async def init_db() -> None:
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS admins (
                user_id BIGINT PRIMARY KEY,
                added_by BIGINT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS subjects (
                id SERIAL PRIMARY KEY,
                name TEXT UNIQUE NOT NULL
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS materials (
                id SERIAL PRIMARY KEY,
                subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
                section TEXT NOT NULL CHECK(section IN ('practical', 'independent', 'video')),
                title TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('document', 'video', 'link')),
                file_id TEXT,
                url TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
            """
        )
        for uid in ADMIN_IDS:
            await conn.execute(
                """
                INSERT INTO admins (user_id, added_by)
                VALUES ($1, $2)
                ON CONFLICT (user_id) DO NOTHING
                """,
                uid,
                uid,
            )

        if SEED_DEMO:
            subj_cnt = await conn.fetchval("SELECT COUNT(*) FROM subjects")
            adm_cnt = await conn.fetchval("SELECT COUNT(*) FROM admins")
            if subj_cnt == 0 and adm_cnt <= len(ADMIN_IDS):
                subject_name = "Kompyuter ko'rish (KK2606)"
                await conn.execute(
                    """
                    INSERT INTO subjects (name)
                    VALUES ($1)
                    ON CONFLICT (name) DO NOTHING
                    """,
                    subject_name,
                )
                subj_id = await conn.fetchval(
                    "SELECT id FROM subjects WHERE name = $1", subject_name
                )
                if subj_id is not None:
                    seed_items = [
                        ("practical", "A1. MATLABda tasvirni yuklash va ko'rsatish"),
                        ("practical", "A2. Tasvirni o'qish va atributlarni tekshirish"),
                        ("practical", "A3. Gistogramma va kontrast tahlili (imhist, imadjust, histeq)"),
                        ("video", "M1. Kompyuter ko'rishga kirish"),
                    ]
                    for section, title in seed_items:
                        await conn.execute(
                            """
                            INSERT INTO materials (subject_id, section, title, kind, file_id, url)
                            VALUES ($1, $2, $3, 'link', NULL, 'https://example.com')
                            """,
                            subj_id,
                            section,
                            title,
                        )


async def get_subjects():
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT id, name FROM subjects ORDER BY name ASC")
    return [(r["id"], r["name"]) for r in rows]


async def get_materials(subject_id: int, section: str):
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, title, kind, file_id, url
            FROM materials
            WHERE subject_id = $1 AND section = $2
            ORDER BY id DESC
            """,
            subject_id,
            section,
        )
    return [(r["id"], r["title"], r["kind"], r["file_id"], r["url"]) for r in rows]


async def get_material(material_id: int):
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, title, kind, file_id, url FROM materials WHERE id = $1",
            material_id,
        )
    if not row:
        return None
    return (row["id"], row["title"], row["kind"], row["file_id"], row["url"])


async def subjects_keyboard(subjects, user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"📚 {name}", callback_data=f"subj:{sid}")]
        for sid, name in subjects
    ]
    if await is_admin_async(user_id):
        rows.append(
            [InlineKeyboardButton(text="➕ Yangi fan qo'shish", callback_data="adm:add_subj")]
        )
    if is_super_admin(user_id):
        rows.append(
            [InlineKeyboardButton(text="👑 Adminlarni boshqarish", callback_data="adm:admins")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def sections_keyboard(subject_id: int, user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=label, callback_data=f"sec:{subject_id}:{key}")]
        for key, label in SECTION_LABELS.items()
    ]
    if await is_admin_async(user_id):
        rows.append(
            [
                InlineKeyboardButton(
                    text="➕ Amaliy", callback_data=f"adm:add:{subject_id}:practical"
                ),
                InlineKeyboardButton(
                    text="➕ Mustaqil", callback_data=f"adm:add:{subject_id}:independent"
                ),
                InlineKeyboardButton(
                    text="➕ Video", callback_data=f"adm:add:{subject_id}:video"
                ),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗑 Fanni o'chirish", callback_data=f"adm:del_subj:{subject_id}"
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text="⬅️ Fanlarga qaytish", callback_data="back:subjects")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    user_id = message.from_user.id
    subjects = await get_subjects()
    role_note = ""
    if is_super_admin(user_id):
        role_note = " (Super-admin rejimi faol)"
    elif await is_admin_async(user_id):
        role_note = " (Admin rejimi faol)"
    await message.answer(
        f"Assalomu alaykum!{role_note}\n"
        "Kerakli fanni tanlang — ichida <b>Amaliy ishlar</b>, "
        "<b>Mustaqil ishlar</b> va <b>Video darslar</b> alohida bo‘limlarda joylashgan.",
        reply_markup=await subjects_keyboard(subjects, user_id),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "back:subjects")
async def back_to_subjects(callback: CallbackQuery) -> None:
    subjects = await get_subjects()
    await callback.message.edit_text(
        "Fanlar ro‘yxati:",
        reply_markup=await subjects_keyboard(subjects, callback.from_user.id),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("subj:"))
async def open_subject(callback: CallbackQuery) -> None:
    subject_id = int(callback.data.split(":")[1])
    pool = get_pool()
    async with pool.acquire() as conn:
        name = await conn.fetchval("SELECT name FROM subjects WHERE id = $1", subject_id)
    if not name:
        await callback.answer("Fan topilmadi", show_alert=True)
        return
    await callback.message.edit_text(
        f"📚 <b>{name}</b>\nBo‘limni tanlang:",
        reply_markup=await sections_keyboard(subject_id, callback.from_user.id),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("sec:"))
async def open_section(callback: CallbackQuery) -> None:
    _, subj_str, section = callback.data.split(":")
    subject_id = int(subj_str)
    items = await get_materials(subject_id, section)
    label = SECTION_LABELS.get(section, section)

    rows = []
    for mid, title, *_ in items:
        row = [InlineKeyboardButton(text=f"📄 {title}", callback_data=f"mat:{mid}")]
        if await is_admin_async(callback.from_user.id):
            row.append(InlineKeyboardButton(text="🗑", callback_data=f"adm:del_mat:{mid}"))
        rows.append(row)

    if await is_admin_async(callback.from_user.id):
        rows.append(
            [
                InlineKeyboardButton(
                    text="➕ Shu bo‘limga yuklash",
                    callback_data=f"adm:add:{subject_id}:{section}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text="⬅️ Fanga qaytish", callback_data=f"subj:{subject_id}")]
    )

    text = (
        f"{label}\n\n"
        + ("Hali material yuklanmagan." if not items else "Kerakli materialni tanlang:")
    )
    await callback.message.edit_text(
        text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )
    await callback.answer()


@router.callback_query(F.data.startswith("mat:"))
async def send_material(callback: CallbackQuery) -> None:
    material_id = int(callback.data.split(":")[1])
    item = await get_material(material_id)
    if not item:
        await callback.answer("Material topilmadi", show_alert=True)
        return
    _, title, kind, file_id, url = item

    kb = None
    if await is_admin_async(callback.from_user.id):
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🗑 O'chirish", callback_data=f"adm:del_mat:{material_id}"
                    )
                ]
            ]
        )

    if kind == "document" and file_id:
        await callback.message.answer_document(
            file_id, caption=f"📄 {title}", reply_markup=kb
        )
    elif kind == "video" and file_id:
        await callback.message.answer_video(
            file_id, caption=f"🎬 {title}", reply_markup=kb
        )
    else:
        await callback.message.answer(
            f"🔗 <b>{title}</b>\n{url or 'Havola yo‘q'}",
            parse_mode="HTML",
            reply_markup=kb,
        )
    await callback.answer()


@router.callback_query(F.data == "adm:add_subj")
async def admin_add_subject_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not await is_admin_async(callback.from_user.id):
        await callback.answer("Faqat admin qo‘sha oladi", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_subject_name)
    await callback.message.answer(
        "Yangi fan nomini kiriting (masalan: <i>Kompyuter tarmoqlari</i>):",
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(AdminStates.waiting_subject_name)
async def admin_add_subject_save(message: Message, state: FSMContext) -> None:
    if not await is_admin_async(message.from_user.id):
        return
    name = (message.text or "").strip()
    if not name:
        await message.answer("Fan nomi bo‘sh bo‘lmasin.")
        return
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO subjects (name) VALUES ($1) ON CONFLICT (name) DO NOTHING",
            name,
        )
    await state.clear()
    subjects = await get_subjects()
    await message.answer(
        f"✅ Fan saqlandi: <b>{name}</b>",
        reply_markup=await subjects_keyboard(subjects, message.from_user.id),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("adm:del_subj:"))
async def admin_delete_subject(callback: CallbackQuery) -> None:
    if not await is_admin_async(callback.from_user.id):
        await callback.answer("Faqat admin o‘chira oladi", show_alert=True)
        return
    subject_id = int(callback.data.split(":")[2])
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM subjects WHERE id = $1", subject_id)
    subjects = await get_subjects()
    await callback.message.edit_text(
        "✅ Fan o‘chirildi.\nFanlar ro‘yxati:",
        reply_markup=await subjects_keyboard(subjects, callback.from_user.id),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:add:"))
async def admin_add_material_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not await is_admin_async(callback.from_user.id):
        await callback.answer("Faqat admin yuklay oladi", show_alert=True)
        return
    _, _, subj_str, section = callback.data.split(":")
    await state.update_data(subject_id=int(subj_str), section=section)
    await state.set_state(AdminStates.waiting_material_title)
    await callback.message.answer(
        f"<b>{SECTION_LABELS[section]}</b> uchun nom kiriting (masalan: <i>A6. Canny edge detection</i>):",
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(AdminStates.waiting_material_title)
async def admin_add_material_title(message: Message, state: FSMContext) -> None:
    if not await is_admin_async(message.from_user.id):
        return
    title = (message.text or "").strip()
    if not title:
        await message.answer("Nom bo‘sh bo‘lmasin.")
        return
    await state.update_data(title=title)
    await state.set_state(AdminStates.waiting_material_content)
    await message.answer(
        "Endi <b>fayl (PDF/DOCX/ZIP)</b>, <b>video</b> yoki <b>havola (URL)</b> yuboring:",
        parse_mode="HTML",
    )


@router.message(AdminStates.waiting_material_content)
async def admin_add_material_save(message: Message, state: FSMContext) -> None:
    if not await is_admin_async(message.from_user.id):
        return
    data = await state.get_data()
    subject_id = data["subject_id"]
    section = data["section"]
    title = data["title"]

    kind, file_id, url = None, None, None
    if message.document:
        kind = "document"
        file_id = message.document.file_id
    elif message.video:
        kind = "video"
        file_id = message.video.file_id
    elif message.text and message.text.strip().startswith(("http://", "https://")):
        kind = "link"
        url = message.text.strip()
    else:
        await message.answer("Fayl, video yoki http(s) havola yuboring.")
        return

    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO materials (subject_id, section, title, kind, file_id, url)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            subject_id,
            section,
            title,
            kind,
            file_id,
            url,
        )

    await state.clear()
    await message.answer(
        f"✅ Yuklandi!\nBo‘lim: {SECTION_LABELS[section]}\nNomi: <b>{title}</b>",
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("adm:del_mat:"))
async def admin_delete_material(callback: CallbackQuery) -> None:
    if not await is_admin_async(callback.from_user.id):
        await callback.answer("Faqat admin o‘chira oladi", show_alert=True)
        return
    material_id = int(callback.data.split(":")[2])
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM materials WHERE id = $1", material_id)
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer("Material o‘chirildi", show_alert=True)


@router.callback_query(F.data == "adm:admins")
async def admin_manage_list(callback: CallbackQuery) -> None:
    if not is_super_admin(callback.from_user.id):
        await callback.answer("Faqat asosiy admin boshqara oladi", show_alert=True)
        return
    ids = sorted(await get_admin_ids())
    rows = [
        [
            InlineKeyboardButton(
                text=f"🗑 {uid}" + (" (asosiy)" if uid in ADMIN_IDS else ""),
                callback_data=f"adm:del_admin:{uid}",
            )
        ]
        for uid in ids
    ]
    rows.append([InlineKeyboardButton(text="➕ Admin qo'shish", callback_data="adm:add_admin")])
    rows.append([InlineKeyboardButton(text="⬅️ Fanlarga qaytish", callback_data="back:subjects")])

    text = "👑 <b>Adminlar ro‘yxati:</b>\n" + "\n".join(
        f"• <code>{uid}</code>" for uid in ids
    )
    await callback.message.edit_text(
        text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(F.data == "adm:add_admin")
async def admin_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_super_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_new_admin_id)
    await callback.message.answer(
        "Yangi adminning <b>Telegram ID</b> raqamini yuboring (masalan: <code>987654321</code>):",
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(AdminStates.waiting_new_admin_id)
async def admin_add_save(message: Message, state: FSMContext) -> None:
    if not is_super_admin(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("Faqat raqamdan iborat Telegram ID kiriting.")
        return
    new_id = int(raw)
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO admins (user_id, added_by)
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO NOTHING
            """,
            new_id,
            message.from_user.id,
        )
    await state.clear()
    await message.answer(f"✅ Admin qo‘shildi: <code>{new_id}</code>", parse_mode="HTML")


@router.callback_query(F.data.startswith("adm:del_admin:"))
async def admin_delete(callback: CallbackQuery) -> None:
    if not is_super_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True)
        return
    target_id = int(callback.data.split(":")[2])
    if target_id in ADMIN_IDS:
        await callback.answer("Asosiy (.env) adminni o‘chirib bo‘lmaydi", show_alert=True)
        return
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM admins WHERE user_id = $1", target_id)
    await callback.answer("Admin o‘chirildi")
    await admin_manage_list(callback)


async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text="OK")


async def keep_alive_loop() -> None:
    if not SELF_URL:
        return
    target = f"{SELF_URL}/health"
    async with aiohttp.ClientSession() as session:
        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            try:
                async with session.get(target, timeout=15) as resp:
                    logger.info("Keep-alive ping %s -> %s", target, resp.status)
            except Exception as exc:
                logger.warning("Keep-alive xatosi: %s", exc)


async def main() -> None:
    global db_pool
        ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE
    db_pool = await asyncpg.create_pool(
        DATABASE_URL,
        min_size=1,
        max_size=5,
        ssl=ssl_ctx,
        statement_cache_size=0,
    )


    await init_db()
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)

    app = web.Application()
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    keep_task = asyncio.create_task(keep_alive_loop())
    try:
        await dp.start_polling(bot)
    finally:
        keep_task.cancel()
        await runner.cleanup()
        if db_pool is not None:
            await db_pool.close()


if __name__ == "__main__":
    asyncio.run(main())
