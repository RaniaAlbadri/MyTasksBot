# 🤖 MyTasks Bot

A beginner-friendly Telegram to-do bot built with **Python**, **SQLite**, and `python-telegram-bot`.

## Features

- ➕ Add a task with a deadline, a quick deadline choice, or no deadline.
- 📋 Browse tasks five at a time, with a detail page for each task.
- 🔎 Filter all, pending, completed, and overdue tasks.
- 📅 View tasks due today (Iraq time).
- ✏️ Edit the task title, deadline, or both.
- ✅ Mark tasks completed and undo completion.
- 🗑️ Delete with confirmation.
- 🔔 Send reminders at a due date, even after restarting the bot (if the computer is running).
- ⏰ Postpone only the next reminder by 15/30/60 minutes or a custom amount/date.
- 📊 Show task statistics and a completion indicator.
- 🏠 Simple inline menus, a Help screen and Telegram `/help` command.
- 🔐 Each user only sees their own tasks.

## Requirements

- Python 3.11 or newer
- A Telegram bot token from [@BotFather](https://t.me/BotFather)

## Local setup

1. Download/clone this repository.
2. In the project folder, install dependencies:
   ```powershell
   python -m pip install -r requirements.txt
   ```
3. Make a `.env` file by copying `.env.example`. Put your real, private token there:
   ```dotenv
   BOT_TOKEN=YOUR_TOKEN_HERE
   ```
4. Run:
   ```powershell
   python bot.py
   ```
5. Open a private chat with your Telegram bot and send `/start`.

The bot **creates `tasks.db` automatically**, or upgrades a database from older MyTasks Bot versions without deleting existing tasks. Keep your **original** `tasks.db` beside `bot.py` if you're upgrading.

## Telegram commands

| Command | Purpose |
| --- | --- |
| `/start` | Main menu |
| `/help` | Usage guide |
| `/reminders` | Upcoming reminders |
| `/cancel` | Cancel the current form |

Dates are entered as `YYYY-MM-DD HH:MM` in the `Asia/Baghdad` timezone (24-hour clock).

## Important notes

- The bot uses **polling**, so run **only one copy** of `python bot.py` for the token at a time.
- Notifications require the Python process and Internet connection to be active. GitHub is not hosting.
- Past due reminders are checked after the bot restarts; while it is off, it cannot send.
- The reminder checker runs approximately every 20 seconds, so notifications aren't exact to the second.
- If you previously exposed a bot token in screenshots or logs, **revoke it via @BotFather and use a new one**.
- Never upload `.env` or `tasks.db` to GitHub. `.gitignore` excludes both.

## Tests

Run the self-contained offline tests (no real bot token used):

```powershell
python -m unittest discover -s tests -v
```

## Project layout

```text
MyTasksBot/
├── bot.py
├── requirements.txt
├── .env.example
├── .gitignore
├── README.md
└── tests/
    └── test_bot.py
```

Your local `.env` and `tasks.db` files are not committed.
