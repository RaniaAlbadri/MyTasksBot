"""MyTasks Bot — beginner-friendly Telegram task manager (private chats).

SQLite stores tasks; Telegram provides the interface; a 20-second job checks
reminders. No database server or web dashboard is required.
"""

import logging
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
TOKEN = os.getenv("BOT_TOKEN")
DB_PATH = ROOT / "tasks.db"
IRAQ = ZoneInfo("Asia/Baghdad")
UTC = timezone.utc
DATE_FORMAT = "%Y-%m-%d %H:%M"
PAGE_SIZE = 5

logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
# INFO-level HTTP logs could expose the secret token in the request URL.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logger = logging.getLogger("mytasks")


def button(text, data):
    return InlineKeyboardButton(text, callback_data=data)


def markup(*rows):
    return InlineKeyboardMarkup([list(row) for row in rows])


@contextmanager
def database():
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        yield db
        db.commit()
    finally:
        db.close()


def init_database():
    """Upgrade old databases safely, without deleting any tasks."""
    with database() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                completed INTEGER NOT NULL DEFAULT 0,
                due_at TEXT,
                reminder_at TEXT
            )
        """)
        existing = {r["name"] for r in db.execute("PRAGMA table_info(tasks)")}
        for col, definition in {
            "completed": "INTEGER NOT NULL DEFAULT 0",
            "due_at": "TEXT",
            "reminder_at": "TEXT",
        }.items():
            if col not in existing:
                db.execute(f"ALTER TABLE tasks ADD COLUMN {col} {definition}")
        db.execute("CREATE INDEX IF NOT EXISTS idx_tasks_user ON tasks(user_id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_tasks_reminders ON tasks(reminder_at)")


def all_tasks(user_id):
    with database() as db:
        return db.execute(
            "SELECT * FROM tasks WHERE user_id = ? ORDER BY id DESC", (user_id,)
        ).fetchall()


def get_task(user_id, task_id):
    with database() as db:
        return db.execute(
            "SELECT * FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id)
        ).fetchone()


def get_task_by_id(task_id):
    with database() as db:
        return db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()


def add_task(user_id, title, due):
    timestamp = due.astimezone(UTC).isoformat() if due else None
    with database() as db:
        result = db.execute(
            "INSERT INTO tasks (user_id, title, due_at, reminder_at) VALUES (?, ?, ?, ?)",
            (user_id, title, timestamp, timestamp),
        )
        return result.lastrowid


def edit_task(user_id, task_id, *, title=None, change_date=False, due=None):
    """Changing the title alone does not disturb the already scheduled reminder."""
    with database() as db:
        original = db.execute(
            "SELECT * FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id)
        ).fetchone()
        if original is None:
            return False
        name = title if title is not None else original["title"]
        deadline = (due.astimezone(UTC).isoformat() if due else None) if change_date else original["due_at"]
        reminder = original["reminder_at"]
        if change_date:
            reminder = deadline if not original["completed"] else None
        db.execute(
            "UPDATE tasks SET title=?, due_at=?, reminder_at=? WHERE id=? AND user_id=?",
            (name, deadline, reminder, task_id, user_id),
        )
    return True


def mark_complete(user_id, task_id, completed):
    task = get_task(user_id, task_id)
    if task is None:
        return False
    reminder = None
    if not completed and task["due_at"]:
        due = datetime.fromisoformat(task["due_at"])
        reminder = due if due > datetime.now(UTC) else datetime.now(UTC) + timedelta(hours=1)
    with database() as db:
        db.execute(
            "UPDATE tasks SET completed=?, reminder_at=? WHERE id=? AND user_id=?",
            (int(completed), reminder.isoformat() if reminder else None, task_id, user_id),
        )
    return True


def remove_task(user_id, task_id):
    with database() as db:
        db.execute("DELETE FROM tasks WHERE id=? AND user_id=?", (task_id, user_id))


def postpone_reminder(user_id, task_id, when):
    if when.tzinfo is None or when <= datetime.now(UTC):
        return False
    with database() as db:
        result = db.execute(
            "UPDATE tasks SET reminder_at=? WHERE id=? AND user_id=? AND completed=0",
            (when.astimezone(UTC).isoformat(), task_id, user_id),
        )
        return result.rowcount == 1


def to_local(stamp):
    if not stamp:
        return "بدون موعد"
    return datetime.fromisoformat(stamp).astimezone(IRAQ).strftime(DATE_FORMAT)


def parse_deadline(value):
    """Absolute timestamp in Iraqi local time, or the Arabic word for 'no date'."""
    value = value.strip()
    if value in ("بدون", "تخطي"):
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", value):
        raise ValueError("الصيغة الصحيحة: <code>YYYY-MM-DD HH:MM</code>، أو اكتب <b>بدون</b>.")
    try:
        local = datetime.strptime(value, DATE_FORMAT).replace(tzinfo=IRAQ)
    except ValueError as error:
        raise ValueError("التاريخ أو الساعة مو صحيحين، جرب مرة اخرى.") from error
    if local <= datetime.now(IRAQ):
        raise ValueError("اختار موعد بالمستقبل، ليس وقت مضى.")
    return local.astimezone(UTC)


def parse_snooze(value):
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,5}", value):
        minutes = int(value)
        if not 1 <= minutes <= 10080:
            raise ValueError("اكتب دقائق من 1 إلى 10080 (أسبوع كحد أقصى).")
        return datetime.now(UTC) + timedelta(minutes=minutes)
    due = parse_deadline(value)
    if due is None:
        raise ValueError("للتأجيل اختار وقت بالمستقبل، وليس كلمة بدون.")
    return due


def summarize(user_id):
    tasks = all_tasks(user_id)
    now = datetime.now(UTC)
    today = datetime.now(IRAQ).date()
    completed = sum(bool(t["completed"]) for t in tasks)
    due_today = sum(
        bool(t["due_at"]) and datetime.fromisoformat(t["due_at"]).astimezone(IRAQ).date() == today
        for t in tasks
    )
    overdue = sum(
        not t["completed"] and bool(t["due_at"])
        and datetime.fromisoformat(t["due_at"]) < now
        for t in tasks
    )
    return len(tasks), completed, due_today, overdue


def percent_bar(completed, total):
    fraction = completed / total if total else 0
    filled = round(fraction * 10)
    return "🟦" * filled + "▫️" * (10 - filled), fraction * 100


def home_screen(user_id):
    total, done, today, late = summarize(user_id)
    bar, percentage = percent_bar(done, total)
    text = (
        "🤖 <b>MyTasks | منظّم مهامي</b>\n"
        "━━━━━━━━━━━━━━\n"
        "كل يوم خطوة صغيرة للإنجاز ✨\n\n"
        f"🗂 <b>كل المهام:</b> {total}     ✅ <b>مكتملة:</b> {done}\n"
        f"📅 <b>اليوم:</b> {today}     🔴 <b>متأخرة:</b> {late}\n\n"
        f"{bar}\n"
        f"🎯 <b>الإنجاز:</b> {percentage:.0f}%\n\n"
    )
    keyboard = markup(
        [button("➕ مهمة جديدة", "add"), button("📋 كل المهام", "list:all:0")],
        [button("📅 مهام اليوم", "list:today:0"), button("🔎 تصفية المهام", "filters")],
        [button("📊 إحصائياتي", "stats"), button("🔔 التذكيرات", "reminders")],
        [button("❔ المساعدة", "help"), button("ℹ️ عن البوت", "about")],
    )
    return text, keyboard


def filtered_tasks(user_id, mode):
    tasks = all_tasks(user_id)
    now = datetime.now(UTC)
    today = datetime.now(IRAQ).date()
    if mode == "pending":
        return [t for t in tasks if not t["completed"]]
    if mode == "done":
        return [t for t in tasks if t["completed"]]
    if mode == "overdue":
        return [t for t in tasks if not t["completed"] and t["due_at"]
                and datetime.fromisoformat(t["due_at"]) < now]
    if mode == "today":
        return [t for t in tasks if t["due_at"]
                and datetime.fromisoformat(t["due_at"]).astimezone(IRAQ).date() == today]
    return tasks


VIEW_LABELS = {
    "all": "📋 كل المهام",
    "pending": "⏳ غير المكتملة",
    "done": "✅ المكتملة",
    "overdue": "🔴 المتأخرة",
    "today": "📅 مهام اليوم",
}


def short(text, n=45):
    return text if len(text) <= n else text[:n-1] + "…"


def list_screen(user_id, mode="all", page=0):
    mode = mode if mode in VIEW_LABELS else "all"
    tasks = filtered_tasks(user_id, mode)
    count = len(tasks)
    last_page = max(0, (count - 1) // PAGE_SIZE)
    page = min(max(0, page), last_page)
    current = tasks[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]

    title = VIEW_LABELS[mode]
    text = f"<b>{title}</b>\n━━━━━━━━━━━━━━\n"
    text += f"📌 العدد: <b>{count}</b> | صفحة {page + 1} من {last_page + 1}\n\n"
    keyboard = []
    if not current:
        text += "لا يوجد مهام بهذا القسم حالياً 🌱"
    else:
        text += "<i>اضغط على المهمة حتى تفتح تفاصيلها:</i>\n"
        for i, task in enumerate(current, page * PAGE_SIZE + 1):
            status = "✅" if task["completed"] else "⏳"
            due = f" · {to_local(task['due_at'])[5:]}" if task["due_at"] else ""
            text += f"\n{status} <b>{i}.</b> {escape(short(task['title'], 54))}{escape(due)}"
            keyboard.append([button(f"{status} {i}. {short(task['title'], 34)}", f"task:{task['id']}:{mode}:{page}")])

    navigation = []
    if page > 0:
        navigation.append(button("◀️ السابق", f"list:{mode}:{page-1}"))
    if page < last_page:
        navigation.append(button("التالي ▶️", f"list:{mode}:{page+1}"))
    if navigation:
        keyboard.append(navigation)
    keyboard.extend([
        [button("➕ إضافة مهمة", "add"), button("🔎 التصفية", "filters")],
        [button("🏠 الرئيسية", "home")],
    ])
    return text, InlineKeyboardMarkup(keyboard)


def filters_screen():
    return (
        "🔎 <b>تصفية المهام</b>\n━━━━━━━━━━━━━━\n"
        "اختار نوع المهام اللي تريدي ان تراها:",
        markup(
            [button("📋 الكل", "list:all:0"), button("⏳ غير المكتملة", "list:pending:0")],
            [button("✅ المكتملة", "list:done:0"), button("🔴 المتأخرة", "list:overdue:0")],
            [button("📅 مهام اليوم", "list:today:0")],
            [button("🏠 الرئيسية", "home")],
        ),
    )


def detail_screen(task, mode="all", page=0):
    status = "✅ مكتملة" if task["completed"] else "⏳ بانتظار الإنجاز"
    reminder = (
        to_local(task["reminder_at"]) if task["reminder_at"] else "لا يوجد تذكير قادم"
    )
    text = (
        "🗒 <b>تفاصيل المهمة</b>\n━━━━━━━━━━━━━━\n"
        f"📝 <b>المهمة:</b> {escape(task['title'])}\n\n"
        f"📍 <b>الحالة:</b> {status}\n"
        f"📅 <b>موعد الإنجاز:</b> {escape(to_local(task['due_at']))}\n"
        f"🔔 <b>التذكير القادم:</b> {escape(reminder)}\n\n"
        "<i>اختار الإجراء المناسب:</i>"
    )
    task_id = task["id"]
    status_action = "undo" if task["completed"] else "done"
    status_label = "↩️ إلغاء الإنجاز" if task["completed"] else "✅ تم الإنجاز"
    keyboard = markup(
        [button(status_label, f"{status_action}:{task_id}:{mode}:{page}"),
         button("✏️ تعديل", f"edit:{task_id}:{mode}:{page}")],
        [button("⏰ تأجيل التذكير", f"snooze:{task_id}") if not task["completed"]
         else button("🔕 مكتملة", f"task:{task_id}:{mode}:{page}"),
         button("🗑️ حذف", f"delete:{task_id}:{mode}:{page}")],
        [button("⬅️ رجوع للقائمة", f"list:{mode}:{page}"), button("🏠 الرئيسية", "home")],
    )
    return text, keyboard


def stats_screen(user_id):
    total, done, today, overdue = summarize(user_id)
    bar, pct = percent_bar(done, total)
    return (
        "📊 <b>إحصائيات مهامك</b>\n━━━━━━━━━━━━━━\n"
        f"🗂 كل المهام: <b>{total}</b>\n"
        f"✅ المكتملة: <b>{done}</b>\n"
        f"⏳ المتبقية: <b>{total-done}</b>\n"
        f"📅 مهام اليوم: <b>{today}</b>\n"
        f"🔴 المتأخرة: <b>{overdue}</b>\n\n"
        f"{bar}\n🎯 <b>نسبة الإنجاز: {pct:.1f}%</b>",
        markup([button("📋 مهامي", "list:all:0"), button("🏠 الرئيسية", "home")]),
    )


def reminder_screen(user_id):
    tasks = [t for t in all_tasks(user_id) if not t["completed"] and t["reminder_at"]]
    tasks.sort(key=lambda t: t["reminder_at"])
    text = "🔔 <b>التذكيرات المجدولة</b>\n━━━━━━━━━━━━━━\n"
    if not tasks:
        text += "حالياً لا يوجد تذكيرات مفعّلة."
    else:
        for task in tasks[:12]:
            text += f"\n• {escape(short(task['title'], 65))}\n  🕒 {escape(to_local(task['reminder_at']))}\n"
        if len(tasks) > 12:
            text += f"\n... وأكو {len(tasks)-12} تذكيرات أخرى."
    return text, markup([button("🏠 الرئيسية", "home")])


def help_screen():
    example = (datetime.now(IRAQ) + timedelta(hours=2)).strftime(DATE_FORMAT)
    text = (
        "❔ <b>دليل استخدام MyTasks</b>\n━━━━━━━━━━━━━━\n"
        "<b>➕ إضافة مهمة:</b> اكتب الاسم، وبعدها موعد الإنجاز.\n\n"
        f"<b>📅 التاريخ:</b> بهذا الشكل <code>{example}</code> "
        "(بتوقيت العراق، 24 ساعة)، أو اختر زر موعد جاهز،أو اكتب <b>بدون</b>.\n\n"
        "<b>📋 المهام:</b> افتح مهمة حتى تكملها أو تعدلها أو تحذفها.\n\n"
        "<b>🔎 التصفية:</b> الكل، غير المكتملة، المكتملة، المتأخرة، ومهام اليوم.\n\n"
        "<b>🔔 التذكير:</b> يوصل عند موعد المهمة إذا ما كانت مكتملة.\n\n"
        "<b>⏰ التأجيل:</b> من إشعار التذكير اختار وقت جديد. هذا ما يغيّر موعد الإنجاز الأصلي.\n\n"
        "الأوامر: /start  /help  /reminders  /cancel"
    )
    return text, markup([button("➕ إضافة مهمة", "add"), button("🏠 الرئيسية", "home")])


def about_screen():
    return (
        "🤖 <b>MyTasks Bot</b>\n━━━━━━━━━━━━━━\n"
        "مساعد بسيط لإدارة المهام والتذكير بالمواعيد ✨\n\n"
        "🕒 توقيت العراق  •  🔐 مهام خاصة بكل مستخدم\n\n"
        "<i>مصنوع للتعلّم وللاستخدام اليومي.</i>",
        markup([button("❔ مساعدة", "help"), button("🏠 الرئيسية", "home")]),
    )


def cancel_button():
    return markup([button("❌ إلغاء والرجوع للرئيسية", "cancel")])


def date_prompt():
    example = (datetime.now(IRAQ) + timedelta(hours=2)).strftime(DATE_FORMAT)
    text = (
        "📅 <b>حددي موعد الإنجاز</b>\n━━━━━━━━━━━━━━\n"
        "اكتب التاريخ والساعة بتوقيت العراق، مثل:\n"
        f"<code>{example}</code>\n\n"
        "أو اختاري موعد سريع، أو <b>بدون موعد</b> 👇"
    )
    keyboard = markup(
        [button("⏱ بعد 15 دقيقة", "datepick:15"), button("🕐 بعد ساعة", "datepick:60")],
        [button("🌅 باچر 9 صباحاً", "datepick:tomorrow"), button("🔕 بدون موعد", "datepick:none")],
        [button("❌ إلغاء", "cancel")],
    )
    return text, keyboard


def snooze_prompt(task):
    text = (
        f"⏰ <b>تأجيل تذكير المهمة</b>\n📝 {escape(task['title'])}\n\n"
        "اختار وقت جاهز أو اكتب عدد الدقائق (مثل <code>45</code>)\n"
        "أو تاريخ وساعة مثل <code>2026-11-10 18:30</code>.\n\n"
        "<i>هذا يغيّر وقت التذكير فقط، مو موعد الإنجاز.</i>"
    )
    keyboard = markup(
        [button("15 دقيقة", "snoozepick:15"), button("30 دقيقة", "snoozepick:30")],
        [button("ساعة", "snoozepick:60"), button("✍️ أحدد بنفسي", "snoozepick:custom")],
        [button("❌ إلغاء", "cancel")],
    )
    return text, keyboard


async def show(update, text, keyboard=None):
    """Edit the current menu when possible, rather than piling up new messages."""
    if update.callback_query:
        query = update.callback_query
        try:
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        except BadRequest as error:
            if "not modified" in str(error).lower():
                return
            # Some old messages can't be edited; send a new menu instead.
            await query.message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
    else:
        await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)


async def home(update, context):
    context.user_data.clear()
    await show(update, *home_screen(update.effective_user.id))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("افتح محادثة الخاصة حتى نحفظ مهامك ونرسل التذكيرات 🔐")
        return
    await home(update, context)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("استخدم البوت بمحادثة خاصة 🔐")
        return
    context.user_data.clear()
    await show(update, "✅ تم الإلغاء.\n\n" + home_screen(update.effective_user.id)[0], home_screen(update.effective_user.id)[1])


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show(update, *help_screen())


async def reminders_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("افتح محادثتك الخاصة حتى ترى تذكيراتك 🔐")
        return
    await show(update, *reminder_screen(update.effective_user.id))


async def after_saved(update, task_id, notice):
    task = get_task(update.effective_user.id, task_id)
    if not task:
        await show(update, "المهمة مو موجودة بعد.", markup([button("🏠 الرئيسية", "home")]))
        return
    text, keyboard = detail_screen(task)
    await show(update, f"{notice}\n\n" + text, keyboard)


async def save_due_choice(update, context, deadline):
    user_id = update.effective_user.id
    step = context.user_data.get("step")
    if step == "add_due":
        title = context.user_data.get("new_title")
        if not title:
            context.user_data.clear()
            await show(update, "انتهت عملية الإضافة. ابدء من جديد.", markup([button("➕ إضافة", "add")]))
            return
        task_id = add_task(user_id, title, deadline)
        context.user_data.clear()
        await after_saved(update, task_id, "🎉 <b>تمت إضافة المهمة!</b>")
        return
    if step == "edit_due":
        task_id = context.user_data.get("task_id")
        title = context.user_data.get("new_title")
        success = edit_task(user_id, task_id, title=title, change_date=True, due=deadline)
        context.user_data.clear()
        if not success:
            await show(update, "المهمة حذفت قبل التعديل.", markup([button("🏠 الرئيسية", "home")]))
            return
        await after_saved(update, task_id, "✅ <b>تم حفظ التعديلات والموعد الجديد!</b>")
        return
    await show(update, "اختار إضافة أو تعديل مهمة أولاً.", markup([button("🏠 الرئيسية", "home")]))


async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = query.from_user.id

    if data in ("home", "cancel"):
        await home(update, context)
        return
    if data == "filters":
        context.user_data.clear()
        await show(update, *filters_screen())
        return
    if data == "help":
        await show(update, *help_screen())
        return
    if data == "about":
        await show(update, *about_screen())
        return
    if data == "stats":
        await show(update, *stats_screen(user_id))
        return
    if data == "reminders":
        await show(update, *reminder_screen(user_id))
        return
    if data == "add":
        context.user_data.clear()
        context.user_data["step"] = "add_title"
        await show(update,
                   "➕ <b>مهمة جديدة</b>\n━━━━━━━━━━━━━━\n\n"
                   "📝 اكتب اسم المهمة برسالة (حدّه 200 حرف):",
                   cancel_button())
        return

    if data.startswith("datepick:"):
        if context.user_data.get("step") not in ("add_due", "edit_due"):
            await show(update, "ابدء إضافة أو تعديل المهمة حتى تختار موعد.", cancel_button())
            return
        chosen = data.split(":", 1)[1]
        if chosen == "none":
            due = None
        elif chosen == "tomorrow":
            next_day = datetime.now(IRAQ).date() + timedelta(days=1)
            due = datetime.combine(next_day, datetime.min.time(), tzinfo=IRAQ).replace(hour=9).astimezone(UTC)
        elif chosen in ("15", "60"):
            due = datetime.now(UTC) + timedelta(minutes=int(chosen))
        else:
            await show(update, "الخيار غير معروف.", cancel_button())
            return
        await save_due_choice(update, context, due)
        return

    if data.startswith("snoozepick:"):
        if context.user_data.get("step") != "snooze":
            await show(update, "اختر تأجيل التذكير من المهمة أولاً.", cancel_button())
            return
        task_id = context.user_data.get("task_id")
        task = get_task(user_id, task_id)
        if not task or task["completed"]:
            context.user_data.clear()
            await show(update, "المهمة حذفت أو اصبحت مكتملة.", markup([button("🏠 الرئيسية", "home")]))
            return
        picked = data.split(":", 1)[1]
        if picked == "custom":
            await show(update,
                       "✍️ اكتب عدد الدقائق أو التاريخ والساعة اللي تريديها:\n"
                       "مثال: <code>45</code> أو <code>2026-11-10 18:30</code>", cancel_button())
            return
        if picked not in ("15", "30", "60"):
            return
        future = datetime.now(UTC) + timedelta(minutes=int(picked))
        okay = postpone_reminder(user_id, task_id, future)
        context.user_data.clear()
        if okay:
            await after_saved(update, task_id,
                              f"⏰ <b>تأجل التذكير إلى:</b> {escape(future.astimezone(IRAQ).strftime(DATE_FORMAT))}")
        else:
            await show(update, "ما نستطع ان نأجل المهمة.", markup([button("🏠 الرئيسية", "home")]))
        return

    if data.startswith("list:"):
        parts = data.split(":")
        if len(parts) != 3 or parts[1] not in VIEW_LABELS or not parts[2].isdigit():
            return
        context.user_data.clear()
        await show(update, *list_screen(user_id, parts[1], int(parts[2])))
        return

    parts = data.split(":")
    action = parts[0]
    if len(parts) < 2 or not parts[1].isdigit():
        return
    task_id = int(parts[1])
    mode = parts[2] if len(parts) > 2 and parts[2] in VIEW_LABELS else "all"
    page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
    task = get_task(user_id, task_id)
    if task is None:
        await show(update, "هاي المهمة ليست موجودة بعد.", markup([button("📋 مهامي", "list:all:0")]))
        return

    if action == "task":
        context.user_data.clear()
        await show(update, *detail_screen(task, mode, page))
        return
    if action in ("done", "undo"):
        context.user_data.clear()
        mark_complete(user_id, task_id, action == "done")
        updated = get_task(user_id, task_id)
        await show(update, *detail_screen(updated, mode, page))
        return
    if action == "delete":
        context.user_data.clear()
        await show(update,
                   f"🗑️ <b>تأكيد الحذف</b>\n\n{escape(task['title'])}\n\nمتأكدة تريدين تحذفين المهمة؟",
                   markup([button("✅ نعم، احذف", f"yesdelete:{task_id}:{mode}:{page}")],
                          [button("❌ لا، رجوع", f"task:{task_id}:{mode}:{page}")]))
        return
    if action == "yesdelete":
        remove_task(user_id, task_id)
        context.user_data.clear()
        text, keyboard = list_screen(user_id, mode, page)
        await show(update, "🗑️ <b>تم حذف المهمة.</b>\n\n" + text, keyboard)
        return
    if action == "edit":
        context.user_data.clear()
        await show(update,
                   f"✏️ <b>تعديل المهمة</b>\n\n📝 {escape(task['title'])}\n"
                   f"📅 {escape(to_local(task['due_at']))}\n\ماذا تريد ان تغير ؟",
                   markup([button("📝 النص", f"edittitle:{task_id}")],
                          [button("📅 الموعد", f"editdate:{task_id}")],
                          [button("✏️ الاثنين", f"editboth:{task_id}")],
                          [button("↩️ رجوع", f"task:{task_id}:{mode}:{page}")]))
        return
    if action in ("edittitle", "editdate", "editboth"):
        context.user_data.clear()
        context.user_data["task_id"] = task_id
        if action == "editdate":
            context.user_data["step"] = "edit_due"
            await show(update, *date_prompt())
        else:
            context.user_data["step"] = "edit_both_title" if action == "editboth" else "edit_title"
            await show(update, "✏️ <b>اكتبي اسم المهمة الجديد:</b>", cancel_button())
        return
    if action == "snooze":
        if task["completed"]:
            await show(update, "✅ المهمة مكتملة، لا تحتاج تذكير.",
                       markup([button("🏠 الرئيسية", "home")]))
            return
        context.user_data.clear()
        context.user_data["step"] = "snooze"
        context.user_data["task_id"] = task_id
        await show(update, *snooze_prompt(task))
        return


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    message = update.message.text.strip()
    step = context.user_data.get("step")
    user_id = update.effective_user.id

    if step in ("add_title", "edit_title", "edit_both_title"):
        if not 1 <= len(message) <= 200:
            await show(update, "⚠️ اكتب اسم من 1 إلى 200 حرف. أو /cancel", cancel_button())
            return
        if step == "add_title":
            context.user_data["new_title"] = message
            context.user_data["step"] = "add_due"
            await show(update, *date_prompt())
            return
        if step == "edit_both_title":
            context.user_data["new_title"] = message
            context.user_data["step"] = "edit_due"
            await show(update, *date_prompt())
            return
        task_id = context.user_data.get("task_id")
        ok = edit_task(user_id, task_id, title=message)
        context.user_data.clear()
        if ok:
            await after_saved(update, task_id, "✅ <b>تم تعديل اسم المهمة!</b>")
        else:
            await show(update, "المهمة حذفت.", markup([button("🏠 الرئيسية", "home")]))
        return

    if step in ("add_due", "edit_due"):
        try:
            when = parse_deadline(message)
        except ValueError as error:
            await show(update, f"⚠️ {error}\n\nحاول مرة ثانية أو اختر الزر:", date_prompt()[1])
            return
        await save_due_choice(update, context, when)
        return

    if step == "snooze":
        task_id = context.user_data.get("task_id")
        task = get_task(user_id, task_id)
        if not task or task["completed"]:
            context.user_data.clear()
            await show(update, "المهمة حذفت أو مكتملة.", markup([button("🏠 الرئيسية", "home")]))
            return
        try:
            future = parse_snooze(message)
        except ValueError as error:
            await show(update, f"⚠️ {error}\nحاول مرة ثانية.", cancel_button())
            return
        ok = postpone_reminder(user_id, task_id, future)
        context.user_data.clear()
        if ok:
            await after_saved(update, task_id,
                              f"⏰ <b>تم تأجيل التذكير!</b>\n🔔 {escape(future.astimezone(IRAQ).strftime(DATE_FORMAT))}")
        else:
            await show(update, "ما نستطع نأجل المهمة.", markup([button("🏠 الرئيسية", "home")]))
        return

    await show(update, "استخدم /start حتى تفتح القائمة الرئيسية ✨",
               markup([button("🏠 الرئيسية", "home")]))


async def check_due_reminders(context: ContextTypes.DEFAULT_TYPE):
    """Read SQLite every 20 seconds so edited and postponed dates are respected."""
    with database() as db:
        candidates = db.execute(
            "SELECT id FROM tasks WHERE completed=0 AND reminder_at IS NOT NULL "
            "ORDER BY reminder_at ASC LIMIT 500"
        ).fetchall()

    for item in candidates:
        task = get_task_by_id(item["id"])
        if not task or task["completed"] or not task["reminder_at"]:
            continue
        expected = task["reminder_at"]
        try:
            when = datetime.fromisoformat(expected)
            if when.tzinfo is None:
                raise ValueError("timezone missing")
        except ValueError:
            logger.warning("Invalid reminder time for task %s", task["id"])
            continue
        if when > datetime.now(UTC):
            continue
        try:
            await context.bot.send_message(
                chat_id=task["user_id"],
                text=("🔔 <b>تذكير بمهمة!</b>\n━━━━━━━━━━━━━━\n\n"
                      f"📝 {escape(task['title'])}\n"
                      f"📅 موعد الإنجاز: {escape(to_local(task['due_at']))}\n\n"
                      "أنجزتها او تحب تأجلي التذكير؟"),
                parse_mode=ParseMode.HTML,
                reply_markup=markup(
                    [button("✅ أنجزتها", f"done:{task['id']}" )],
                    [button("⏰ أختار موعد تذكير جديد", f"snooze:{task['id']}")],
                    [button("📋 تفاصيل المهمة", f"task:{task['id']}:all:0")],
                ),
            )
        except Exception as error:
            logger.warning("Reminder send failed for task %s: %s", task["id"], type(error).__name__)
            retry = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
            with database() as db:
                db.execute(
                    "UPDATE tasks SET reminder_at=? WHERE id=? AND completed=0 AND reminder_at=?",
                    (retry, task["id"], expected),
                )
        else:
            with database() as db:
                db.execute(
                    "UPDATE tasks SET reminder_at=NULL WHERE id=? AND completed=0 AND reminder_at=?",
                    (task["id"], expected),
                )
            logger.info("Reminder delivered for task %s", task["id"])


async def setup_bot(app):
    app.job_queue.run_repeating(check_due_reminders, interval=20, first=3, name="reminder_checker")
    try:
        await app.bot.set_my_commands([
            BotCommand("start", "القائمة الرئيسية"),
            BotCommand("help", "طريقة استخدام البوت"),
            BotCommand("reminders", "التذكيرات القادمة"),
            BotCommand("cancel", "إلغاء العملية الحالية"),
        ])
    except Exception as error:
        logger.warning("Could not register Telegram command menu: %s", type(error).__name__)
    logger.info("Reminder checker ready (every 20 seconds)")


async def on_error(update, context):
    logger.error("Unexpected bot handler error: %s", type(context.error).__name__)


def main():
    if not TOKEN:
        raise RuntimeError("أضيفي BOT_TOKEN داخل ملف .env أولاً")
    init_database()
    app = (
        ApplicationBuilder()
        .token(TOKEN)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(30)
        .post_init(setup_bot)
        .build()
    )
    if app.job_queue is None:
        raise RuntimeError('Run: python -m pip install "python-telegram-bot[job-queue]"')
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("reminders", reminders_command))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_error_handler(on_error)
    print("MyTasks Bot is running... (Baghdad time)")
    app.run_polling()


if __name__ == "__main__":
    main()
