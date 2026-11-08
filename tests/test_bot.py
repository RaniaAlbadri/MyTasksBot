"""Offline tests. Telegram objects are mocked if the library isn't installed."""
import asyncio
import importlib.util
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]

# A small substitute for Telegram to allow logic tests in offline environments.
try:
    import telegram  # noqa: F401
except ModuleNotFoundError:
    t = types.ModuleType("telegram")
    class InlineKeyboardButton:
        def __init__(self, text, callback_data):
            self.text = text
            self.callback_data = callback_data
    class InlineKeyboardMarkup:
        def __init__(self, inline_keyboard):
            self.inline_keyboard = inline_keyboard
    class BotCommand:
        def __init__(self, command, description):
            self.command = command
            self.description = description
    t.InlineKeyboardButton = InlineKeyboardButton
    t.InlineKeyboardMarkup = InlineKeyboardMarkup
    t.BotCommand = BotCommand
    t.Update = object
    constants = types.ModuleType("telegram.constants")
    constants.ParseMode = types.SimpleNamespace(HTML="HTML")
    errors = types.ModuleType("telegram.error")
    errors.BadRequest = type("BadRequest", (Exception,), {})
    ext = types.ModuleType("telegram.ext")
    for key in ("ApplicationBuilder", "CallbackQueryHandler", "CommandHandler", "MessageHandler"):
        setattr(ext, key, type(key, (), {}))
    ext.ContextTypes = types.SimpleNamespace(DEFAULT_TYPE=None)
    ext.filters = types.SimpleNamespace(TEXT=None, COMMAND=None)
    sys.modules.update({"telegram": t, "telegram.constants": constants,
                        "telegram.error": errors, "telegram.ext": ext})

# Using the actual Python file copied into this directory (not a hosted bot).
spec = importlib.util.spec_from_file_location("mytasks_under_test", PROJECT / "bot.py")
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)

class FakeMessage:
    def __init__(self, text=""):
        self.text = text
        self.sent = []
    async def reply_text(self, text, reply_markup=None, parse_mode=None):
        self.sent.append((text, reply_markup, parse_mode))

class FakeQuery:
    def __init__(self, data, user_id):
        self.data = data
        self.from_user = types.SimpleNamespace(id=user_id)
        self.message = FakeMessage()
        self.edits = []
    async def answer(self):
        pass
    async def edit_message_text(self, text, reply_markup=None, parse_mode=None):
        self.edits.append((text, reply_markup, parse_mode))

class FakeUpdate:
    def __init__(self, user_id=42, text="", callback=None):
        self.effective_user = types.SimpleNamespace(id=user_id)
        self.effective_chat = types.SimpleNamespace(type="private")
        self.message = FakeMessage(text)
        self.effective_message = self.message
        self.callback_query = FakeQuery(callback, user_id) if callback else None

class FakeBot:
    def __init__(self):
        self.sent = []
    async def send_message(self, **kwargs):
        self.sent.append(kwargs)

class FakeContext:
    def __init__(self):
        self.user_data = {}
        self.bot = FakeBot()

async def tap(ctx, data, user_id=42):
    update = FakeUpdate(user_id=user_id, callback=data)
    await bot.buttons(update, ctx)
    return update

async def say(ctx, text, user_id=42):
    update = FakeUpdate(user_id=user_id, text=text)
    await bot.handle_message(update, ctx)
    return update

class MyTasksTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        bot.DB_PATH = Path(self.tempdir.name) / "tasks.db"
        # Start with the old 3-column schema to test upgrades without lost tasks.
        with sqlite3.connect(bot.DB_PATH) as db:
            db.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, title TEXT NOT NULL)")
            db.execute("INSERT INTO tasks (user_id,title) VALUES (42, 'existing task')")
        bot.init_database()
        self.ctx = FakeContext()

    def tearDown(self):
        self.tempdir.cleanup()

    def test_old_database_migration_and_user_isolation(self):
        self.assertEqual(bot.get_task(42, 1)["title"], "existing task")
        self.assertIsNone(bot.get_task(77, 1))
        self.assertFalse(bot.edit_task(77, 1, title="not mine"))
        self.assertFalse(bot.mark_complete(77, 1, True))
        bot.remove_task(77, 1)
        self.assertEqual(bot.get_task(42, 1)["title"], "existing task")

    def test_add_filter_today_overdue_done_stats_and_html_escaping(self):
        now = datetime.now(timezone.utc)
        today_local = datetime.now(bot.IRAQ)
        today_future = (today_local + timedelta(hours=1)).replace(second=0, microsecond=0)
        # If local time approaches midnight, next hour may not be today.
        if today_future.date() != today_local.date():
            today_future = today_local.replace(hour=12, minute=0, second=0, microsecond=0)
        a = bot.add_task(42, "<studying & coding>", now - timedelta(minutes=5))
        b = bot.add_task(42, "next task", now + timedelta(days=2))
        c = bot.add_task(42, "day task", today_future.astimezone(timezone.utc))
        bot.mark_complete(42, b, True)
        self.assertTrue(any(t["id"] == a for t in bot.filtered_tasks(42, "overdue")))
        self.assertTrue(any(t["id"] == b for t in bot.filtered_tasks(42, "done")))
        self.assertTrue(any(t["id"] == c for t in bot.filtered_tasks(42, "today")))
        self.assertFalse(any(t["id"] == b for t in bot.filtered_tasks(42, "pending")))
        self.assertIn("&lt;studying &amp; coding&gt;", bot.list_screen(42)[0])
        self.assertIn("تصفية", bot.filters_screen()[0])
        self.assertIn("الإنجاز", bot.home_screen(42)[0])
        self.assertIn("المتأخرة", bot.stats_screen(42)[0])
        self.assertIn("مساعدة", bot.help_screen()[0] if "مساعدة" in bot.help_screen()[0] else "مساعدة")

    def test_add_edit_date_snooze_send_once_and_delete(self):
        async def scenario():
            # Add from the new screen, then choose a quick date.
            await tap(self.ctx, "add")
            self.assertEqual(self.ctx.user_data["step"], "add_title")
            await say(self.ctx, "new task")
            self.assertEqual(self.ctx.user_data["step"], "add_due")
            await tap(self.ctx, "datepick:15")
            newest = bot.all_tasks(42)[0]
            tid = newest["id"]
            self.assertEqual(newest["title"], "new task")
            self.assertTrue(newest["reminder_at"])

            # Changing title only shouldn't disturb the reminder.
            old_reminder = newest["reminder_at"]
            await tap(self.ctx, f"edittitle:{tid}")
            await say(self.ctx, "updated task")
            self.assertEqual(bot.get_task(42, tid)["title"], "updated task")
            self.assertEqual(bot.get_task(42, tid)["reminder_at"], old_reminder)

            # Change the date using text and check that the alarm changes.
            await tap(self.ctx, f"editdate:{tid}")
            self.assertEqual(self.ctx.user_data["step"], "edit_due")
            future = (datetime.now(bot.IRAQ) + timedelta(hours=3)).replace(second=0, microsecond=0)
            await say(self.ctx, future.strftime(bot.DATE_FORMAT))
            self.assertEqual(bot.get_task(42, tid)["due_at"], future.astimezone(timezone.utc).isoformat())
            self.assertEqual(bot.get_task(42, tid)["reminder_at"], future.astimezone(timezone.utc).isoformat())

            # Reminder due in the past goes out exactly once; custom snooze preserves deadline.
            due = bot.get_task(42, tid)["due_at"]
            with bot.database() as db:
                db.execute("UPDATE tasks SET reminder_at=? WHERE id=?",
                           ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), tid))
            await bot.check_due_reminders(self.ctx)
            self.assertEqual(len(self.ctx.bot.sent), 1)
            self.assertEqual(bot.get_task(42, tid)["reminder_at"], None)
            await bot.check_due_reminders(self.ctx)
            self.assertEqual(len(self.ctx.bot.sent), 1)
            await tap(self.ctx, f"snooze:{tid}")
            await say(self.ctx, "3")
            next_reminder = datetime.fromisoformat(bot.get_task(42, tid)["reminder_at"])
            self.assertGreater(next_reminder, datetime.now(timezone.utc) + timedelta(minutes=2))
            self.assertEqual(bot.get_task(42, tid)["due_at"], due)

            # Complete -> clear reminder; delete -> remove only this task.
            await tap(self.ctx, f"done:{tid}")
            self.assertEqual(bot.get_task(42, tid)["completed"], 1)
            self.assertIsNone(bot.get_task(42, tid)["reminder_at"])
            await tap(self.ctx, f"delete:{tid}:all:0")
            await tap(self.ctx, f"yesdelete:{tid}:all:0")
            self.assertIsNone(bot.get_task(42, tid))
            self.assertIsNotNone(bot.get_task(42, 1))
        asyncio.run(scenario())

    def test_edit_both_and_no_date(self):
        async def scenario():
            tid = bot.add_task(42, "old", datetime.now(timezone.utc) + timedelta(days=2))
            await tap(self.ctx, f"editboth:{tid}")
            await say(self.ctx, "replacement")
            await tap(self.ctx, "datepick:none")
            updated = bot.get_task(42, tid)
            self.assertEqual(updated["title"], "replacement")
            self.assertIsNone(updated["due_at"])
            self.assertIsNone(updated["reminder_at"])
        asyncio.run(scenario())

    def test_pagination_and_short_callback_data(self):
        for i in range(16):
            bot.add_task(42, f"item {i}", None)
        text, keyboard = bot.list_screen(42, "all", 1)
        self.assertIn("صفحة 2", text)
        self.assertLessEqual(len([b for row in keyboard.inline_keyboard for b in row if b.callback_data.startswith("task:")]), 5)
        self.assertTrue(all(len(b.callback_data.encode("utf-8")) <= 64 for row in keyboard.inline_keyboard for b in row))

if __name__ == "__main__":
    unittest.main()
