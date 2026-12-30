import os
import asyncio
import logging
import html
from datetime import datetime

from dotenv import load_dotenv
load_dotenv()

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
    BotCommand,
    MenuButtonCommands,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest as _BadRequest, RetryAfter
from telegram import InputMediaPhoto, InputMediaVideo
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ConversationHandler,
    ContextTypes,
    PicklePersistence,
    filters,
)

from database import Database, DB_PATH

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


def parse_admin_ids():
    raw = os.getenv("ADMIN_IDS", "") or os.getenv("ADMIN_ID", "")
    ids = set()
    for part in raw.replace(" ", "").split(","):
        if part.isdigit():
            ids.add(int(part))
    return ids


ADMIN_IDS = parse_admin_ids()

TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TOKEN")
if not TOKEN:
    raise RuntimeError("BOT_TOKEN/TOKEN environment variable is not set")

db = Database()

# ---------------------------------------------------------------------------
# Conversation states
# ---------------------------------------------------------------------------
(
    ADD_BTN, ADD_BTN_COLOR, RENAME_BTN, RENAME_BTN_COLOR, ADD_CONTENT,
    SET_CONTACT, SET_WELCOME, SET_MENU_TEXT, SET_SUBMENU_TEXT, SET_PHONE,
    BROADCAST, RESTORE_DB,
) = range(12)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
CONTACT_BTN = "🛒 ثبت سفارش / تماس با ما"
ADMIN_BTN = "🔧 پنل مدیریت"
BACK_HOME_BTN = "🔙 بازگشت به منوی اصلی"
SEARCH_BTN = "🔍 جستجو"
BACK_UP_BTN = "🔙 بازگشت"
PREV_PAGE_BTN = "⬅️ صفحه قبل"
NEXT_PAGE_BTN = "➡️ صفحه بعد"
DIVIDER = "➖➖➖➖➖➖➖➖➖➖"

GLASS_MODE_KEY = "glass_mode"
WELCOME_TEXT_KEY = "welcome_text"
CONTACT_TEXT_KEY = "contact_text"
CONTACT_PHONE_KEY = "contact_phone"
MAIN_MENU_TEXT_KEY = "main_menu_text"
SUBMENU_TEXT_KEY = "submenu_text"

WELCOME_TEXT_DEFAULT = (
    "👋 به ربات ما خوش آمدید!\nاز منوی زیر گزینه مورد نظر خود را انتخاب کنید."
)
MAIN_MENU_TEXT_DEFAULT = "لطفاً یک گزینه را انتخاب کنید:"
CONTACT_TEXT_DEFAULT = "برای ثبت سفارش با شماره زیر تماس بگیرید:\n09120000000"
CONTACT_PHONE_DEFAULT = "09120000000"

SUBMENU_PLACEHOLDER = "\u2063"
CLEAR_SENTINEL = "-"
PAGE_SIZE = 8
MAX_TRACKED_MESSAGES = 500

COLOR_EMOJIS = {
    "red": "🔴", "orange": "🟠", "yellow": "🟡", "green": "🟢",
    "blue": "🔵", "purple": "🟣", "brown": "🟤", "black": "⚫", "white": "⚪",
}
COLOR_PREFIX_CHARS = list(COLOR_EMOJIS.values())


def strip_color(title: str) -> str:
    if title and title[0] in COLOR_PREFIX_CHARS:
        return title[1:].lstrip()
    return title


def _tree_row_label(title: str) -> str:
    return title


def color_picker_kb(callback_prefix: str, cancel_callback: str) -> InlineKeyboardMarkup:
    rows = []
    row = []
    for name, emoji in COLOR_EMOJIS.items():
        row.append(InlineKeyboardButton(emoji, callback_data=f"{callback_prefix}_{name}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("⬜ بدون رنگ", callback_data=f"{callback_prefix}_none")])
    rows.append([InlineKeyboardButton("❌ انصراف", callback_data=cancel_callback)])
    return InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def is_glass_mode() -> bool:
    return db.get_setting(GLASS_MODE_KEY) == "1"


def get_main_menu_text() -> str:
    return db.get_setting(MAIN_MENU_TEXT_KEY) or MAIN_MENU_TEXT_DEFAULT


def get_welcome_text() -> str:
    return db.get_setting(WELCOME_TEXT_KEY) or WELCOME_TEXT_DEFAULT


def get_contact_text() -> str:
    return db.get_setting(CONTACT_TEXT_KEY) or CONTACT_TEXT_DEFAULT


def get_contact_phone() -> str:
    return db.get_setting(CONTACT_PHONE_KEY) or CONTACT_PHONE_DEFAULT


ALBUM_MODE_KEY = "album_mode"


def is_album_mode() -> bool:
    return db.get_setting(ALBUM_MODE_KEY) != "0"


def get_submenu_text() -> str:
    val = db.get_setting(SUBMENU_TEXT_KEY)
    return val if val else SUBMENU_PLACEHOLDER


_DIGIT_MAP = {}
for _i in range(10):
    _DIGIT_MAP[0x06F0 + _i] = ord("0") + _i  # Persian digits
    _DIGIT_MAP[0x0660 + _i] = ord("0") + _i  # Arabic-Indic digits


def normalize_digits(text: str) -> str:
    return text.translate(_DIGIT_MAP)


def sanitize_phone(raw: str) -> str:
    raw = normalize_digits(raw.strip())
    digits = ""
    for i, ch in enumerate(raw):
        if ch in "0123456789":
            digits += ch
        elif ch == "+" and i == 0:
            digits += ch
    return digits


def paginate(items, page: int, page_size: int = PAGE_SIZE):
    total_pages = max(1, (len(items) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    return items[start:start + page_size], page, total_pages


def contact_inline_kb(back: bool = False):
    # Telegram rejects tel: URLs in inline buttons, so only a back button is possible.
    if not back:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(BACK_HOME_BTN, callback_data="uhome")]])


def get_contact_message() -> str:
    # Phone is shown as plain ASCII-digit text so Telegram makes it tappable.
    text = get_contact_text()
    phone = normalize_digits(get_contact_phone()).strip()
    if phone and phone not in text:
        text = f"{text}\n\n☎️ {phone}"
    return text


_HTML_ERR = "can't parse entities"


async def _send_html_safe(fn, *args, parse_mode=ParseMode.HTML, **kwargs):
    """Call a Telegram send function with HTML; retry as plain text if the HTML is rejected."""
    try:
        return await fn(*args, parse_mode=parse_mode, **kwargs)
    except _BadRequest as e:
        if parse_mode and _HTML_ERR in str(e).lower():
            return await fn(*args, **kwargs)
        raise


async def safe_edit(query, text=None, reply_markup=None, parse_mode=ParseMode.HTML):
    try:
        if text is not None:
            try:
                await query.edit_message_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
            except _BadRequest as e:
                if parse_mode and _HTML_ERR in str(e).lower():
                    await query.edit_message_text(text, reply_markup=reply_markup)
                else:
                    raise
        else:
            await query.edit_message_reply_markup(reply_markup=reply_markup)
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            raise


def log_admin_activity(update: Update, action: str, details: str = ""):
    user = update.effective_user
    admin_name = f"@{user.username}" if user.username else (user.full_name or str(user.id))
    db.log_activity(user.id, admin_name, action, details)


# ---------------------------------------------------------------------------
# Message tracking (for /clear)
# ---------------------------------------------------------------------------
def track_message(context: ContextTypes.DEFAULT_TYPE, message_id: int):
    ids = context.chat_data.setdefault("msg_ids", [])
    ids.append(message_id)
    if len(ids) > MAX_TRACKED_MESSAGES:
        del ids[0:len(ids) - MAX_TRACKED_MESSAGES]


async def send_text(context, chat_id, text, reply_markup=None, parse_mode=ParseMode.HTML):
    msg = await _send_html_safe(context.bot.send_message, chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode)
    track_message(context, msg.message_id)
    return msg


async def send_photo(context, chat_id, photo, caption=None, reply_markup=None, parse_mode=ParseMode.HTML):
    msg = await _send_html_safe(context.bot.send_photo, chat_id, photo, caption=caption, reply_markup=reply_markup, parse_mode=parse_mode)
    track_message(context, msg.message_id)
    return msg


async def send_document(context, chat_id, document, caption=None, reply_markup=None, parse_mode=ParseMode.HTML):
    msg = await _send_html_safe(context.bot.send_document, chat_id, document, caption=caption, reply_markup=reply_markup, parse_mode=parse_mode)
    track_message(context, msg.message_id)
    return msg


async def send_video(context, chat_id, video, caption=None, reply_markup=None, parse_mode=ParseMode.HTML):
    msg = await _send_html_safe(context.bot.send_video, chat_id, video, caption=caption, reply_markup=reply_markup, parse_mode=parse_mode)
    track_message(context, msg.message_id)
    return msg


async def reply_text(update: Update, context, text, reply_markup=None, parse_mode=ParseMode.HTML):
    msg = await _send_html_safe(update.effective_message.reply_text, text, reply_markup=reply_markup, parse_mode=parse_mode)
    track_message(context, msg.message_id)
    return msg


async def track_incoming(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_message:
        track_message(context, update.effective_message.message_id)


# ---------------------------------------------------------------------------
# Classic (reply-keyboard) mode
# ---------------------------------------------------------------------------
def build_menu_kb_from_items(page_items, parent_id, user_id, page, total_pages):
    rows = []
    row = []
    for item in page_items:
        row.append(KeyboardButton(item["title"]))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if parent_id == 0 and page == 0 and get_order_questions():
        rows.insert(min(1, len(rows)), [KeyboardButton(ORDER_BTN)])

    nav_row = []
    if page > 0:
        nav_row.append(KeyboardButton(PREV_PAGE_BTN))
    if page < total_pages - 1:
        nav_row.append(KeyboardButton(NEXT_PAGE_BTN))
    if nav_row:
        rows.append(nav_row)

    if parent_id == 0:
        rows.append([KeyboardButton(CONTACT_BTN), KeyboardButton(SEARCH_BTN)])
        if is_admin(user_id):
            rows.append([KeyboardButton(ADMIN_BTN)])
    else:
        _cur = db.get_button(parent_id)
        _grand = _cur["parent_id"] if _cur else 0
        if _grand:
            rows.append([KeyboardButton(BACK_UP_BTN), KeyboardButton(BACK_HOME_BTN)])
        else:
            rows.append([KeyboardButton(BACK_HOME_BTN)])

    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def build_menu_kb(parent_id, user_id, page=0):
    items = db.get_buttons(parent_id)
    page_items, page, total_pages = paginate(items, page)
    return build_menu_kb_from_items(page_items, parent_id, user_id, page, total_pages), page, total_pages


async def _send_single_media(context, chat_id, ftype, file_id, note):
    if ftype == "photo":
        await send_photo(context, chat_id, file_id, caption=note or None)
    else:
        await send_video(context, chat_id, file_id, caption=note or None)


async def _flush_media_batch(context, chat_id, batch):
    # batch: list of (ftype, file_id, note). Albums hold 2-10 items.
    if not is_album_mode():
        for ftype, file_id, note in batch:
            await _send_single_media(context, chat_id, ftype, file_id, note)
        return
    for i in range(0, len(batch), 10):
        chunk = batch[i:i + 10]
        if len(chunk) == 1:
            ftype, file_id, note = chunk[0]
            await _send_single_media(context, chat_id, ftype, file_id, note)
            continue
        notes = [n for _, _, n in chunk if n]
        shared = "\n\n".join(dict.fromkeys(notes)) or None
        if shared and "<" not in shared:
            shared = shared[:1024]
        media = []
        for idx, (ftype, file_id, note) in enumerate(chunk):
            cls = InputMediaPhoto if ftype == "photo" else InputMediaVideo
            media.append(cls(file_id, caption=shared if idx == 0 else None, parse_mode=ParseMode.HTML))
        try:
            msgs = await context.bot.send_media_group(chat_id, media=media)
            for m in msgs:
                track_message(context, m.message_id)
        except Exception as e:
            logging.getLogger(__name__).warning("send_media_group failed (%s); sending one by one", e)
            for ftype, file_id, note in chunk:
                await _send_single_media(context, chat_id, ftype, file_id, note)


async def _send_section_items(context, chat_id, button_id):
    items = db.get_catalogs(button_id)
    batch = []
    batch_gid = None
    for item in items:
        ftype = item["file_type"]
        note = item["note"] or ""
        if ftype in ("photo", "video"):
            gid = item["media_group_id"]
            if gid:
                if batch and batch_gid != gid:
                    await _flush_media_batch(context, chat_id, batch)
                    batch = []
                batch.append((ftype, item["file_id"], note))
                batch_gid = gid
                continue
            if batch:
                await _flush_media_batch(context, chat_id, batch)
                batch = []
            await _send_single_media(context, chat_id, ftype, item["file_id"], note)
            continue
        if batch:
            await _flush_media_batch(context, chat_id, batch)
            batch = []
        if ftype == "document":
            await send_document(context, chat_id, item["file_id"], caption=note or None)
        else:
            await send_text(context, chat_id, note or item["file_name"] or "")
    if batch:
        await _flush_media_batch(context, chat_id, batch)


async def show_menu(context, chat_id, parent_id, user_id, page=0):
    kb, page, total_pages = build_menu_kb(parent_id, user_id, page)
    context.user_data["menu_page"] = page
    context.user_data["parent_id"] = parent_id

    text = get_main_menu_text() if parent_id == 0 else get_group_header(parent_id)
    if total_pages > 1:
        text = f"{text}\n\n(صفحه {page + 1} از {total_pages})"

    await send_text(context, chat_id, text, reply_markup=kb)


async def enter_button(update: Update, context: ContextTypes.DEFAULT_TYPE, button):
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    await _send_section_items(context, chat_id, button["id"])
    context.user_data["parent_id"] = button["id"]
    context.user_data["menu_page"] = 0
    await show_menu(context, chat_id, button["id"], user_id, page=0)


async def do_search(update: Update, context: ContextTypes.DEFAULT_TYPE, query_text: str):
    chat_id = update.effective_chat.id
    query_text = query_text.strip()
    buttons, contents = db.search(normalize_digits(query_text))
    seen_ids = set()
    rows = []

    for b in buttons:
        if b["id"] in seen_ids:
            continue
        seen_ids.add(b["id"])
        rows.append([InlineKeyboardButton(f"📂 {strip_color(b['title'])}", callback_data=f"ucat_{b['id']}")])

    for c in contents:
        bid = c["button_id"]
        if bid in seen_ids or bid == 0:
            continue
        parent_btn = db.get_button(bid)
        if not parent_btn:
            continue
        seen_ids.add(bid)
        label = c["note"] or c["file_name"] or "مورد"
        rows.append([InlineKeyboardButton(
            f"📄 {label[:30]} ← {strip_color(parent_btn['title'])}", callback_data=f"ucat_{bid}"
        )])

    if not rows:
        await send_text(context, chat_id, "❌ نتیجه‌ای یافت نشد.")
        return

    await send_text(context, chat_id, f"🔍 نتایج جستجو برای «{_esc(query_text)}»:", reply_markup=InlineKeyboardMarkup(rows))


async def search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["awaiting_search"] = True
    await reply_text(update, context, "🔍 عبارت مورد نظر برای جستجو را ارسال کنید:")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return

    text = update.message.text.strip()
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    if context.user_data.get("awaiting_search"):
        context.user_data["awaiting_search"] = False
        await do_search(update, context, text)
        return

    _wf = context.user_data.get("adm_web")
    if _wf and is_admin(user_id):
        if _time.time() - _wf[2] > 600:
            context.user_data.pop("adm_web", None)
        else:
            await web_admin_text(update, context, _wf)
            return

    if is_admin(user_id) and (context.user_data.get("adm_order_add") or context.user_data.get("adm_order_edit") is not None):
        await order_admin_text(update, context, text)
        return

    if context.user_data.get("order") is not None:
        if _order_is_nav(text):
            context.user_data.pop("order", None)
        else:
            await order_answer(update, context, text)
            return

    if is_glass_mode():
        return

    if text == SEARCH_BTN:
        await search_cmd(update, context)
        return

    if text == ORDER_BTN:
        await auto_clean(update, context)
        await order_start(context, chat_id)
        return

    parent_id = context.user_data.get("parent_id", 0)

    if text in (PREV_PAGE_BTN, NEXT_PAGE_BTN, BACK_UP_BTN, BACK_HOME_BTN, CONTACT_BTN):
        await auto_clean(update, context)

    if text == PREV_PAGE_BTN:
        page = context.user_data.get("menu_page", 0)
        await show_menu(context, chat_id, parent_id, user_id, page=max(0, page - 1))
        return

    if text == NEXT_PAGE_BTN:
        page = context.user_data.get("menu_page", 0)
        await show_menu(context, chat_id, parent_id, user_id, page=page + 1)
        return

    if text == BACK_UP_BTN:
        _cur = db.get_button(parent_id) if parent_id else None
        _up = _cur["parent_id"] if _cur else 0
        context.user_data["parent_id"] = _up
        context.user_data["menu_page"] = 0
        await show_menu(context, chat_id, _up, user_id, page=0)
        return

    if text == BACK_HOME_BTN:
        context.user_data["parent_id"] = 0
        context.user_data["menu_page"] = 0
        await show_menu(context, chat_id, 0, user_id, page=0)
        return

    if text == CONTACT_BTN:
        await send_text(context, chat_id, get_contact_message(), reply_markup=contact_inline_kb())
        return

    if text == ADMIN_BTN:
        if is_admin(user_id):
            await admin_cmd(update, context)
        return

    button = db.get_button_by_title_parent(strip_color(text), parent_id)
    if not button and parent_id != 0:
        button = db.get_button_by_title_parent(strip_color(text), 0)
        if button:
            context.user_data["parent_id"] = 0
            parent_id = 0

    if button:
        await auto_clean(update, context)
        await enter_button(update, context, button)
    else:
        await reply_text(update, context, "متوجه نشدم. لطفاً از دکمه‌های منو استفاده کنید.")


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await auto_clean(update, context)
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    context.user_data["parent_id"] = 0
    context.user_data["menu_page"] = 0
    if is_glass_mode():
        await render_user_menu(None, context, 0, 0, user_id, chat_id=chat_id)
    else:
        await show_menu(context, chat_id, 0, user_id, page=0)


async def contact_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await auto_clean(update, context)
    await reply_text(update, context, get_contact_message(), reply_markup=contact_inline_kb())


async def clear_chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    ids = context.chat_data.get("msg_ids", [])
    cmd_msg_id = update.effective_message.message_id
    deleted = 0

    for mid in ids:
        try:
            await context.bot.delete_message(chat_id, mid)
            deleted += 1
        except Exception:
            pass

    try:
        await context.bot.delete_message(chat_id, cmd_msg_id)
    except Exception:
        pass

    context.chat_data["msg_ids"] = []
    notice = await context.bot.send_message(chat_id, f"🧹 {deleted} پیام پاک شد.")
    track_message(context, notice.message_id)


# ---------------------------------------------------------------------------
# Glass (inline) mode
# ---------------------------------------------------------------------------
def build_menu_inline_kb(parent_id, user_id, page=0):
    items = db.get_buttons(parent_id)
    page_items, page, total_pages = paginate(items, page)
    rows = []
    row = []
    for item in page_items:
        row.append(InlineKeyboardButton(item["title"], callback_data=f"ucat_{item['id']}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if parent_id == 0 and page == 0 and get_order_questions():
        rows.insert(min(1, len(rows)), [InlineKeyboardButton(ORDER_BTN, callback_data="uorder")])

    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(PREV_PAGE_BTN, callback_data=f"umenu_{parent_id}_{page - 1}"))
        nav_row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton(NEXT_PAGE_BTN, callback_data=f"umenu_{parent_id}_{page + 1}"))
        rows.append(nav_row)

    if parent_id == 0:
        rows.append([
            InlineKeyboardButton(CONTACT_BTN, callback_data="ucontact"),
            InlineKeyboardButton(SEARCH_BTN, callback_data="usearch"),
        ])
        if is_admin(user_id):
            rows.append([InlineKeyboardButton(ADMIN_BTN, callback_data="admhome")])
    else:
        _cur = db.get_button(parent_id)
        _grand = _cur["parent_id"] if _cur else 0
        if _grand:
            rows.append([
                InlineKeyboardButton("🔙 بازگشت", callback_data=f"uback_{parent_id}"),
                InlineKeyboardButton("🏠 منوی اصلی", callback_data="uhome"),
            ])
        else:
            rows.append([InlineKeyboardButton(BACK_HOME_BTN, callback_data="uhome")])

    return InlineKeyboardMarkup(rows), page, total_pages


async def render_user_menu(query, context, parent_id, page, user_id, chat_id=None):
    kb, page, total_pages = build_menu_inline_kb(parent_id, user_id, page)
    text = get_main_menu_text() if parent_id == 0 else get_group_header(parent_id)
    if total_pages > 1:
        text = f"{text}\n\n(صفحه {page + 1} از {total_pages})"

    if query is not None:
        try:
            await safe_edit(query, text=text, reply_markup=kb)
            return
        except Exception:
            chat_id = chat_id or query.message.chat_id

    if chat_id is not None:
        await send_text(context, chat_id, text, reply_markup=kb)


async def render_user_menu_bottom(query, context, parent_id, page, user_id, chat_id):
    """Send the menu as a NEW message at the bottom, then delete the old one."""
    kb, page, total_pages = build_menu_inline_kb(parent_id, user_id, page)
    text = get_main_menu_text() if parent_id == 0 else get_group_header(parent_id)
    if total_pages > 1:
        text = f"{text}\n\n(صفحه {page + 1} از {total_pages})"
    await send_text(context, chat_id, text, reply_markup=kb)
    try:
        await query.message.delete()
    except Exception:
        pass


async def glass_auto_clean(query, context):
    """Glass-mode auto-clean: delete tracked messages except the tapped menu."""
    if not is_auto_clean():
        return
    chat_id = query.message.chat_id
    keep = query.message.message_id
    old = [m for m in context.chat_data.get("msg_ids", []) if m != keep]
    context.chat_data["msg_ids"] = [keep]
    if old:
        try:
            await _delete_ids(context, chat_id, old)
        except Exception:
            logger.exception("glass_auto_clean failed")


import json as _json
import html as _html

ORDER_BTN = "📝 ثبت سفارش"
ORDER_QUESTIONS_KEY = "order_questions"
ORDER_DEFAULT_QUESTIONS = ["متراژ", "رنگ"]


def _esc(x):
    return _html.escape(str(x), quote=False)


def get_order_questions():
    raw = db.get_setting(ORDER_QUESTIONS_KEY)
    if raw is None or raw == "":
        return list(ORDER_DEFAULT_QUESTIONS)
    try:
        return [str(x) for x in _json.loads(raw) if str(x).strip()]
    except Exception:
        return list(ORDER_DEFAULT_QUESTIONS)


def save_order_questions(qs):
    db.set_setting(ORDER_QUESTIONS_KEY, _json.dumps(qs, ensure_ascii=False))


def _order_is_nav(text):
    if text in (SEARCH_BTN, CONTACT_BTN, BACK_HOME_BTN, BACK_UP_BTN, PREV_PAGE_BTN, NEXT_PAGE_BTN, ADMIN_BTN, ORDER_BTN):
        return True
    return bool(db.get_button_by_title_parent(strip_color(text), 0))


async def _order_back_to_menu(context, chat_id, user_id):
    if is_glass_mode():
        context.user_data["parent_id"] = 0
        context.user_data["menu_page"] = 0
        kb, _p, _t = build_menu_inline_kb(0, user_id, 0)
        await send_text(context, chat_id, get_main_menu_text(), reply_markup=kb)


async def _order_ask(context, chat_id, i, qs):
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ انصراف", callback_data="ordcancel")]])
    await send_text(
        context, chat_id,
        f"📝 ثبت سفارش - سؤال {i + 1} از {len(qs)}\n\n<b>{_esc(qs[i])}</b>\n\nپاسخ خود را بنویسید:",
        reply_markup=kb,
    )


async def order_start(context, chat_id):
    qs = get_order_questions()
    if not qs:
        await send_text(context, chat_id, "❌ فرم سفارش هنوز تنظیم نشده است.")
        return
    context.user_data["order"] = {"q": qs, "a": []}
    await _order_ask(context, chat_id, 0, qs)


async def order_answer(update, context, text):
    st = context.user_data.get("order")
    chat_id = update.effective_chat.id
    qs = st["q"]
    st["a"].append(text[:500])
    context.user_data["order"] = st
    if len(st["a"]) < len(qs):
        await _order_ask(context, chat_id, len(st["a"]), qs)
        return
    lines = [f"• <b>{_esc(q)}</b>: {_esc(a)}" for q, a in zip(qs, st["a"])]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ ارسال سفارش", callback_data="ordsend")],
        [InlineKeyboardButton("❌ انصراف", callback_data="ordcancel")],
    ])
    await send_text(context, chat_id, "📋 خلاصه سفارش شما:\n\n" + "\n".join(lines) + "\n\nارسال شود؟", reply_markup=kb)


async def order_submit(update, context, query):
    st = context.user_data.pop("order", None)
    user = update.effective_user
    if not st or not st.get("q") or len(st.get("a", [])) < len(st["q"]):
        await safe_edit(query, text="⚠️ این فرم منقضی شده است. دوباره «ثبت سفارش» را بزنید.", reply_markup=None)
        return
    answers = [[q, a] for q, a in zip(st["q"], st["a"])]
    oid = db.add_order(user.id, user.username or "", user.full_name or "", _json.dumps(answers, ensure_ascii=False))
    name = _esc(user.full_name or user.id)
    uname = f" (@{_esc(user.username)})" if user.username else ""
    lines = [f"• <b>{_esc(q)}</b>: {_esc(a)}" for q, a in answers]
    text = (
        f"🆕 <b>سفارش جدید #{oid}</b>\n\n"
        f'👤 <a href="tg://user?id={user.id}">{name}</a>{uname}\n'
        f"🆔 <code>{user.id}</code>\n\n" + "\n".join(lines)
    )
    for aid in ADMIN_IDS:
        try:
            await context.bot.send_message(aid, text, parse_mode=ParseMode.HTML)
        except Exception as e:
            logger.warning("order notify to %s failed: %s", aid, e)
    await safe_edit(query, text="✅ سفارش شما ثبت شد. همکاران ما به‌زودی با شما تماس می‌گیرند.", reply_markup=None)
    await _order_back_to_menu(context, query.message.chat_id, user.id)


def _order_admin_home():
    qs = get_order_questions()
    rows = [[InlineKeyboardButton(f"{i + 1}. {q}", callback_data=f"admorderq_{i}")] for i, q in enumerate(qs)]
    rows.append([InlineKeyboardButton("➕ افزودن سؤال", callback_data="admorderadd")])
    rows.append([InlineKeyboardButton("📋 آخرین سفارش‌ها", callback_data="admorderlist")])
    rows.append([InlineKeyboardButton("🔙 بازگشت", callback_data="admhome")])
    text = "📝 فرم سفارش\n\nسؤال‌هایی که مشتری به ترتیب پاسخ می‌دهد:"
    if not qs:
        text += "\n\n⚠️ سؤالی تعریف نشده؛ دکمه «ثبت سفارش» برای مشتری نمایش داده نمی‌شود."
    return text, InlineKeyboardMarkup(rows)


def _order_q_card(i):
    qs = get_order_questions()
    if i < 0 or i >= len(qs):
        return None
    text = f"📝 سؤال {i + 1} از {len(qs)}:\n\n<b>{_esc(qs[i])}</b>"
    rows = [
        [InlineKeyboardButton("✏️ ویرایش", callback_data=f"admorderedit_{i}"),
         InlineKeyboardButton("🗑 حذف", callback_data=f"admorderdel_{i}")],
        [InlineKeyboardButton("⬆️", callback_data=f"admorderup_{i}"),
         InlineKeyboardButton("⬇️", callback_data=f"admorderdn_{i}")],
        [InlineKeyboardButton("🔙 بازگشت", callback_data="admorders")],
    ]
    return text, InlineKeyboardMarkup(rows)


async def order_admin_cb(update, context, query, data):
    if not is_admin(update.effective_user.id):
        await query.answer("⛔ دسترسی ندارید.", show_alert=True)
        return
    try:
        await query.answer()
    except Exception:
        pass
    ud = context.user_data
    ud.pop("adm_order_add", None)
    ud.pop("adm_order_edit", None)

    if data == "admorders":
        text, kb = _order_admin_home()
        await safe_edit(query, text=text, reply_markup=kb)
        return

    if data == "admorderlist":
        rows = db.get_recent_orders(10)
        if not rows:
            text = "📋 هنوز سفارشی ثبت نشده است."
        else:
            parts = []
            for oid, uid, uname, fname, ans, created in rows:
                try:
                    pairs = " | ".join(f"{_esc(q)}: {_esc(a)}" for q, a in _json.loads(ans))
                except Exception:
                    pairs = ""
                parts.append(f"#{oid} - {_esc(fname)} - {str(created)[:16]}\n{pairs}")
            text = "📋 آخرین سفارش‌ها:\n\n" + "\n\n".join(parts)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بازگشت", callback_data="admorders")]])
        await safe_edit(query, text=text[:3900], reply_markup=kb)
        return

    if data == "admorderadd":
        ud["adm_order_add"] = True
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ انصراف", callback_data="admorders")]])
        await safe_edit(query, text="➕ متن سؤال جدید را ارسال کنید (مثلاً: شماره تماس):", reply_markup=kb)
        return

    try:
        i = int(data.split("_", 1)[1])
    except Exception:
        return
    qs = get_order_questions()
    if i < 0 or i >= len(qs):
        text, kb = _order_admin_home()
        await safe_edit(query, text="⚠️ این سؤال دیگر وجود ندارد.\n\n" + text, reply_markup=kb)
        return

    if data.startswith("admorderq_"):
        text, kb = _order_q_card(i)
        await safe_edit(query, text=text, reply_markup=kb)
        return

    if data.startswith("admorderedit_"):
        ud["adm_order_edit"] = i
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ انصراف", callback_data=f"admorderq_{i}")]])
        await safe_edit(query, text=f"✏️ متن جدید برای سؤال «{_esc(qs[i])}» را ارسال کنید:", reply_markup=kb)
        return

    if data.startswith("admorderup_") or data.startswith("admorderdn_"):
        j = i - 1 if data.startswith("admorderup_") else i + 1
        if 0 <= j < len(qs):
            qs[i], qs[j] = qs[j], qs[i]
            save_order_questions(qs)
            i = j
        text, kb = _order_q_card(i)
        await safe_edit(query, text=text, reply_markup=kb)
        return

    if data.startswith("admorderdel_"):
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ بله، حذف کن", callback_data=f"admorderdely_{i}")],
            [InlineKeyboardButton("❌ انصراف", callback_data=f"admorderq_{i}")],
        ])
        await safe_edit(query, text=f"⚠️ سؤال «{_esc(qs[i])}» حذف شود؟", reply_markup=kb)
        return

    if data.startswith("admorderdely_"):
        removed = qs.pop(i)
        save_order_questions(qs)
        text, kb = _order_admin_home()
        await safe_edit(query, text=f"🗑 «{_esc(removed)}» حذف شد.\n\n" + text, reply_markup=kb)
        return


async def order_admin_text(update, context, text):
    q = text.strip()[:100]
    qs = get_order_questions()
    if context.user_data.get("adm_order_add"):
        context.user_data.pop("adm_order_add", None)
        if q:
            qs.append(q)
            save_order_questions(qs)
        note = "✅ سؤال اضافه شد."
    else:
        i = context.user_data.pop("adm_order_edit", None)
        if q and i is not None and 0 <= i < len(qs):
            qs[i] = q
            save_order_questions(qs)
            note = "✅ سؤال ویرایش شد."
        else:
            note = "⚠️ تغییری انجام نشد."
    t, kb = _order_admin_home()
    await reply_text(update, context, note + "\n\n" + t, reply_markup=kb)


import time as _time


async def web_admin_text(update, context, flag):
    kind, target, _ts = flag
    context.user_data.pop("adm_web", None)
    msg = update.message
    if kind == "title":
        val = (msg.text or "").strip()[:60]
        btn = db.get_button(target)
        if not btn:
            await reply_text(update, context, "❌ این گروه دیگر وجود ندارد.")
            return
        db.set_button_title_en(target, "" if val == "-" else val)
        await reply_text(update, context, "✅ عنوان انگلیسی ذخیره شد.\n\n🌳 مدیریت منو:",
                         reply_markup=build_tree_kb(btn["parent_id"]))
        return
    item = db.get_catalog_by_id(target)
    if not item:
        await reply_text(update, context, "❌ این مورد دیگر وجود ندارد.")
        return
    plain = (msg.text or "").strip()
    limit = 4096 if item["file_type"] == "text" else 1024
    if len(plain) > limit:
        context.user_data["adm_web"] = (kind, target, _time.time())
        await reply_text(update, context, f"❌ متن {len(plain)} کاراکتر است؛ حداکثر {limit}. کوتاه‌تر ارسال کنید:")
        return
    db.set_catalog_note_en(target, "" if plain == "-" else (msg.text_html or plain).strip())
    text, kb = _item_card(target, "✅ کپشن انگلیسی ذخیره شد.\n\n")
    await reply_text(update, context, text, reply_markup=kb)


async def web_admin_cb(update, context, query, data):
    if not is_admin(update.effective_user.id):
        await query.answer("⛔ دسترسی ندارید.", show_alert=True)
        return
    try:
        await query.answer()
    except Exception:
        pass
    context.user_data.pop("adm_web", None)
    try:
        target = int(data.split("_", 1)[1])
    except Exception:
        return

    if data.startswith("admwebx_"):
        await safe_edit(query, text="🌳 مدیریت منو:", reply_markup=build_tree_kb(target))
        return

    if data.startswith("admweb_"):
        btn = db.get_button(target)
        if not btn:
            return
        db.toggle_button_web(target)
        await safe_edit(query, text="🌳 مدیریت منو:", reply_markup=build_tree_kb(btn["parent_id"]))
        return

    if data.startswith("admtiten_"):
        btn = db.get_button(target)
        if not btn:
            return
        context.user_data["adm_web"] = ("title", target, _time.time())
        cur = db.get_web_info(target)[1] or "(خالی)"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ انصراف", callback_data=f"admwebx_{btn['parent_id']}")]])
        await safe_edit(query, text=f"🇬🇧 عنوان انگلیسی فعلی: {cur}\n\nعنوان جدید را ارسال کنید (برای حذف: -):", reply_markup=kb, parse_mode=None)
        return

    if data.startswith("admnoteen_"):
        item = db.get_catalog_by_id(target)
        if not item:
            return
        context.user_data["adm_web"] = ("note", target, _time.time())
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ انصراف", callback_data=f"itmo_{target}")]])
        await safe_edit(query, text="🇬🇧 کپشن/متن انگلیسی را ارسال کنید (فرمت‌دهی ذخیره می‌شود، برای حذف: -):", reply_markup=kb)
        return


async def user_cb_dispatch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = update.effective_user.id
    chat_id = query.message.chat_id

    if not data.startswith(("uorder", "ordsend", "ordcancel")):
        context.user_data.pop("order", None)

    if data in ("uorder", "ordsend", "ordcancel"):
        if data == "uorder":
            await glass_auto_clean(query, context)
            try:
                await query.message.delete()
            except Exception:
                pass
            await order_start(context, chat_id)
        elif data == "ordcancel":
            context.user_data.pop("order", None)
            await safe_edit(query, text="❌ ثبت سفارش لغو شد.", reply_markup=None)
            await _order_back_to_menu(context, chat_id, user_id)
        else:
            await order_submit(update, context, query)
        return

    if data != "usearch":
        await glass_auto_clean(query, context)

    if data == "uhome":
        context.user_data["parent_id"] = 0
        context.user_data["menu_page"] = 0
        await render_user_menu(query, context, 0, 0, user_id)
        return

    if data.startswith("uback_"):
        cur_id = int(data.split("_", 1)[1])
        cur = db.get_button(cur_id)
        up = cur["parent_id"] if cur else 0
        context.user_data["parent_id"] = up
        context.user_data["menu_page"] = 0
        await render_user_menu(query, context, up, 0, user_id)
        return

    if data == "ucontact":
        await safe_edit(query, text=get_contact_message(), reply_markup=contact_inline_kb(back=True))
        return

    if data == "usearch":
        context.user_data["awaiting_search"] = True
        await send_text(context, chat_id, "🔍 عبارت مورد نظر برای جستجو را ارسال کنید:")
        return

    if data.startswith("umenu_"):
        _, parent_id, page = data.split("_")
        parent_id = int(parent_id)
        page = int(page)
        context.user_data["parent_id"] = parent_id
        context.user_data["menu_page"] = page
        await render_user_menu(query, context, parent_id, page, user_id)
        return

    if data.startswith("ucat_"):
        button_id = int(data.split("_", 1)[1])
        button = db.get_button(button_id)
        if not button:
            await safe_edit(query, text="❌ این بخش دیگر وجود ندارد.", reply_markup=None)
            return
        await _send_section_items(context, chat_id, button_id)
        context.user_data["parent_id"] = button_id
        context.user_data["menu_page"] = 0
        try:
            has_items = bool(db.get_catalogs(button_id))
        except Exception:
            has_items = True
        if has_items:
            await render_user_menu_bottom(query, context, button_id, 0, user_id, chat_id)
        else:
            await render_user_menu(query, context, button_id, 0, user_id, chat_id=chat_id)
        return


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    db.add_user(user.id, user.username, user.first_name)
    context.user_data["parent_id"] = 0
    context.user_data["menu_page"] = 0

    chat_id = update.effective_chat.id
    await send_text(context, chat_id, get_welcome_text())

    if is_glass_mode():
        await render_user_menu(None, context, 0, 0, user.id, chat_id=chat_id)
    else:
        await show_menu(context, chat_id, 0, user.id, page=0)


# ---------------------------------------------------------------------------
# Admin panel
# ---------------------------------------------------------------------------
async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_admin(user_id):
        await reply_text(update, context, "⛔ شما به این بخش دسترسی ندارید.")
        return
    await reply_text(update, context, admin_home_text(), reply_markup=admin_home_kb())


def admin_home_text() -> str:
    glass = "فعال ✅" if is_glass_mode() else "غیرفعال ❌"
    album = "روشن ✅" if is_album_mode() else "خاموش ❌"
    return f"🔧 پنل مدیریت\n\nحالت شیشه‌ای (دکمه‌های شناور): {glass}\nارسال آلبومی عکس/ویدیو: {album}\nپاکسازی خودکار گفتگو: {'روشن ✅' if is_auto_clean() else 'خاموش ❌'}"


def admin_home_kb() -> InlineKeyboardMarkup:
    glass_label = "🪟 غیرفعال‌سازی حالت شیشه‌ای" if is_glass_mode() else "🪟 فعال‌سازی حالت شیشه‌ای"
    rows = [
        [InlineKeyboardButton("🌳 مدیریت منو", callback_data="admtree_0")],
        [InlineKeyboardButton("📝 فرم سفارش", callback_data="admorders")],
        [InlineKeyboardButton(glass_label, callback_data="admtoggleglass")],
        [InlineKeyboardButton("🖼 آلبوم: روشن ✅ (برای خاموش کردن بزنید)" if is_album_mode() else "🖼 آلبوم: خاموش ❌ (برای روشن کردن بزنید)", callback_data="admtogglealbum")],
        [InlineKeyboardButton("🧹 پاکسازی خودکار: روشن ✅ (برای خاموش کردن بزنید)" if is_auto_clean() else "🧹 پاکسازی خودکار: خاموش ❌ (برای روشن کردن بزنید)", callback_data="admtoggleclean")],
        [InlineKeyboardButton("👋 پیام خوش‌آمدگویی", callback_data="admwelcome")],
        [InlineKeyboardButton("🏠 متن سربرگ منوی اصلی", callback_data="admmenutext")],
        [InlineKeyboardButton("📂 متن سربرگ زیرمنوها", callback_data="admsubmenutext")],
        [InlineKeyboardButton("📞 تنظیم متن تماس", callback_data="admcontact")],
        [InlineKeyboardButton("☎️ شماره تماس مستقیم", callback_data="admphone")],
        [InlineKeyboardButton("📢 پیام همگانی", callback_data="admbroadcast")],
        [InlineKeyboardButton("💾 بکاپ دیتابیس", callback_data="admbackup")],
        [InlineKeyboardButton("♻️ بازیابی بکاپ", callback_data="admrestore")],
        [InlineKeyboardButton("📊 آمار", callback_data="admstats")],
        [InlineKeyboardButton("📜 گزارش فعالیت‌ها", callback_data="admlog")],
        [InlineKeyboardButton("⚠️ ریست منو", callback_data="admresetmenu")],
    ]
    return InlineKeyboardMarkup(rows)


def build_tree_kb(parent_id: int) -> InlineKeyboardMarkup:
    items = db.get_buttons(parent_id)
    rows = []
    for item in items:
        rows.append([InlineKeyboardButton(_tree_row_label(item["title"]), callback_data=f"admtree_{item['id']}")])
        rows.append([
            InlineKeyboardButton("✏️ ویرایش", callback_data=f"admrenamebtn_{item['id']}"),
            InlineKeyboardButton("🎨 رنگ", callback_data=f"admcolor_{item['id']}"),
            InlineKeyboardButton("🗑️ حذف", callback_data=f"admdelbtn_{item['id']}"),
        ])
        rows.append([
            InlineKeyboardButton("⬆️ بالا", callback_data=f"admmoveup_{item['id']}"),
            InlineKeyboardButton("⬇️ پایین", callback_data=f"admmovedown_{item['id']}"),
            InlineKeyboardButton("📄 محتوا", callback_data=f"admfiles_{item['id']}"),
        ])
        rows.append([InlineKeyboardButton(("📝✅ " if db.get_setting(f"group_text_{item['id']}") else "📝 ") + "سربرگ این گروه", callback_data=f"admgtext_{item['id']}")])
        _wi = db.get_web_info(item["id"])
        rows.append([
            InlineKeyboardButton("🌐 وب: روشن ✅" if _wi[0] else "🌐 وب: خاموش ❌", callback_data=f"admweb_{item['id']}"),
            InlineKeyboardButton(("🇬🇧 " + _wi[1]) if _wi[1] else "🇬🇧 عنوان انگلیسی", callback_data=f"admtiten_{item['id']}"),
        ])

    rows.append([InlineKeyboardButton("➕ افزودن دکمه/گروه", callback_data=f"admaddbtn_{parent_id}")])
    rows.append([InlineKeyboardButton("➕ افزودن محتوا (متن/عکس/ویدیو/فایل)", callback_data=f"admaddcontent_{parent_id}")])

    if parent_id != 0:
        parent = db.get_button(parent_id)
        grandparent_id = parent["parent_id"] if parent else 0
        rows.append([InlineKeyboardButton("🔙 بازگشت", callback_data=f"admtree_{grandparent_id}")])
    rows.append([InlineKeyboardButton("🏠 پنل مدیریت", callback_data="admhome")])
    return InlineKeyboardMarkup(rows)


def _item_label(item) -> str:
    if item["file_type"] == "photo":
        return f"🖼 {item['note'] or item['file_name'] or 'عکس'}"
    elif item["file_type"] == "video":
        return f"🎬 {item['note'] or item['file_name'] or 'ویدیو'}"
    elif item["file_type"] == "document":
        return f"📎 {item['note'] or item['file_name'] or 'فایل'}"
    else:
        return f"📝 {(item['note'] or '')[:40]}"


async def _show_file_list(query, button_id):
    items = db.get_catalogs(button_id)
    rows = []
    for item in items:
        rows.append([
            InlineKeyboardButton(_item_label(item), callback_data=f"itmo_{item['id']}"),
            InlineKeyboardButton("🗑️", callback_data=f"admdelfile_{item['id']}"),
        ])
    if items:
        rows.append([InlineKeyboardButton("👁 پیش‌نمایش بخش", callback_data=f"itmpvs_{button_id}")])
    rows.append([InlineKeyboardButton("➕ افزودن محتوا", callback_data=f"admaddcontent_{button_id}")])
    rows.append([InlineKeyboardButton("🔙 بازگشت", callback_data=f"admtree_{button_id}")])
    text = "📄 محتوای این بخش:" if items else "📄 این بخش هنوز محتوایی ندارد."
    await safe_edit(query, text=text, reply_markup=InlineKeyboardMarkup(rows))


async def admin_cb_dispatch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data

    if data.startswith(("admweb", "admtiten_", "admnoteen_")):
        await web_admin_cb(update, context, query, data)
        return

    if data.startswith("admorder"):
        await order_admin_cb(update, context, query, data)
        return

    if data == "noop":
        await query.answer()
        return

    user_id = update.effective_user.id
    if not is_admin(user_id):
        await query.answer("⛔ دسترسی ندارید.", show_alert=True)
        return

    await query.answer()

    if data == "admhome":
        await safe_edit(query, text=admin_home_text(), reply_markup=admin_home_kb())
        return

    if data == "admtoggleglass":
        current = is_glass_mode()
        db.set_setting(GLASS_MODE_KEY, "0" if current else "1")
        log_admin_activity(update, "تغییر حالت شیشه‌ای", "فعال" if not current else "غیرفعال")
        await safe_edit(query, text=admin_home_text(), reply_markup=admin_home_kb())
        return

    if data == "admstats":
        stats = db.get_stats()
        growth = db.get_user_growth_stats()
        text = (
            "📊 <b>آمار ربات</b>\n\n"
            f"👤 کاربران کل: {stats['users']}\n"
            f"🆕 کاربر جدید امروز: {growth['today']}\n"
            f"🆕 کاربر جدید (۷ روز اخیر): {growth['week']}\n"
            f"🆕 کاربر جدید (۳۰ روز اخیر): {growth['month']}\n\n"
            f"🔘 تعداد دکمه‌ها: {stats['buttons']}\n"
            f"📁 تعداد محتوا: {stats['catalogs']}\n"
        )
        rows = [[InlineKeyboardButton("🔙 بازگشت", callback_data="admhome")]]
        await safe_edit(query, text=text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=ParseMode.HTML)
        return

    if data == "admlog":
        entries = db.get_recent_activity(20)
        if not entries:
            text = "📜 فعالیتی ثبت نشده است."
        else:
            lines = ["📜 <b>آخرین فعالیت‌های ادمین</b>\n"]
            for e in entries:
                lines.append(
                    f"🕐 {e['created_at']} | {html.escape(e['admin_name'])}\n"
                    f"➡️ {html.escape(e['action'])}"
                    + (f" — {html.escape(e['details'])}" if e["details"] else "")
                )
            text = "\n\n".join(lines)
        rows = [[InlineKeyboardButton("🔙 بازگشت", callback_data="admhome")]]
        await safe_edit(query, text=text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=ParseMode.HTML)
        return

    if data == "admbackup":
        target_path = os.path.join(os.path.dirname(DB_PATH) or ".", f"backup_{int(datetime.now().timestamp())}.db")
        try:
            db.backup_to_file(target_path)
            with open(target_path, "rb") as f:
                await context.bot.send_document(update.effective_chat.id, f)
            log_admin_activity(update, "بکاپ دیتابیس")
        except Exception as e:
            await context.bot.send_message(update.effective_chat.id, f"❌ خطا در تهیه بکاپ: {e}")
        return

    if data == "admresetmenu":
        rows = [
            [InlineKeyboardButton("✅ بله، ریست کن", callback_data="admresetmenuyes")],
            [InlineKeyboardButton("❌ انصراف", callback_data="admhome")],
        ]
        await safe_edit(query, text="⚠️ آیا مطمئن هستید؟ تمام منو و محتوا حذف و منوی پیش‌فرض بازگردانده می‌شود.", reply_markup=InlineKeyboardMarkup(rows))
        return

    if data == "admresetmenuyes":
        db.reset_menu()
        log_admin_activity(update, "ریست منو")
        await safe_edit(query, text="✅ منو به حالت پیش‌فرض بازگشت.", reply_markup=admin_home_kb())
        return

    if data.startswith("admtree_"):
        parent_id = int(data.split("_", 1)[1])
        await safe_edit(query, text="🌳 مدیریت منو:", reply_markup=build_tree_kb(parent_id))
        return

    if data.startswith("admmoveup_"):
        button_id = int(data.split("_", 1)[1])
        button = db.get_button(button_id)
        db.move_button(button_id, -1)
        await safe_edit(query, text="🌳 مدیریت منو:", reply_markup=build_tree_kb(button["parent_id"]))
        return

    if data.startswith("admmovedown_"):
        button_id = int(data.split("_", 1)[1])
        button = db.get_button(button_id)
        db.move_button(button_id, 1)
        await safe_edit(query, text="🌳 مدیریت منو:", reply_markup=build_tree_kb(button["parent_id"]))
        return

    if data.startswith("admfiles_"):
        button_id = int(data.split("_", 1)[1])
        await _show_file_list(query, button_id)
        return

    if data.startswith("admdelfileyes_"):
        item_id = int(data.split("_", 1)[1])
        item = db.get_catalog_by_id(item_id)
        if item:
            db.delete_catalog(item_id)
            log_admin_activity(update, "حذف محتوا", _item_label(item))
            await _show_file_list(query, item["button_id"])
        return

    if data.startswith("admdelfile_"):
        item_id = int(data.split("_", 1)[1])
        _it = db.get_catalog_by_id(item_id)
        back_cb = f"admfiles_{_it['button_id']}" if _it else "admhome"
        rows = [
            [InlineKeyboardButton("✅ بله، حذف کن", callback_data=f"admdelfileyes_{item_id}")],
            [InlineKeyboardButton("❌ انصراف", callback_data=back_cb)],
        ]
        await safe_edit(query, text="⚠️ این مورد حذف شود؟", reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith("admdelbtnyes_"):
        button_id = int(data.split("_", 1)[1])
        button = db.get_button(button_id)
        if button:
            db.delete_button(button_id)
            log_admin_activity(update, "حذف دکمه", button["title"])
            await safe_edit(query, text="🌳 مدیریت منو:", reply_markup=build_tree_kb(button["parent_id"]))
        return

    if data.startswith("admdelbtn_"):
        button_id = int(data.split("_", 1)[1])
        _bt = db.get_button(button_id)
        back_cb = f"admtree_{_bt['parent_id']}" if _bt else "admhome"
        rows = [
            [InlineKeyboardButton("✅ بله، حذف کن", callback_data=f"admdelbtnyes_{button_id}")],
            [InlineKeyboardButton("❌ انصراف", callback_data=back_cb)],
        ]
        await safe_edit(query, text="⚠️ این دکمه و تمام زیرمجموعه‌های آن حذف شود؟", reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith("admcolorset_"):
        _, button_id, color_name = data.split("_", 2)
        button_id = int(button_id)
        button = db.get_button(button_id)
        base_title = strip_color(button["title"])
        new_title = base_title if color_name == "none" else f"{COLOR_EMOJIS[color_name]} {base_title}"
        db.rename_button(button_id, new_title)
        log_admin_activity(update, "تغییر رنگ دکمه", new_title)
        await safe_edit(query, text="🌳 مدیریت منو:", reply_markup=build_tree_kb(button["parent_id"]))
        return

    if data.startswith("admcolor_"):
        button_id = int(data.split("_", 1)[1])
        _cb = db.get_button(button_id)
        color_back = f"admtree_{_cb['parent_id']}" if _cb else "admhome"
        await safe_edit(
            query,
            text="🎨 رنگ مورد نظر را انتخاب کنید:",
            reply_markup=color_picker_kb(f"admcolorset_{button_id}", color_back),
        )
        return


# ---------------------------------------------------------------------------
# Conversation flows
# ---------------------------------------------------------------------------
def _clear_conv_keys(context: ContextTypes.DEFAULT_TYPE):
    for key in ("target_parent_id", "rename_button_id", "pending_title",
                "content_button_id", "content_added_count", "content_status_msg_id"):
        context.user_data.pop(key, None)


async def prompt_add_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    parent_id = int(query.data.split("_", 1)[1])
    context.user_data["target_parent_id"] = parent_id
    await safe_edit(query, text="✏️ عنوان دکمه/گروه جدید را ارسال کنید:", reply_markup=None)
    return ADD_BTN


async def save_new_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    title = update.message.text.strip()
    if not title:
        await reply_text(update, context, "❌ عنوان نمی‌تواند خالی باشد. دوباره ارسال کنید:")
        return ADD_BTN
    context.user_data["pending_title"] = title
    await reply_text(update, context, "🎨 رنگی برای این دکمه انتخاب کنید:",
                      reply_markup=color_picker_kb("admnewcolor", "admnewcolorcancel"))
    return ADD_BTN_COLOR


async def save_new_btn_color(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    parent_id = context.user_data.get("target_parent_id", 0)
    title = context.user_data.get("pending_title", "")

    if data == "admnewcolorcancel":
        _clear_conv_keys(context)
        await safe_edit(query, text="❌ لغو شد.")
        return ConversationHandler.END

    color_name = data.split("_", 1)[1]
    final_title = title if color_name == "none" else f"{COLOR_EMOJIS[color_name]} {title}"

    db.add_button(parent_id, final_title)
    log_admin_activity(update, "افزودن دکمه", final_title)
    _clear_conv_keys(context)

    await safe_edit(query, text=f"✅ دکمه «{final_title}» اضافه شد.\n\n🌳 مدیریت منو:", reply_markup=build_tree_kb(parent_id))
    return ConversationHandler.END


async def prompt_rename_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    button_id = int(query.data.split("_", 1)[1])
    context.user_data["rename_button_id"] = button_id
    button = db.get_button(button_id)
    await safe_edit(query, text=f"✏️ عنوان جدید برای «{strip_color(button['title'])}» را ارسال کنید:", reply_markup=None)
    return RENAME_BTN


async def save_rename_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    title = update.message.text.strip()
    if not title:
        await reply_text(update, context, "❌ عنوان نمی‌تواند خالی باشد. دوباره ارسال کنید:")
        return RENAME_BTN
    context.user_data["pending_title"] = title
    await reply_text(update, context, "🎨 رنگی برای این دکمه انتخاب کنید:",
                      reply_markup=color_picker_kb("admrencolor", "admrencolorcancel"))
    return RENAME_BTN_COLOR


async def save_rename_btn_color(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    button_id = context.user_data.get("rename_button_id")
    title = context.user_data.get("pending_title", "")
    button = db.get_button(button_id)

    if data == "admrencolorcancel":
        _clear_conv_keys(context)
        await safe_edit(query, text="❌ لغو شد.")
        return ConversationHandler.END

    color_name = data.split("_", 1)[1]
    final_title = title if color_name == "none" else f"{COLOR_EMOJIS[color_name]} {title}"

    db.rename_button(button_id, final_title)
    log_admin_activity(update, "ویرایش دکمه", final_title)
    parent_id = button["parent_id"] if button else 0
    _clear_conv_keys(context)

    await safe_edit(query, text=f"✅ دکمه به «{final_title}» تغییر یافت.\n\n🌳 مدیریت منو:", reply_markup=build_tree_kb(parent_id))
    return ConversationHandler.END


async def prompt_add_content(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    button_id = int(query.data.split("_", 1)[1])
    context.user_data["content_button_id"] = button_id
    context.user_data["content_added_count"] = 0
    context.user_data["content_status_msg_id"] = None

    rows = [[InlineKeyboardButton("✅ پایان افزودن", callback_data="admfinishcontent")]]
    await safe_edit(
        query,
        text=(
            "📤 حالا می‌توانید عکس، ویدیو، فایل یا متن ارسال کنید.\n"
            "می‌توانید چند مورد پشت سر هم بفرستید (حتی چند عکس با هم).\n"
            "وقتی تمام شد، روی «پایان افزودن» بزنید."
        ),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return ADD_CONTENT


async def _update_content_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    count = context.user_data.get("content_added_count", 0)
    chat_id = update.effective_chat.id
    status_msg_id = context.user_data.get("content_status_msg_id")
    text = f"✅ تا کنون {count} مورد اضافه شد.\nبرای پایان، «پایان افزودن» را بزنید یا مورد بعدی را ارسال کنید."
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ پایان افزودن", callback_data="admfinishcontent")]])

    if status_msg_id:
        try:
            await context.bot.edit_message_text(text, chat_id=chat_id, message_id=status_msg_id, reply_markup=kb)
            return
        except Exception:
            pass

    msg = await context.bot.send_message(chat_id, text, reply_markup=kb)
    track_message(context, msg.message_id)
    context.user_data["content_status_msg_id"] = msg.message_id


async def add_content_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    button_id = context.user_data.get("content_button_id")
    if button_id is None:
        await reply_text(update, context, "❌ خطا، دوباره تلاش کنید.")
        return ConversationHandler.END

    message = update.message

    if message.photo:
        file_id = message.photo[-1].file_id
        note = message.caption_html or ""
        db.add_catalog_file(button_id, file_id, None, note, "photo", media_group_id=message.media_group_id)
    elif message.video:
        file_id = message.video.file_id
        note = message.caption_html or ""
        db.add_catalog_file(button_id, file_id, getattr(message.video, "file_name", None), note, "video", media_group_id=message.media_group_id)
    elif message.document:
        file_id = message.document.file_id
        file_name = message.document.file_name
        note = message.caption_html or ""
        db.add_catalog_file(button_id, file_id, file_name, note, "document")
    elif message.text:
        db.add_catalog_file(button_id, None, None, message.text_html.strip(), "text")
    else:
        await reply_text(update, context, "❌ نوع پیام پشتیبانی نمی‌شود. عکس، ویدیو، فایل یا متن ارسال کنید.")
        return ADD_CONTENT

    context.user_data["content_added_count"] = context.user_data.get("content_added_count", 0) + 1
    await _update_content_status(update, context)
    return ADD_CONTENT


async def finish_add_content(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    button_id = context.user_data.get("content_button_id") or 0
    count = context.user_data.get("content_added_count", 0)

    log_admin_activity(update, "افزودن محتوا", f"{count} مورد")
    _clear_conv_keys(context)

    await safe_edit(query, text=f"✅ {count} مورد اضافه شد.\n\n🌳 مدیریت منو:", reply_markup=build_tree_kb(button_id))
    return ConversationHandler.END


async def prompt_contact(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await safe_edit(query, text=f"📞 متن فعلی:\n\n{get_contact_text()}\n\nمتن جدید را ارسال کنید:", reply_markup=None)
    return SET_CONTACT


async def set_contact_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text_html.strip()
    db.set_setting(CONTACT_TEXT_KEY, text)
    log_admin_activity(update, "ویرایش متن تماس")
    await reply_text(update, context, "✅ متن تماس به‌روزرسانی شد.", reply_markup=admin_home_kb())
    return ConversationHandler.END


async def prompt_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await safe_edit(
        query,
        text=f"☎️ شماره فعلی: {get_contact_phone()}\n\nشماره جدید را فقط با رقم (و در صورت نیاز + ابتدایی) ارسال کنید:",
        reply_markup=None,
    )
    return SET_PHONE


async def set_phone_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    phone = sanitize_phone(update.message.text)
    if not phone:
        await reply_text(update, context, "❌ شماره نامعتبر است. فقط رقم (و + اختیاری در ابتدا) ارسال کنید:")
        return SET_PHONE
    db.set_setting(CONTACT_PHONE_KEY, phone)
    log_admin_activity(update, "ویرایش شماره تماس مستقیم", phone)
    await reply_text(update, context, f"✅ شماره تماس مستقیم به {phone} تغییر یافت.", reply_markup=admin_home_kb())
    return ConversationHandler.END


async def prompt_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await safe_edit(query, text=f"👋 پیام فعلی:\n\n{get_welcome_text()}\n\nپیام جدید را ارسال کنید:", reply_markup=None)
    return SET_WELCOME


async def set_welcome_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text_html.strip()
    db.set_setting(WELCOME_TEXT_KEY, text)
    log_admin_activity(update, "ویرایش پیام خوش‌آمدگویی")
    await reply_text(update, context, f"✅ پیام خوش‌آمدگویی به‌روزرسانی شد.\n\nپیش‌نمایش:\n\n{text}", reply_markup=admin_home_kb())
    return ConversationHandler.END


async def prompt_menu_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await safe_edit(query, text=f"🏠 متن فعلی:\n\n{get_main_menu_text()}\n\nمتن جدید را ارسال کنید:", reply_markup=None)
    return SET_MENU_TEXT


async def set_menu_text_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text_html.strip()
    db.set_setting(MAIN_MENU_TEXT_KEY, text)
    log_admin_activity(update, "ویرایش متن سربرگ منوی اصلی")
    await reply_text(update, context, "✅ متن سربرگ منوی اصلی به‌روزرسانی شد.", reply_markup=admin_home_kb())
    return ConversationHandler.END


async def prompt_submenu_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    current = db.get_setting(SUBMENU_TEXT_KEY) or "(نامرئی - فقط دکمه)"
    await safe_edit(
        query,
        text=f"📂 متن فعلی:\n\n{current}\n\nمتن جدید را ارسال کنید، یا برای حذف (بازگشت به حالت نامرئی) «-» ارسال کنید:",
        reply_markup=None,
    )
    return SET_SUBMENU_TEXT


async def set_submenu_text_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    if text == CLEAR_SENTINEL:
        db.set_setting(SUBMENU_TEXT_KEY, "")
        log_admin_activity(update, "ویرایش متن سربرگ زیرمنوها", "(حذف شد)")
        await reply_text(update, context, "✅ متن سربرگ زیرمنوها حذف شد (حالت نامرئی).", reply_markup=admin_home_kb())
    else:
        db.set_setting(SUBMENU_TEXT_KEY, (update.message.text_html or text).strip())
        log_admin_activity(update, "ویرایش متن سربرگ زیرمنوها")
        await reply_text(update, context, "✅ متن سربرگ زیرمنوها به‌روزرسانی شد.", reply_markup=admin_home_kb())
    return ConversationHandler.END


async def prompt_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await safe_edit(query, text="📢 پیام همگانی را ارسال کنید (برای همه کاربران فوروارد می‌شود):", reply_markup=None)
    return BROADCAST


async def broadcast_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    users = db.get_all_users()
    sent = 0
    failed = 0
    for u in users:
        try:
            await context.bot.copy_message(
                chat_id=u["user_id"],
                from_chat_id=update.effective_chat.id,
                message_id=update.message.message_id,
            )
            sent += 1
        except RetryAfter as e:
            # Respect Telegram's flood limit, then retry this user once.
            await asyncio.sleep(e.retry_after)
            try:
                await context.bot.copy_message(
                    chat_id=u["user_id"],
                    from_chat_id=update.effective_chat.id,
                    message_id=update.message.message_id,
                )
                sent += 1
            except Exception:
                failed += 1
        except Exception:
            failed += 1
        # Stay well under Telegram's ~30 msg/sec broadcast limit.
        await asyncio.sleep(0.05)

    log_admin_activity(update, "پیام همگانی", f"ارسال موفق: {sent} | ناموفق: {failed}")
    await reply_text(update, context, f"✅ پیام همگانی ارسال شد.\nموفق: {sent}\nناموفق: {failed}", reply_markup=admin_home_kb())
    return ConversationHandler.END


async def prompt_restore(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await safe_edit(query, text="♻️ فایل بکاپ (.db) را ارسال کنید:", reply_markup=None)
    return RESTORE_DB


async def restore_db_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    document = update.message.document
    if not document:
        await reply_text(update, context, "❌ لطفاً یک فایل ارسال کنید.")
        return RESTORE_DB

    file = await document.get_file()
    tmp_path = os.path.join(os.path.dirname(DB_PATH) or ".", "restore_tmp.db")
    await file.download_to_drive(tmp_path)

    size = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else -1
    try:
        with open(tmp_path, "rb") as f:
            header = f.read(16)
    except Exception:
        header = b""

    logger.info(
        "RESTORE DEBUG: size=%s header=%r file_id=%s file_name=%s file_size=%s",
        size, header, document.file_id, document.file_name, document.file_size,
    )

    try:
        db.restore_from_file(tmp_path)
        log_admin_activity(update, "بازیابی دیتابیس")
        await reply_text(update, context, "✅ دیتابیس با موفقیت بازیابی شد.", reply_markup=admin_home_kb())
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    except Exception as e:
        await reply_text(
            update, context,
            f"❌ خطا در بازیابی: {e}\n(debug: size={size}, header={header!r}, tg_file_size={document.file_size})",
        )
        # NOTE: tmp_path is intentionally kept on disk for manual inspection when restore fails.
        # Inspect it at: {tmp_path}
        # Remember to delete it manually once done debugging.

    return ConversationHandler.END


# ---------------------------------------------------------------------------
# Generic handlers
# ---------------------------------------------------------------------------
async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _clear_conv_keys(context)
    await reply_text(update, context, "❌ عملیات لغو شد.")
    return ConversationHandler.END


async def conv_fallback_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _clear_conv_keys(context)
    await safe_edit(query, text=admin_home_text(), reply_markup=admin_home_kb())
    return ConversationHandler.END


async def conv_fallback_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _clear_conv_keys(context)
    await reply_text(update, context, "❌ عملیات لغو شد.")
    return ConversationHandler.END


# ---------------------------------------------------------------------------
# Content item manager: card, edit, reorder, move/copy, preview
# ---------------------------------------------------------------------------
EDIT_ITEM = 1001

_ITEM_TYPE_LABELS = {"photo": "🖼 عکس", "video": "🎬 ویدیو", "document": "📎 فایل", "text": "📝 متن"}


def _section_path(button_id) -> str:
    if not button_id:
        return "🏠 منوی اصلی"
    names = []
    cur = button_id
    for _ in range(12):
        btn = db.get_button(cur)
        if not btn:
            break
        names.append(strip_color(btn["title"]))
        cur = btn["parent_id"]
        if not cur:
            break
    return " / ".join(reversed(names)) or "🏠 منوی اصلی"


def _item_card(item_id, prefix=""):
    item = db.get_catalog_by_id(item_id)
    if not item:
        return None, None
    bid = item["button_id"]
    siblings = db.get_catalogs(bid)
    pos = 0
    for i, s in enumerate(siblings, 1):
        if s["id"] == item_id:
            pos = i
            break
    note = item["note"] or ""
    lines = [
        f"{prefix}📄 مورد {pos} از {len(siblings)}",
        "نوع: " + _ITEM_TYPE_LABELS.get(item["file_type"], str(item["file_type"])),
    ]
    if item["file_name"]:
        lines.append("نام فایل: " + str(item["file_name"]))
    lines.append("بخش: " + _section_path(bid))
    lines.append("")
    if note:
        lines.append(note[:600] + ("…" if len(note) > 600 else ""))
    else:
        lines.append("— بدون متن —")
    rows = [
        [InlineKeyboardButton("✏️ ویرایش متن/کپشن", callback_data=f"itmed_{item_id}"),
         InlineKeyboardButton("👁 پیش‌نمایش", callback_data=f"itmpv_{item_id}")],
        [InlineKeyboardButton("⬆️ بالا", callback_data=f"itmup_{item_id}"),
         InlineKeyboardButton("⬇️ پایین", callback_data=f"itmdn_{item_id}")],
        [InlineKeyboardButton("📂 انتقال", callback_data=f"itmpick_m_{item_id}_0"),
         InlineKeyboardButton("📋 کپی", callback_data=f"itmpick_c_{item_id}_0")],
        [InlineKeyboardButton("🗑️ حذف", callback_data=f"admdelfile_{item_id}")],
        [InlineKeyboardButton(("🇬🇧✅ " if db.get_catalog_note_en(item_id) else "🇬🇧 ") + "کپشن انگلیسی", callback_data=f"admnoteen_{item_id}")],
        [InlineKeyboardButton("🔙 فهرست محتوا", callback_data=f"admfiles_{bid}")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _item_missing_kb():
    return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 پنل مدیریت", callback_data="admhome")]])


async def _show_item_card(query, item_id, prefix=""):
    text, kb = _item_card(item_id, prefix)
    if text is None:
        await safe_edit(query, text="❌ این مورد دیگر وجود ندارد.", reply_markup=_item_missing_kb())
    else:
        await safe_edit(query, text=text, reply_markup=kb)


async def _send_one_item(context, chat_id, item):
    ftype = item["file_type"]
    note = item["note"] or ""
    if ftype == "photo":
        await send_photo(context, chat_id, item["file_id"], caption=note or None)
    elif ftype == "video":
        await send_video(context, chat_id, item["file_id"], caption=note or None)
    elif ftype == "document":
        await send_document(context, chat_id, item["file_id"], caption=note or None)
    else:
        await send_text(context, chat_id, note or item["file_name"] or "-")


def _dest_picker(mode, item_id, parent_id):
    verb = "انتقال" if mode == "m" else "کپی"
    rows = []
    for btn in db.get_buttons(parent_id):
        rows.append([InlineKeyboardButton("📁 " + strip_color(btn["title"]),
                                          callback_data=f"itmpick_{mode}_{item_id}_{btn['id']}")])
    rows.append([InlineKeyboardButton(f"✅ {verb} به همین بخش", callback_data=f"itmdo_{mode}_{item_id}_{parent_id}")])
    if parent_id != 0:
        pb = db.get_button(parent_id)
        up = pb["parent_id"] if pb else 0
        rows.append([InlineKeyboardButton("⬆️ سطح بالاتر", callback_data=f"itmpick_{mode}_{item_id}_{up}")])
    rows.append([InlineKeyboardButton("🔙 انصراف", callback_data=f"itmo_{item_id}")])
    text = (
        f"📂 انتخاب بخش مقصد برای {verb}\n\n"
        f"مسیر فعلی: {_section_path(parent_id)}\n\n"
        f"وارد پوشه‌ها شوید و در بخش دلخواه «{verb} به همین بخش» را بزنید."
    )
    return text, InlineKeyboardMarkup(rows)


async def item_cb_dispatch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        await query.answer("⛔ دسترسی ندارید.", show_alert=True)
        return
    await query.answer()
    chat_id = update.effective_chat.id
    parts = query.data.split("_")
    cmd = parts[0]
    try:
        if cmd in ("itmo", "itmcancel"):
            await _show_item_card(query, int(parts[1]))
        elif cmd in ("itmup", "itmdn"):
            item_id = int(parts[1])
            new_id = db.swap_catalog_with_neighbor(item_id, -1 if cmd == "itmup" else 1)
            await _show_item_card(query, new_id or item_id)
        elif cmd == "itmpv":
            item = db.get_catalog_by_id(int(parts[1]))
            if item:
                await _send_one_item(context, chat_id, item)
        elif cmd == "itmpvs":
            await _send_section_items(context, chat_id, int(parts[1]))
        elif cmd == "itmpick":
            mode, item_id, parent_id = parts[1], int(parts[2]), int(parts[3])
            if mode not in ("m", "c") or not db.get_catalog_by_id(item_id):
                await safe_edit(query, text="❌ این مورد دیگر وجود ندارد.", reply_markup=_item_missing_kb())
                return
            text, kb = _dest_picker(mode, item_id, parent_id)
            await safe_edit(query, text=text, reply_markup=kb)
        elif cmd == "itmdo":
            mode, item_id, dest = parts[1], int(parts[2]), int(parts[3])
            item = db.get_catalog_by_id(item_id)
            if mode not in ("m", "c") or not item:
                await safe_edit(query, text="❌ این مورد دیگر وجود ندارد.", reply_markup=_item_missing_kb())
                return
            if dest != 0 and not db.get_button(dest):
                await safe_edit(query, text="❌ بخش مقصد پیدا نشد.", reply_markup=_item_missing_kb())
                return
            if mode == "m":
                if dest == item["button_id"]:
                    await _show_item_card(query, item_id, "ℹ️ این مورد از قبل در همین بخش است.\n\n")
                    return
                new_id = db.move_catalog(item_id, dest)
                log_admin_activity(update, "انتقال محتوا", f"#{item_id} -> {_section_path(dest)}")
                await _show_item_card(query, new_id, "✅ منتقل شد.\n\n")
            else:
                new_id = db.copy_catalog(item_id, dest)
                log_admin_activity(update, "کپی محتوا", f"#{item_id} -> {_section_path(dest)}")
                await _show_item_card(query, new_id, "✅ کپی شد (این نسخهٔ جدید در بخش مقصد است).\n\n")
    except Exception as e:
        logger.exception("item_cb_dispatch failed")
        try:
            await context.bot.send_message(chat_id, f"❌ خطا: {e}")
        except Exception:
            pass


async def prompt_edit_item(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        await query.answer("⛔ دسترسی ندارید.", show_alert=True)
        return ConversationHandler.END
    await query.answer()
    item_id = int(query.data.split("_", 1)[1])
    item = db.get_catalog_by_id(item_id)
    if not item:
        await safe_edit(query, text="❌ این مورد دیگر وجود ندارد.", reply_markup=_item_missing_kb())
        return ConversationHandler.END
    context.user_data["edit_item_id"] = item_id
    current = (item["note"] or "")[:1500] or "— خالی —"
    if item["file_type"] == "text":
        hint = "متن جدید را ارسال کنید:"
    else:
        hint = "کپشن جدید را ارسال کنید (حداکثر ۱۰۲۴ کاراکتر).\nبرای حذف کپشن فقط - ارسال کنید:"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 انصراف", callback_data=f"itmcancel_{item_id}")]])
    await safe_edit(query, text=f"✏️ ویرایش\n\nمتن فعلی:\n{current}\n\n{hint}", reply_markup=kb)
    return EDIT_ITEM


async def cancel_edit_item(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    item_id = int(query.data.split("_", 1)[1])
    context.user_data.pop("edit_item_id", None)
    await _show_item_card(query, item_id)
    return ConversationHandler.END


async def save_edit_item(update: Update, context: ContextTypes.DEFAULT_TYPE):
    item_id = context.user_data.get("edit_item_id")
    item = db.get_catalog_by_id(item_id) if item_id else None
    if not item:
        context.user_data.pop("edit_item_id", None)
        await reply_text(update, context, "❌ این مورد دیگر وجود ندارد.")
        return ConversationHandler.END
    is_text = item["file_type"] == "text"
    new_note = (update.message.text_html or "").strip()
    plain_len = len((update.message.text or "").strip())
    if new_note == "-" and not is_text:
        new_note = ""
    if is_text and not new_note:
        await reply_text(update, context, "❌ متن نمی‌تواند خالی باشد. دوباره ارسال کنید:")
        return EDIT_ITEM
    limit = 4096 if is_text else 1024
    if plain_len > limit:
        await reply_text(update, context, f"❌ متن {plain_len} کاراکتر است؛ حداکثر {limit} مجاز است. کوتاه‌تر ارسال کنید:")
        return EDIT_ITEM
    db.update_catalog_note(item_id, new_note)
    context.user_data.pop("edit_item_id", None)
    log_admin_activity(update, "ویرایش محتوا", f"#{item_id}")
    text, kb = _item_card(item_id, "✅ ذخیره شد.\n\n")
    await reply_text(update, context, text, reply_markup=kb)
    return ConversationHandler.END


async def album_toggle_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        await query.answer("⛔ دسترسی ندارید.", show_alert=True)
        return
    new_val = "0" if is_album_mode() else "1"
    db.set_setting(ALBUM_MODE_KEY, new_val)
    await query.answer("آلبوم روشن شد" if new_val == "1" else "آلبوم خاموش شد")
    log_admin_activity(update, "تغییر حالت آلبوم", "روشن" if new_val == "1" else "خاموش")
    await safe_edit(query, text=admin_home_text(), reply_markup=admin_home_kb())


AUTO_CLEAN_KEY = "auto_clean"


def is_auto_clean() -> bool:
    return db.get_setting(AUTO_CLEAN_KEY) == "1"


async def _delete_ids(context, chat_id, ids):
    ids = list(dict.fromkeys(ids))
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        try:
            await context.bot.delete_messages(chat_id, chunk)
        except Exception:
            for mid in chunk:
                try:
                    await context.bot.delete_message(chat_id, mid)
                except Exception:
                    pass


async def auto_clean(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Deletes all tracked messages except the one being handled right now.
    if not is_auto_clean():
        return
    msg = update.effective_message
    if not msg:
        return
    chat_id = update.effective_chat.id
    keep = msg.message_id
    old = [m for m in context.chat_data.get("msg_ids", []) if m != keep]
    context.chat_data["msg_ids"] = [keep]
    if old:
        try:
            await _delete_ids(context, chat_id, old)
        except Exception:
            logger.exception("auto_clean failed")


async def autoclean_toggle_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        await query.answer("⛔ دسترسی ندارید.", show_alert=True)
        return
    new_val = "0" if is_auto_clean() else "1"
    db.set_setting(AUTO_CLEAN_KEY, new_val)
    await query.answer("پاکسازی خودکار روشن شد" if new_val == "1" else "پاکسازی خودکار خاموش شد")
    log_admin_activity(update, "تغییر پاکسازی خودکار", "روشن" if new_val == "1" else "خاموش")
    await safe_edit(query, text=admin_home_text(), reply_markup=admin_home_kb())


GROUP_TEXT = 1002


def get_group_header(button_id) -> str:
    custom = db.get_setting(f"group_text_{button_id}")
    if custom:
        return custom
    global_text = db.get_setting(SUBMENU_TEXT_KEY)
    if global_text:
        return global_text
    btn = db.get_button(button_id)
    return strip_color(btn["title"]) if btn else get_submenu_text()


async def prompt_group_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        await query.answer("⛔ دسترسی ندارید.", show_alert=True)
        return ConversationHandler.END
    await query.answer()
    bid = int(query.data.split("_", 1)[1])
    btn = db.get_button(bid)
    if not btn:
        await safe_edit(query, text="❌ این گروه دیگر وجود ندارد.", reply_markup=_item_missing_kb())
        return ConversationHandler.END
    context.user_data["gtext_button_id"] = bid
    custom = db.get_setting(f"group_text_{bid}")
    current = custom or f"(پیش‌فرض) {get_submenu_text()}"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 انصراف", callback_data=f"admgcancel_{bid}")]])
    await safe_edit(
        query,
        text=(f"📝 سربرگ گروه «{strip_color(btn['title'])}»\n\n"
              f"متن فعلی:\n{current[:1500]}\n\n"
              "متن جدید را ارسال کنید.\n"
              "برای بازگشت به سربرگ پیش‌فرض زیرمنوها فقط - ارسال کنید:"),
        reply_markup=kb,
    )
    return GROUP_TEXT


async def cancel_group_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    bid = int(query.data.split("_", 1)[1])
    context.user_data.pop("gtext_button_id", None)
    btn = db.get_button(bid)
    await safe_edit(query, text="🌳 مدیریت منو:", reply_markup=build_tree_kb(btn["parent_id"] if btn else 0))
    return ConversationHandler.END


async def save_group_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bid = context.user_data.get("gtext_button_id")
    btn = db.get_button(bid) if bid else None
    if not btn:
        context.user_data.pop("gtext_button_id", None)
        await reply_text(update, context, "❌ این گروه دیگر وجود ندارد.")
        return ConversationHandler.END
    txt = (update.message.text_html or "").strip()
    plain_len = len((update.message.text or "").strip())
    if plain_len > 4000:
        await reply_text(update, context, f"❌ متن {plain_len} کاراکتر است؛ حداکثر 4000 مجاز است. کوتاه‌تر ارسال کنید:")
        return GROUP_TEXT
    if not txt:
        await reply_text(update, context, "❌ متن خالی است. دوباره ارسال کنید:")
        return GROUP_TEXT
    reset = txt == "-"
    db.set_setting(f"group_text_{bid}", "" if reset else txt)
    context.user_data.pop("gtext_button_id", None)
    log_admin_activity(update, "سربرگ گروه", f"#{bid} " + ("پیش‌فرض" if reset else "تنظیم شد"))
    msg = "✅ سربرگ پیش‌فرض بازگردانده شد." if reset else "✅ سربرگ ذخیره شد."
    await reply_text(update, context, f"{msg}\n\n🌳 مدیریت منو:", reply_markup=build_tree_kb(btn["parent_id"]))
    return ConversationHandler.END


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Exception while handling an update:", exc_info=context.error)


# ---------------------------------------------------------------------------
# Startup: command list + menu button
# ---------------------------------------------------------------------------
async def post_init(application: Application):
    commands = [
        BotCommand("start", "🏁 شروع / بازگشت به اول"),
        BotCommand("menu", "🏠 رفتن به منوی اصلی"),
        BotCommand("search", "🔍 جستجو در منو"),
        BotCommand("contact", "📞 اطلاعات تماس"),
        BotCommand("clear", "🧹 پاک کردن پیام‌های این چت"),
        BotCommand("cancel", "❌ لغو عملیات جاری"),
    ]
    await application.bot.set_my_commands(commands)
    await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def create_bot_app() -> Application:
    """Build and configure the Application (handlers, persistence, post_init)."""
    persistence_path = os.path.join(os.path.dirname(DB_PATH) or ".", "bot_persistence.pickle")
    persistence = PicklePersistence(filepath=persistence_path)

    app = (
        Application.builder()
        .token(TOKEN)
        .persistence(persistence)
        .post_init(post_init)
        .build()
    )

    conv_handler = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(prompt_add_btn, pattern=r"^admaddbtn_"),
            CallbackQueryHandler(prompt_rename_btn, pattern=r"^admrenamebtn_"),
            CallbackQueryHandler(prompt_add_content, pattern=r"^admaddcontent_"),
            CallbackQueryHandler(prompt_contact, pattern=r"^admcontact$"),
            CallbackQueryHandler(prompt_phone, pattern=r"^admphone$"),
            CallbackQueryHandler(prompt_welcome, pattern=r"^admwelcome$"),
            CallbackQueryHandler(prompt_menu_text, pattern=r"^admmenutext$"),
            CallbackQueryHandler(prompt_submenu_text, pattern=r"^admsubmenutext$"),
            CallbackQueryHandler(prompt_broadcast, pattern=r"^admbroadcast$"),
            CallbackQueryHandler(prompt_restore, pattern=r"^admrestore$"),
            CallbackQueryHandler(prompt_group_text, pattern=r"^admgtext_"),
            CallbackQueryHandler(prompt_edit_item, pattern=r"^itmed_"),
        ],
        states={
            ADD_BTN: [MessageHandler(filters.TEXT & ~filters.COMMAND, save_new_btn)],
            ADD_BTN_COLOR: [CallbackQueryHandler(save_new_btn_color, pattern=r"^admnewcolor")],
            RENAME_BTN: [MessageHandler(filters.TEXT & ~filters.COMMAND, save_rename_btn)],
            RENAME_BTN_COLOR: [CallbackQueryHandler(save_rename_btn_color, pattern=r"^admrencolor")],
            ADD_CONTENT: [
                CallbackQueryHandler(finish_add_content, pattern=r"^admfinishcontent$"),
                MessageHandler((filters.TEXT | filters.PHOTO | filters.VIDEO | filters.Document.ALL) & ~filters.COMMAND, add_content_receive),
            ],
            SET_CONTACT: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_contact_receive)],
            SET_PHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_phone_receive)],
            SET_WELCOME: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_welcome_receive)],
            SET_MENU_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_menu_text_receive)],
            SET_SUBMENU_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_submenu_text_receive)],
            BROADCAST: [MessageHandler(~filters.COMMAND, broadcast_receive)],
            RESTORE_DB: [MessageHandler(filters.Document.ALL & ~filters.COMMAND, restore_db_receive)],
            GROUP_TEXT: [
                CallbackQueryHandler(cancel_group_text, pattern=r"^admgcancel_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, save_group_text),
            ],
            EDIT_ITEM: [
                CallbackQueryHandler(cancel_edit_item, pattern=r"^itmcancel_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, save_edit_item),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            CommandHandler("start", start),
            CommandHandler("admin", admin_cmd),
            CallbackQueryHandler(conv_fallback_callback),
            MessageHandler(filters.ALL, conv_fallback_text),
        ],
        allow_reentry=True,
        name="admin_conv",
        persistent=True,
    )

    app.add_handler(MessageHandler(filters.ALL, track_incoming), group=-1)
    app.add_handler(conv_handler)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("contact", contact_cmd))
    app.add_handler(CommandHandler("clear", clear_chat))
    app.add_handler(CommandHandler("search", search_cmd))
    app.add_handler(CallbackQueryHandler(album_toggle_cb, pattern=r"^admtogglealbum$"))
    app.add_handler(CallbackQueryHandler(autoclean_toggle_cb, pattern=r"^admtoggleclean$"))
    app.add_handler(CallbackQueryHandler(
        admin_cb_dispatch,
        pattern=r"^(admhome|admtoggleglass|admstats|admlog|admbackup|admresetmenu|admresetmenuyes|admtree_|admmoveup_|admmovedown_|admfiles_|admdelfile_|admdelfileyes_|admdelbtn_|admdelbtnyes_|admcolor_|admcolorset_|admorder|admweb|admtiten_|admnoteen_|noop)"
    ))
    app.add_handler(CallbackQueryHandler(
        item_cb_dispatch,
        pattern=r"^itm(o|up|dn|pv|pvs|pick|do|cancel)_"
    ))
    app.add_handler(CallbackQueryHandler(
        user_cb_dispatch,
        pattern=r"^(ucat_\d+|uback_\d+|uhome|ucontact|usearch|uorder|ordsend|ordcancel|umenu_\d+_\d+)$"
    ))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_error_handler(error_handler)
    return app


def main():
    create_bot_app().run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
