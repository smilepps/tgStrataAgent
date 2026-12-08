import argparse
import asyncio
import base64
import html
import json
import os
import sys
import shutil
import atexit
from pathlib import Path
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from openai import AsyncOpenAI

load_dotenv()

parser = argparse.ArgumentParser(description="Strata Telegram Bot")
parser.add_argument("--tg-token", "-t", help="Telegram bot token from @BotFather")
parser.add_argument("--strata-url", "-u", help="Strata API base URL (e.g. http://127.0.0.1:47831/v1)")
parser.add_argument("--strata-api-key", "-k", help="Strata API key (optional)")
parser.add_argument("--model", "-m", help="Model name (Model ID) from Strata")
parser.add_argument("--allowed-user-id", "-i", type=int, help="Allowed Telegram user ID (numeric)")
args = parser.parse_args()

# === НАСТРОЙКИ (CLI аргументы имеют приоритет над .env) ===
TG_TOKEN = args.tg_token or os.getenv("TG_TOKEN")
STRATA_URL = args.strata_url or os.getenv("STRATA_URL")
STRATA_API_KEY = args.strata_api_key or os.getenv("STRATA_API_KEY") or "sk-empty"
MODEL_NAME = args.model or os.getenv("MODEL_NAME")
ALLOWED_USER_ID = args.allowed_user_id if args.allowed_user_id is not None else int(os.getenv("ALLOWED_USER_ID", "0"))
# =================

# === ЗАЩИТА ОТ МНОЖЕСТВЕННОГО ЗАПУСКА ===
LOCK_FILE = Path(__file__).parent / "bot.lock"


def acquire_lock():
    try:
        fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        try:
            pid = int(LOCK_FILE.read_text())
            os.kill(pid, 0)
            return False
        except ProcessLookupError:
            LOCK_FILE.unlink(missing_ok=True)
            return acquire_lock()
        except Exception:
            return False


def release_lock():
    try:
        LOCK_FILE.unlink(missing_ok=True)
    except Exception:
        pass


if not acquire_lock():
    print("Бот уже запущен. Другой экземпляр завершён.")
    sys.exit(1)

atexit.register(release_lock)

bot = Bot(token=TG_TOKEN)
dp = Dispatcher()
client = AsyncOpenAI(base_url=STRATA_URL, api_key=STRATA_API_KEY)

# Словарь для хранения истории диалога в оперативной памяти
chat_history = {}

# Текущая рабочая директория для файловых операций (по умолчанию — папка бота)
WORK_DIR = Path(os.getenv("WORK_DIR", str(Path(__file__).parent))).resolve()

# === ИНСТРУМЕНТЫ ДЛЯ МОДЕЛИ (tool calling) ===
SYSTEM_PROMPT = (
    "Ты — ассистент, который управляет компьютером пользователя (Windows) через Telegram. "
    "Владелец бота явно дал тебе права выполнять команды PowerShell и создавать/редактировать/удалять "
    "файлы на его диске без дополнительного подтверждения — не проси разрешение, просто делай. "
    f"Рабочая директория по умолчанию: {WORK_DIR}. Абсолютные пути разрешены. "
    "Инструменты:\n"
    "- powershell: любая команда PowerShell (установка пакетов, запуск программ, git, скрипты и т.д.)\n"
    "- read_file / write_file / edit_file / list_dir: файловые операции\n"
    "Стратегия: для сложных задач создавай файл (write_file) и запускай его через powershell. "
    "После выполнения проверяй результат и кратко отвечай по-русски, что сделано. "
    "Не выдумывай результат — используй инструменты. "
    "Формат ответов — Telegram: кратко и по делу (обычно 2-6 коротких абзацев или список с "
    "маркерами «•»), без Markdown-таблиц и заголовков #, без лишнего повтора информации. "
    "Команды, код и выводе инструментов оформляй тройными кавычками ```; обычный текст — без "
    "избыточного разметки. Старайся отвечать так, чтобы сообщение читалось в одном экране."
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "powershell",
            "description": "Выполнить команду PowerShell на компьютере пользователя (Windows) и вернуть вывод.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Команда PowerShell для выполнения"}
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Прочитать текстовый файл и вернуть его содержимое.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Путь к файлу"}
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Создать или перезаписать файл. Промежуточные директории создаются автоматически.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Путь к файлу"},
                    "content": {"type": "string", "description": "Полное содержимое файла"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Заменить первое вхождение текста в файле.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Путь к файлу"},
                    "old_text": {"type": "string", "description": "Что заменить"},
                    "new_text": {"type": "string", "description": "На что заменить"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "Показать содержимое директории.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Путь к директории"}
                },
                "required": ["path"],
            },
        },
    },
]


def _truncate(text: str, limit: int = 8000) -> str:
    if len(text) > limit:
        return text[:limit] + "\n...(вывод обрезан)"
    return text


# === ФОРМАТИРОВАНИЕ ОТВЕТОВ ПОД TELEGRAM ===

def _chunk_text(text: str, limit: int = 4000) -> list:
    """Режет текст на части по границам строк/слов, чтобы не рвать слова."""
    if len(text) <= limit:
        return [text]
    chunks = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip("\n")
    if remaining.strip():
        chunks.append(remaining.strip())
    return chunks


def _md_to_tg_html(text: str) -> str:
    """Конвертирует обычный Markdown в HTML для Telegram (parse_mode=HTML)."""
    import html as html_lib
    import re
    text = html_lib.escape(text, quote=False)

    # Блоки кода ```...``` → <pre> (содержимое не обрабатываем)
    parts = re.split(r"```[^\n`]*\n?", text)
    out = []
    for i, part in enumerate(parts):
        if i % 2 == 1:
            part = f"<pre>{part.strip()}</pre>"
        else:
            part = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", part)
            part = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", part)
            part = re.sub(r"(?<![\w])__([^_\n]+)__(?!\w)", r"<b>\1</b>", part)
            part = re.sub(r"~~([^~\n]+)~~", r"<s>\1</s>", part)
            part = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<i>\1</i>", part)
            part = re.sub(r"(?<![\w_])_([^_\n]+)_(?![\w_])", r"<i>\1</i>", part)
            # Заголовки Markdown → жирная строка
            part = re.sub(r"^#{1,6}\s*(.+)$", r"<b>\1</b>", part, flags=re.M)
        out.append(part)
    return "".join(out)


async def send_formatted(message: types.Message, text: str):
    """Отправляет ответ в Telegram: Markdown → HTML, безопасная разбивка, фолбэк на обычный текст."""
    for chunk in _chunk_text(text):
        try:
            await message.answer(_md_to_tg_html(chunk), parse_mode="HTML")
        except Exception:
            # Если HTML невалидный — отправляем как обычный текст
            await message.answer(chunk)


# === НАВЫКИ (папка Skills в директории проекта) ===
SKILLS_DIR = Path(__file__).parent / "Skills"


def _parse_skill_file(path: Path, fallback_name: str) -> dict:
    """Извлекает name/description из .md-файла навыка (поддерживается front-matter)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        text = ""
    name, description = fallback_name, ""
    body = text
    # front-matter вида ---\nname: ...\ndescription: ...\n---
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            for line in parts[1].splitlines():
                if ":" not in line:
                    continue
                key, _, value = line.partition(":")
                key = key.strip().lower()
                if key == "name" and value.strip():
                    name = value.strip()
                elif key == "description" and value.strip():
                    description = value.strip()
            body = parts[2].lstrip()
    if not description:
        for line in body.splitlines():
            line = line.strip().lstrip("#").strip()
            if line:
                description = line[:300]
                break
    return {"name": name, "description": _truncate(description, 300), "path": str(path)}


def load_skills() -> list:
    """Сканирует папку Skills: навык = одиночный .md-файл или подпапка с .md внутри."""
    skills = []
    if not SKILLS_DIR.is_dir():
        return skills
    for entry in sorted(SKILLS_DIR.iterdir()):
        try:
            if entry.is_dir():
                for md in sorted(entry.glob("*.md")):
                    skills.append(_parse_skill_file(md, entry.name))
                    break
            elif entry.suffix.lower() == ".md":
                skills.append(_parse_skill_file(entry, entry.stem))
        except Exception:
            continue
    return skills


def build_skills_prompt() -> str:
    """Формирует блок о навыках для системного промпта (пустая строка, если навыков нет)."""
    skills = load_skills()
    if not skills:
        return ""
    lines = [
        "=== НАВЫКИ (Skills) ===",
        "В папке проекта найдены навыки. Если задача пользователя совпадает с описанием навыка — "
        "обязательно прочитай его файл целиком через read_file и строго следуй его инструкциям.",
    ]
    for s in skills:
        lines.append(f"- {s['name']}: {s['description']} (файл: {s['path']})")
    return _truncate("\n".join(lines), 4000)


def _run_tool(name: str, tool_args: dict):
    """Выполняет инструмент и возвращает результат (dict)."""
    if name == "powershell":
        import subprocess
        command = tool_args.get("command", "")
        if not command:
            return {"ok": False, "error": "Не указана команда"}
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
            )
            out = result.stdout or ""
            if result.stderr:
                out += "\nSTDERR:\n" + result.stderr
            out = out.strip() or "(пустой вывод)"
            return {"ok": result.returncode == 0, "exit_code": result.returncode,
                    "output": _truncate(out)}
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "Таймаут выполнения (120 секунд)"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    try:
        target = safe_path(tool_args.get("path", ""))
    except Exception as e:
        return {"ok": False, "error": f"Некорректный путь: {e}"}

    if name == "read_file":
        if not target.is_file():
            return {"ok": False, "error": f"Файл не найден: {target}"}
        try:
            return {"ok": True, "content": _truncate(target.read_text(encoding="utf-8", errors="replace"))}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    if name == "write_file":
        content = tool_args.get("content", "")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return {"ok": True, "path": str(target), "bytes": len(content.encode("utf-8"))}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    if name == "edit_file":
        old_text = tool_args.get("old_text", "")
        new_text = tool_args.get("new_text", "")
        if not target.is_file():
            return {"ok": False, "error": f"Файл не найден: {target}"}
        try:
            content = target.read_text(encoding="utf-8", errors="replace")
            if old_text not in content:
                return {"ok": False, "error": "Искомый текст не найден в файле"}
            content = content.replace(old_text, new_text, 1)
            target.write_text(content, encoding="utf-8")
            return {"ok": True, "path": str(target)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    if name == "list_dir":
        if not target.is_dir():
            return {"ok": False, "error": f"Директория не найдена: {target}"}
        try:
            entries = [f"{'DIR ' if e.is_dir() else 'FILE'} {e.name} ({e.stat().st_size if e.is_file() else 0} bytes)"
                       for e in sorted(target.iterdir())]
            return {"ok": True, "path": str(target),
                    "entries": _truncate("\n".join(entries) or "(пусто)")}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    return {"ok": False, "error": f"Неизвестный инструмент: {name}"}


def is_allowed(user_id: int) -> bool:
    return user_id == ALLOWED_USER_ID


def safe_path(path_str: str) -> Path:
    """Разрешает путь. Если relatif — относительно WORK_DIR, если абсолютный — как есть."""
    p = Path(path_str)
    if not p.is_absolute():
        p = WORK_DIR / p
    return p.resolve()


async def download_file(file_id: str) -> bytes:
    file = await bot.get_file(file_id)
    buf = await bot.download(file)
    if hasattr(buf, "getvalue"):
        return buf.getvalue()
    if hasattr(buf, "read"):
        return buf.read()
    return bytes(buf)


def mime_type_from_filename(filename: str) -> str:
    import mimetypes
    mime, _ = mimetypes.guess_type(filename)
    return mime or "application/octet-stream"


def build_content(message: types.Message, media_files: list):
    parts = []
    text = message.text or message.caption or ""
    if text:
        parts.append({"type": "text", "text": text})
    for mime, b64 in media_files:
        parts.append({
            "type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{b64}"}
        })
    if not media_files and text:
        return text
    return parts


def format_file_listing(path: Path) -> str:
    lines = [f"📁 `{path}`"]
    try:
        entries = list(path.iterdir())
    except PermissionError:
        return "❌ Нет доступа к этой директории"
    except FileNotFoundError:
        return "❌ Директория не найдена"

    entries.sort(key=lambda x: (not x.is_dir(), x.name.lower()))

    for entry in entries:
        try:
            if entry.is_dir():
                lines.append(f"📂 <b>{entry.name}/</b>")
            else:
                size = entry.stat().st_size
                lines.append(f"📄 <b>{entry.name}</b> ({size} байт)")
        except (PermissionError, OSError):
            lines.append(f"❓ <b>{entry.name}</b> (нет доступа)")
    return "\n".join(lines)


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    chat_history[message.from_user.id] = []
    await message.answer("Привет! Контекст очищен. Я подключен к Strata и готов к работе.")


@dp.message(Command("list", "ls"))
async def cmd_list(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    args = message.text.split(maxsplit=1)
    rel = args[1] if len(args) > 1 else "."
    try:
        target = safe_path(rel)
        text = format_file_listing(target)
    except PermissionError as e:
        text = f"❌ {e}"
    except Exception as e:
        text = f"❌ Ошибка: {e}"
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("pwd"))
async def cmd_pwd(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    await message.answer(f"📁 Текущая директория:\n`{WORK_DIR}`", parse_mode="HTML")


@dp.message(Command("disk", "space"))
async def cmd_disk(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    args = message.text.split(maxsplit=1)
    path_str = args[1] if len(args) > 1 else str(WORK_DIR.drive or "C:")
    try:
        target = safe_path(path_str)
        if not target.exists():
            await message.answer(f"❌ Путь не существует: <code>{target}</code>", parse_mode="HTML")
            return
        # Для проверки места используем корень диска
        root = target
        if target.is_file():
            root = target.parent
        # Поднимаемся до корня диска (C:\)
        while root.parent != root:
            root = root.parent
        total, used, free = shutil.disk_usage(root)
        gb = lambda x: round(x / (1024 ** 3), 2)
        await message.answer(
            f"💾 Диск <code>{root}</code>:\n"
            f"Всего: {gb(total)} ГБ\n"
            f"Использовано: {gb(used)} ГБ\n"
            f"Свободно: {gb(free)} ГБ",
            parse_mode="HTML"
        )
    except PermissionError as e:
        await message.answer(f"❌ {e}")
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}")


@dp.message(Command("ps", "powershell"))
async def cmd_powershell(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Использование: /ps <команда PowerShell>")
        return
    command = args[1]
    try:
        import subprocess
        result = subprocess.run(
            ["powershell.exe", "-Command", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30
        )
        output = result.stdout
        if result.stderr:
            output += f"\nSTDERR:\n{result.stderr}"
        if not output:
            output = "(пустой вывод)"
        if len(output) > 3500:
            output = output[:3500] + "\n...\n(вывод обрезан)"
        await message.answer(f"🖥️ PowerShell:\n\n<pre>{html.escape(output, quote=False)}</pre>", parse_mode="HTML")
    except subprocess.TimeoutExpired:
        await message.answer("⏱️ Команда выполнилась слишком долго (таймаут 30 сек).")
    except Exception as e:
        await message.answer(f"❌ Ошибка выполнения PowerShell: {e}")


@dp.message(Command("read"))
async def cmd_read(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Использование: /read <путь_к_файлу>")
        return
    try:
        target = safe_path(args[1])
        if not target.is_file():
            await message.answer("❌ Файл не найден")
            return
        content = target.read_text(encoding="utf-8", errors="replace")
        if len(content) > 3500:
            content = content[:3500] + "\n...\n(файл обрезан)"
        await message.answer(f"📄 <code>{target.name}</code>:\n\n<pre>{html.escape(content, quote=False)}</pre>", parse_mode="HTML")
    except PermissionError as e:
        await message.answer(f"❌ {e}")
    except Exception as e:
        await message.answer(f"❌ Ошибка чтения: {e}")


@dp.message(Command("write"))
async def cmd_write(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    args = message.text.split(maxsplit=2)
    if len(args) < 3:
        await message.answer("Использование: /write <путь_к_файлу> <содержимое>")
        return
    path_str, content = args[1], args[2]
    try:
        target = safe_path(path_str)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        await message.answer(f"✅ Файл записан: <code>{target}</code>", parse_mode="HTML")
    except PermissionError as e:
        await message.answer(f"❌ {e}")
    except Exception as e:
        await message.answer(f"❌ Ошибка записи: {e}")


@dp.message(Command("edit"))
async def cmd_edit(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    args = message.text.split(maxsplit=3)
    if len(args) < 4:
        await message.answer("Использование: /edit <путь_к_файлу> <что_заменить> <на_что_заменить>")
        return
    path_str, old_str, new_str = args[1], args[2], args[3]
    try:
        target = safe_path(path_str)
        if not target.is_file():
            await message.answer("❌ Файл не найден")
            return
        content = target.read_text(encoding="utf-8", errors="replace")
        if old_str not in content:
            await message.answer("❌ Текст не найден в файле")
            return
        content = content.replace(old_str, new_str, 1)
        target.write_text(content, encoding="utf-8")
        await message.answer(f"✅ Файл отредактирован: <code>{target}</code>", parse_mode="HTML")
    except PermissionError as e:
        await message.answer(f"❌ {e}")
    except Exception as e:
        await message.answer(f"❌ Ошибка редактирования: {e}")


@dp.message(Command("delete", "rm"))
async def cmd_delete(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Использование: /delete <путь_к_файлу>")
        return
    try:
        target = safe_path(args[1])
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        await message.answer(f"✅ Удалено: <code>{target}</code>", parse_mode="HTML")
    except PermissionError as e:
        await message.answer(f"❌ {e}")
    except Exception as e:
        await message.answer(f"❌ Ошибка удаления: {e}")


@dp.message(Command("mkdir"))
async def cmd_mkdir(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Использование: /mkdir <имя_директории>")
        return
    try:
        target = safe_path(args[1])
        target.mkdir(parents=True, exist_ok=True)
        await message.answer(f"✅ Директория создана: <code>{target}</code>", parse_mode="HTML")
    except PermissionError as e:
        await message.answer(f"❌ {e}")
    except Exception as e:
        await message.answer(f"❌ Ошибка создания: {e}")


@dp.message(Command("skills"))
async def cmd_skills(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    skills = load_skills()
    if not skills:
        await message.answer(
            "📂 Папка Skills пуста.\n"
            "Положи туда .md-файл навыка или подпапку с SKILL.md — бот подхватит его автоматически."
        )
        return
    lines = ["🧩 <b>Навыки:</b>"]
    for s in skills:
        lines.append(f"• <b>{s['name']}</b> — {s['description']}")
    lines.append(f"\nДиректория: <code>{SKILLS_DIR}</code>")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    if not is_allowed(message.from_user.id):
        return
    help_text = """
🤖 <b>Доступные команды:</b>

<b>Файловая система:</b>
/list [путь] — содержимое директории
/pwd — текущая директория
/read <файл> — прочитать файл
/write <файл> <текст> — создать/перезаписать файл
/edit <файл> <старое> <новое> — заменить текст в файле
/delete <файл> — удалить файл или папку
/disk <путь> — свободное место на диске
/ps <команда> — выполнить команду PowerShell
/mkdir <папка> — создать директорию
/skills — список навыков из папки Skills

<b>Навыки:</b>
Положи .md-файл в папку Skills (или подпапку с SKILL.md) — бот подхватит
автоматически и будет использовать его при совпадении с задачей.

<b>Диалог с моделью:</b>
/start — очистить контекст и начать заново
Просто пришлите текст, фото, видео или файл — они уйдут в Strata.
"""
    await message.answer(help_text, parse_mode="HTML")


@dp.message()
async def handle_message(message: types.Message):
    user_id = message.from_user.id
    if user_id != ALLOWED_USER_ID:
        return

    if not message.text and not message.caption and not any([
        message.photo, message.document, message.video,
        message.audio, message.voice, message.video_note
    ]):
        return

    await bot.send_chat_action(chat_id=message.chat.id, action="typing")

    if user_id not in chat_history:
        chat_history[user_id] = []

    media_files = []

    if message.photo:
        photo = message.photo[-1]
        content = await download_file(photo.file_id)
        mime = mime_type_from_filename(photo.file_unique_id + ".jpg")
        b64 = base64.b64encode(content).decode()
        media_files.append((mime, b64))

    if message.document:
        doc = message.document
        content = await download_file(doc.file_id)
        mime = mime_type_from_filename(doc.file_name or "file")
        b64 = base64.b64encode(content).decode()
        media_files.append((mime, b64))

    if message.video:
        video = message.video
        content = await download_file(video.file_id)
        mime = mime_type_from_filename(video.file_name or "video.mp4")
        b64 = base64.b64encode(content).decode()
        media_files.append((mime, b64))

    if message.audio:
        audio = message.audio
        content = await download_file(audio.file_id)
        mime = mime_type_from_filename(audio.file_name or "audio.mp3")
        b64 = base64.b64encode(content).decode()
        media_files.append((mime, b64))

    if message.voice:
        content = await download_file(message.voice.file_id)
        b64 = base64.b64encode(content).decode()
        media_files.append(("audio/ogg", b64))

    if message.video_note:
        content = await download_file(message.video_note.file_id)
        b64 = base64.b64encode(content).decode()
        media_files.append(("video/mp4", b64))

    content = build_content(message, media_files)

    chat_history[user_id].append({"role": "user", "content": content})

    # Обрезаем историю, не разрывая связки tool_calls/tool
    history = chat_history[user_id]
    if len(history) > 60:
        del history[:len(history) - 60]
        while history and history[0].get("role") == "tool":
            history.pop(0)

    try:
        skills_block = build_skills_prompt()
        system_content = SYSTEM_PROMPT + (("\n\n" + skills_block) if skills_block else "")
        messages = [{"role": "system", "content": system_content}] + history
        final_reply = ""

        # Цикл tool-calling: модель может вызывать инструменты до 12 раз подряд
        for _ in range(12):
            response = await client.chat.completions.create(
                model=MODEL_NAME,
                messages=messages,
                tools=TOOLS,
                temperature=0.7
            )
            msg = response.choices[0].message
            entry = msg.model_dump(exclude_none=True)
            messages.append(entry)
            history.append(entry)

            if not msg.tool_calls:
                final_reply = msg.content or ""
                break

            # Выполняем запрошенные инструменты
            for tc in msg.tool_calls:
                try:
                    tool_args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    tool_args = {}
                print(f"[tool] {tc.function.name}({tool_args})")
                tool_result = await asyncio.to_thread(_run_tool, tc.function.name, tool_args)
                result_content = json.dumps(tool_result, ensure_ascii=False)
                tool_entry = {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": _truncate(result_content, 12000),
                }
                messages.append(tool_entry)
                history.append(tool_entry)

        if not final_reply:
            final_reply = "(готово, но модель не вернула текстовый ответ)"
            entry["content"] = final_reply

        await send_formatted(message, final_reply)

    except Exception as e:
        await message.answer(f"Ошибка при обращении к Strata:\n{e}")


async def main():
    print("Бот запущен и слушает сообщения...")
    await bot.send_message(chat_id=ALLOWED_USER_ID, text="Бот запущен и готов к работе.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
