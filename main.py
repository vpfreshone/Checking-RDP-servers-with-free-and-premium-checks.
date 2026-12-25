"""
Основной Telegram-бот для проверки RDP/серверов.

Функционал:
- Бесплатные проверки с дневным лимитом
- Премиум-подписка (безлимит + проверка порта 3389)
- Реферальные ссылки
- Проверка хостов (ping + TCP-порт)
- Отправка результата TXT-файлом
"""

import asyncio
import io
import logging
import os
import platform
import re
import socket
import sqlite3
import subprocess
import uuid
from datetime import datetime

from dotenv import load_dotenv
from telegram import KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

# Загружаем .env
load_dotenv()

# ==============================================================================
# 1. КОНФИГУРАЦИЯ
# ==============================================================================

TOKEN = os.getenv("MAIN_BOT_TOKEN", "")
DB_PATH = os.getenv("DB_PATH", "bot_db.sqlite")

FREE_CHECKS_PER_DAY = int(os.getenv("FREE_CHECKS_PER_DAY", "5"))
FREE_LINES_PER_CHECK = int(os.getenv("FREE_LINES_PER_CHECK", "50"))
REFERRAL_BONUS_DAYS = int(os.getenv("REFERRAL_BONUS_DAYS", "7"))
ADMIN_CONTACT = os.getenv("ADMIN_CONTACT", "@your_admin")

# ==============================================================================
# 2. ЛОГИРОВАНИЕ
# ==============================================================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# Состояния ConversationHandler
MAIN_MENU, WAITING_FILE, PROCESSING = range(3)


# ==============================================================================
# 3. ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ПРОВЕРКИ
# ==============================================================================

def extract_host(line: str):
    """Достаёт хост (IP или домен) из строки вида ip:port:login:pass."""
    parts = re.split(r"[:|\s]+", line.strip())
    return parts[0] if parts else None


def is_valid_host(host: str) -> bool:
    """Проверяет, является ли строка корректным IP или доменом."""
    if not host:
        return False

    if re.match(r"^(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})$", host):
        return all(0 <= int(p) <= 255 for p in host.split("."))

    return bool(re.match(r"^[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$", host))


def ping_ip(ip_address: str) -> bool:
    """Пингует хост через системный ping."""
    param = "-n" if platform.system().lower() == "windows" else "-c"
    command = ["ping", param, "1", ip_address]
    with open(os.devnull, "w") as devnull:
        try:
            return subprocess.call(command, stdout=devnull, stderr=devnull) == 0
        except Exception:
            return False


def check_port(ip: str, port: int = 3389, timeout: int = 2) -> bool:
    """Проверяет доступность TCP-порта (по умолчанию RDP 3389)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect((ip, port))
        return True
    except Exception:
        return False


# ==============================================================================
# 4. РАБОТА С БАЗОЙ ДАННЫХ
# ==============================================================================

def get_db_connection():
    return sqlite3.connect(DB_PATH)


def init_db():
    """Создаёт таблицы users, subscriptions, checks при первом запуске."""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            join_date DATETIME DEFAULT CURRENT_TIMESTAMP,
            referral_code TEXT UNIQUE,
            referred_by INTEGER,
            free_checks_used INTEGER DEFAULT 0,
            last_check_date DATE
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS subscriptions (
            subscription_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            start_date DATETIME,
            end_date DATETIME,
            is_active BOOLEAN DEFAULT 1,
            FOREIGN KEY(user_id) REFERENCES users(user_id)
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS checks (
            check_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            check_date DATETIME DEFAULT CURRENT_TIMESTAMP,
            file_name TEXT,
            lines_processed INTEGER,
            results TEXT,
            is_free BOOLEAN,
            FOREIGN KEY(user_id) REFERENCES users(user_id)
        )
        """
    )

    conn.commit()
    conn.close()


def get_remaining_checks(user_id: int) -> int:
    """Сколько бесплатных проверок осталось сегодня."""
    today = datetime.now().strftime("%Y-%m-%d")
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT free_checks_used FROM users WHERE user_id = ? AND last_check_date = ?",
        (user_id, today),
    )
    result = cursor.fetchone()
    conn.close()
    return max(0, FREE_CHECKS_PER_DAY - result[0]) if result else FREE_CHECKS_PER_DAY


def increment_daily_check(user_id: int):
    """Списывает одну бесплатную проверку за сегодня."""
    today = datetime.now().strftime("%Y-%m-%d")
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT free_checks_used FROM users WHERE user_id = ? AND last_check_date = ?",
        (user_id, today),
    )
    result = cursor.fetchone()

    if result:
        cursor.execute(
            "UPDATE users SET free_checks_used = ? "
            "WHERE user_id = ? AND last_check_date = ?",
            (result[0] + 1, user_id, today),
        )
    else:
        cursor.execute(
            "UPDATE users SET free_checks_used = 1, last_check_date = ? "
            "WHERE user_id = ?",
            (today, user_id),
        )

    conn.commit()
    conn.close()


def create_referral_code(user_id: int) -> str:
    """Создаёт уникальный реферальный код пользователю."""
    conn = get_db_connection()
    cursor = conn.cursor()
    code = f"REF-{user_id}-{uuid.uuid4().hex[:6].upper()}"
    cursor.execute(
        "UPDATE users SET referral_code = ? WHERE user_id = ?", (code, user_id)
    )
    conn.commit()
    conn.close()
    return code


def get_user_state(user_id: int):
    """Возвращает состояние пользователя: лимит и активность премиума."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT u.user_id, u.free_checks_used, MAX(s.end_date) AS end_date
        FROM users u
        LEFT JOIN subscriptions s
            ON u.user_id = s.user_id AND s.is_active = 1
        WHERE u.user_id = ?
        """,
        (user_id,),
    )
    user = cursor.fetchone()
    conn.close()

    if user:
        premium_active = bool(
            user[2]
            and datetime.strptime(user[2], "%Y-%m-%d %H:%M:%S") > datetime.now()
        )
        return {
            "user_id": user[0],
            "free_checks_used": user[1],
            "is_premium": premium_active,
        }
    return None


# ==============================================================================
# 5. КЛАВИАТУРЫ
# ==============================================================================

def get_main_keyboard(user_state) -> ReplyKeyboardMarkup:
    if user_state and user_state["is_premium"]:
        keyboard = [
            ["💎 Проверить сервера"],
            ["👥 Мои рефералы", "📜 Условия"],
            ["🔄 Обновить статус"],
        ]
    else:
        keyboard = [
            ["🆓 Бесплатная проверка"],
            ["💎 Купить премиум"],
            ["👥 Мои рефералы", "📜 Условия"],
        ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


def get_processing_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([["❌ Отменить проверку"]], resize_keyboard=True)


def get_back_to_menu_keyboard(user_state) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([["🏠 Главное меню"]], resize_keyboard=True)


# ==============================================================================
# 6. ОБРАБОТЧИКИ
# ==============================================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Команда /start: регистрация пользователя и главное меню."""
    user = update.effective_user
    user_id = user.id

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT OR IGNORE INTO users (user_id, username, full_name) VALUES (?, ?, ?)",
        (user_id, user.username, user.full_name),
    )
    conn.commit()
    conn.close()

    create_referral_code(user_id)
    user_state = get_user_state(user_id)
    remaining_checks = get_remaining_checks(user_id)

    text = (
        f"👋 Привет, {user.full_name}!\n\n"
        "Я бот для проверки RDP серверов\n\n"
        f"• Осталось проверок сегодня: {remaining_checks}/{FREE_CHECKS_PER_DAY}\n"
        "• Отправьте файл с серверами для проверки\n\n"
        "📋 Формат файла:\n"
        "192.168.1.1\n"
        "example.com:3389\n"
        "212.192.30.61:63779:login:pass"
    )
    await update.message.reply_text(text, reply_markup=get_main_keyboard(user_state))
    return MAIN_MENU


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Обрабатывает нажатия кнопок и текстовые команды меню."""
    text = update.message.text
    user_id = update.message.from_user.id
    user_state = get_user_state(user_id)

    if text == "🏠 Главное меню":
        await start(update, context)
        return MAIN_MENU

    if text == "🆓 Бесплатная проверка":
        remaining = get_remaining_checks(user_id)
        if not user_state["is_premium"] and remaining <= 0:
            await update.message.reply_text(
                f"⚠️ Лимит проверок исчерпан! Осталось: {remaining}/{FREE_CHECKS_PER_DAY}\n"
                "Перейдите на премиум для безлимитных проверок.",
                reply_markup=get_main_keyboard(user_state),
            )
            return MAIN_MENU

        await update.message.reply_text(
            "📤 Отправьте TXT файл с серверами для проверки\n\n"
            "Формат файла:\n"
            "192.168.1.1\n"
            "example.com\n"
            "212.192.30.61:63779\n\n"
            "Максимум 50 строк для бесплатной проверки",
            reply_markup=ReplyKeyboardRemove(),
        )
        return WAITING_FILE

    if text == "💎 Проверить сервера":
        await update.message.reply_text(
            "📤 Отправьте TXT файл с серверами для проверки",
            reply_markup=ReplyKeyboardRemove(),
        )
        return WAITING_FILE

    if text == "💎 Купить премиум":
        await update.message.reply_text(
            "💎 <b>Премиум подписка</b>\n\n"
            "Преимущества:\n"
            "- Безлимитные проверки\n"
            "- Неограниченное число строк\n"
            "- Расширенная проверка RDP\n"
            "- История проверок\n\n"
            "Стоимость: 450₽ за 30 дней\n\n"
            f"Для покупки напишите: {ADMIN_CONTACT}",
            parse_mode="HTML",
            reply_markup=get_back_to_menu_keyboard(user_state),
        )
        return MAIN_MENU

    if text == "👥 Мои рефералы":
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT referral_code FROM users WHERE user_id = ?", (user_id,)
        )
        referral_code = cursor.fetchone()[0]
        conn.close()

        await update.message.reply_text(
            "👥 <b>Реферальная программа</b>\n\n"
            f"🔗 Ваша ссылка: https://t.me/{context.bot.username}?start={referral_code}\n\n"
            "Пригласите друзей и получайте бонусы!",
            parse_mode="HTML",
            reply_markup=get_back_to_menu_keyboard(user_state),
        )
        return MAIN_MENU

    if text == "📜 Условия":
        await update.message.reply_text(
            "📜 <b>Условия использования</b>\n\n"
            "1. Используйте бота только для законных целей\n"
            "2. Мы не храним ваши данные после проверки\n"
            "3. Премиум активируется вручную после оплаты\n",
            parse_mode="HTML",
            reply_markup=get_back_to_menu_keyboard(user_state),
        )
        return MAIN_MENU

    if text == "🔄 Обновить статус":
        user_state = get_user_state(user_id)
        await update.message.reply_text(
            "✅ Статус обновлен", reply_markup=get_main_keyboard(user_state)
        )
        return MAIN_MENU

    if text == "❌ Отменить проверку":
        await update.message.reply_text(
            "✅ Проверка отменена", reply_markup=get_main_keyboard(user_state)
        )
        return MAIN_MENU

    await update.message.reply_text(
        "Не понимаю команду. Используйте кнопки меню.",
        reply_markup=get_main_keyboard(user_state),
    )
    return MAIN_MENU


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Принимает TXT-файл, валидирует хосты и запускает фоновую проверку."""
    user_id = update.message.from_user.id
    document = update.message.document
    user_state = get_user_state(user_id)

    if not document.file_name.lower().endswith(".txt"):
        await update.message.reply_text(
            "❌ Нужен TXT файл! Отправьте текстовый файл.",
            reply_markup=get_main_keyboard(user_state),
        )
        return MAIN_MENU

    file = await context.bot.get_file(document.file_id)
    file_content = await file.download_as_bytearray()
    content_str = file_content.decode("utf-8")

    lines = [line.strip() for line in content_str.splitlines() if line.strip()]
    valid_lines = []
    for line in lines:
        host = extract_host(line)
        if host and is_valid_host(host):
            valid_lines.append(line)

    if not valid_lines:
        await update.message.reply_text(
            "❌ Не найдено валидных хостов! Проверьте формат файла.",
            reply_markup=get_main_keyboard(user_state),
        )
        return MAIN_MENU

    context.user_data["file_content"] = content_str
    total_lines = len(valid_lines)

    if user_state and user_state["is_premium"]:
        limit = total_lines
        is_free = False
    else:
        limit = min(FREE_LINES_PER_CHECK, total_lines)
        is_free = True

    await update.message.reply_text(
        f"🔍 Начата проверка {limit} серверов...",
        reply_markup=get_processing_keyboard(),
    )

    context.job_queue.run_once(
        lambda ctx: asyncio.create_task(
            process_servers(
                user_id,
                update.message.chat_id,
                ctx,
                content_str,
                limit,
                is_free,
            )
        ),
        1,
    )
    return PROCESSING


async def process_servers(user_id, chat_id, context, content_str, limit, is_free):
    """Фоновая проверка серверов и отправка TXT-отчёта."""
    user_state = get_user_state(user_id)
    try:
        is_premium = user_state["is_premium"]
        results = {"rdp_ok": [], "ping_ok": [], "dead": []}
        lines = [line.strip() for line in content_str.splitlines() if line.strip()][:limit]
        total = len(lines)

        if total == 0:
            await context.bot.send_message(
                chat_id=chat_id,
                text="⚠️ Нет данных для проверки!",
                reply_markup=get_main_keyboard(user_state),
            )
            return

        if is_free:
            increment_daily_check(user_id)

        processed = 0
        valid_hosts = 0
        for line in lines:
            host = extract_host(line)
            if not host or not is_valid_host(host):
                results["dead"].append(f"[🚫] {line}")
                continue

            valid_hosts += 1
            ping_status = ping_ip(host)
            port_status = check_port(host, 3389) if is_premium else False

            if port_status:
                results["rdp_ok"].append(f"[✅] {line}")
            elif ping_status:
                results["ping_ok"].append(f"[🟠] {line}")
            else:
                results["dead"].append(f"[🔴] {line}")
            processed += 1

        # Сохраняем историю проверки
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO checks (user_id, file_name, lines_processed, results, is_free)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                user_id,
                f"check_{user_id}_{datetime.now().strftime('%Y%m%d%H%M%S')}",
                processed,
                f"RDP: {len(results['rdp_ok'])}, Ping: {len(results['ping_ok'])}, "
                f"Dead: {len(results['dead'])}",
                is_free,
            ),
        )
        conn.commit()
        conn.close()

        # Формируем отчёт
        result_content = (
            f"Результаты проверки:\n\n"
            f"Всего: {total}\nВалидных: {valid_hosts}\n\n"
        )
        if results["rdp_ok"]:
            result_content += "✅ RDP доступен:\n" + "\n".join(results["rdp_ok"]) + "\n\n"
        if results["ping_ok"]:
            result_content += (
                "🟠 Ping доступен:\n" + "\n".join(results["ping_ok"]) + "\n\n"
            )
        if results["dead"]:
            result_content += "🔴 Недоступны:\n" + "\n".join(results["dead"]) + "\n"

        result_bytes = io.BytesIO(result_content.encode("utf-8"))
        result_bytes.name = f"results_{user_id}.txt"

        await context.bot.send_document(
            chat_id=chat_id,
            document=result_bytes,
            caption=(
                f"✅ Проверка завершена!\n"
                f"Обработано: {processed}/{total} строк"
            ),
            reply_markup=get_main_keyboard(user_state),
        )
    except Exception as e:
        logger.error("Ошибка обработки: %s", e, exc_info=True)
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"⚠️ Ошибка: {e}",
            reply_markup=get_main_keyboard(user_state),
        )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Отменяет текущую проверку и возвращает в меню."""
    user_id = update.message.from_user.id
    user_state = get_user_state(user_id)
    await update.message.reply_text(
        "✅ Действие отменено", reply_markup=get_main_keyboard(user_state)
    )
    return MAIN_MENU


# ==============================================================================
# 7. ТОЧКА ВХОДА
# ==============================================================================

def main():
    init_db()
    application = Application.builder().token(TOKEN).build()

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            MAIN_MENU: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text),
                MessageHandler(filters.Document.TEXT, handle_document),
            ],
            WAITING_FILE: [
                MessageHandler(filters.Document.TEXT, handle_document),
                MessageHandler(filters.TEXT & filters.Regex("^🏠 Главное меню$"), start),
            ],
            PROCESSING: [
                MessageHandler(
                    filters.TEXT & filters.Regex("^❌ Отменить проверку$"), cancel
                )
            ],
        },
        fallbacks=[CommandHandler("start", start)],
    )

    application.add_handler(conv_handler)
    logger.info("Основной бот запущен")
    application.run_polling()


if __name__ == "__main__":
    main()