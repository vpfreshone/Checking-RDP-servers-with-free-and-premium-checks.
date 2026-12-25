"""
Админ-бот для управления премиум-подписками RDP-чекера.

Возможности:
- Активация премиума на N дней + уведомление пользователю через основной бот
- Отключение премиума
- Поиск пользователя по ID или username

Использует ту же БД, что и основной бот (DB_PATH).
"""

import logging
import os
import sqlite3
from datetime import datetime, timedelta

from dotenv import load_dotenv
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackContext,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

# Загружаем .env
load_dotenv()

# ==============================================================================
# 1. КОНФИГУРАЦИЯ
# ==============================================================================

ADMIN_BOT_TOKEN = os.getenv("ADMIN_BOT_TOKEN", "")
MAIN_BOT_TOKEN = os.getenv("MAIN_BOT_TOKEN", "")
DB_PATH = os.getenv("DB_PATH", "bot_db.sqlite")

ADMIN_USER_IDS = [
    int(x) for x in os.getenv("ADMIN_USER_IDS", "").split(",") if x.strip()
]

# ==============================================================================
# 2. ЛОГИРОВАНИЕ
# ==============================================================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


# ==============================================================================
# 3. РАБОТА С БД
# ==============================================================================

def get_db_connection():
    return sqlite3.connect(DB_PATH)


def get_user_info(username=None, user_id=None):
    """Возвращает dict с данными пользователя или None."""
    conn = get_db_connection()
    cursor = conn.cursor()

    if user_id:
        cursor.execute(
            """
            SELECT u.user_id, u.username, u.full_name,
                   MAX(s.end_date) AS premium_end
            FROM users u
            LEFT JOIN subscriptions s
                ON u.user_id = s.user_id AND s.is_active = 1
            WHERE u.user_id = ?
            """,
            (user_id,),
        )
    elif username:
        cursor.execute(
            """
            SELECT u.user_id, u.username, u.full_name,
                   MAX(s.end_date) AS premium_end
            FROM users u
            LEFT JOIN subscriptions s
                ON u.user_id = s.user_id AND s.is_active = 1
            WHERE u.username = ?
            """,
            (username,),
        )
    else:
        conn.close()
        return None

    user = cursor.fetchone()
    conn.close()

    if user:
        return {
            "user_id": user[0],
            "username": user[1],
            "full_name": user[2],
            "premium_end": user[3],
        }
    return None


def activate_premium(user_id: int, duration_days: int):
    """
    Активирует премиум на duration_days дней.
    Возвращает (True, end_date) или (False, None).
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT 1 FROM users WHERE user_id = ?", (user_id,))
    if not cursor.fetchone():
        conn.close()
        return False, None

    # Старые подписки — неактивны
    cursor.execute(
        "UPDATE subscriptions SET is_active = 0 WHERE user_id = ?", (user_id,)
    )

    start_date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    end_date = (datetime.now() + timedelta(days=duration_days)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    cursor.execute(
        "INSERT INTO subscriptions (user_id, start_date, end_date, is_active) "
        "VALUES (?, ?, ?, 1)",
        (user_id, start_date, end_date),
    )

    conn.commit()
    conn.close()
    return True, end_date


def deactivate_premium(user_id: int) -> bool:
    """Отключает активные подписки пользователя."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE subscriptions SET is_active = 0 WHERE user_id = ?", (user_id,)
    )
    conn.commit()
    conn.close()
    return True


async def send_premium_notification(user_id: int, duration_days: int, end_date: str):
    """Отправляет пользователю уведомление о выдаче премиума через основной бот."""
    try:
        bot = Bot(token=MAIN_BOT_TOKEN)
        await bot.send_message(
            chat_id=user_id,
            text=(
                f"🎉 Вам выдан премиум-статус на {duration_days} дней!\n"
                f"💎 Теперь у вас безлимитный доступ ко всем функциям бота до {end_date}.\n\n"
                "✅ Преимущества премиум-доступа:\n"
                "- Безлимитные проверки серверов\n"
                "- Проверка неограниченного числа IP-адресов\n"
                "- Расширенная проверка RDP портов\n"
                "- История всех проверок\n"
                "- Приоритетная обработка\n\n"
                "Чтобы начать работу, просто отправьте файл с серверами!"
            ),
        )
        return True
    except Exception as e:
        logger.error("Ошибка отправки уведомления пользователю %s: %s", user_id, e)
        return False


# ==============================================================================
# 4. ХЕНДЛЕРЫ АДМИН-БОТА
# ==============================================================================

async def admin_start(update: Update, context: CallbackContext):
    """Команда /start в админ-боте: показывает меню."""
    user_id = update.effective_user.id
    if user_id not in ADMIN_USER_IDS:
        await update.message.reply_text("❌ Доступ запрещен!")
        return

    keyboard = [
        [InlineKeyboardButton("Активировать премиум", callback_data="activate_premium")],
        [InlineKeyboardButton("Отключить премиум", callback_data="deactivate_premium")],
        [InlineKeyboardButton("Поиск пользователя", callback_data="find_user")],
    ]

    await update.message.reply_text(
        "🛠 Админ-панель управления премиум подписками",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def handle_admin_callback(update: Update, context: CallbackContext):
    """Обрабатывает нажатия инлайн-кнопок админ-меню."""
    query = update.callback_query
    user_id = query.from_user.id
    data = query.data

    if user_id not in ADMIN_USER_IDS:
        await query.answer("❌ Доступ запрещен!")
        return

    await query.answer()

    if data == "activate_premium":
        context.user_data["action"] = "activate"
        await query.edit_message_text(
            "Введите user_id пользователя и количество дней через пробел:\n"
            "Пример: 123456789 30"
        )
    elif data == "deactivate_premium":
        context.user_data["action"] = "deactivate"
        await query.edit_message_text(
            "Введите user_id пользователя для отключения премиума:"
        )
    elif data == "find_user":
        context.user_data["action"] = "find"
        await query.edit_message_text("Введите username или user_id пользователя:")


async def handle_admin_message(update: Update, context: CallbackContext):
    """Обрабатывает текстовый ввод после выбора действия в меню."""
    user_id = update.effective_user.id
    text = update.message.text.strip()

    if user_id not in ADMIN_USER_IDS:
        return

    action = context.user_data.get("action")

    if action == "activate":
        try:
            parts = text.split()
            if len(parts) < 2:
                raise ValueError("Недостаточно параметров")
            target_user_id = int(parts[0])
            days = int(parts[1])

            success, end_date = activate_premium(target_user_id, days)
            if success:
                notification_sent = await send_premium_notification(
                    target_user_id, days, end_date
                )
                if notification_sent:
                    await update.message.reply_text(
                        f"✅ Премиум активирован для {target_user_id} до {end_date}\n"
                        "Пользователь получил уведомление в боте!"
                    )
                else:
                    await update.message.reply_text(
                        f"✅ Премиум активирован для {target_user_id} до {end_date}\n"
                        "⚠️ Не удалось отправить уведомление пользователю"
                    )
            else:
                await update.message.reply_text("❌ Ошибка активации премиума")
        except Exception as e:
            logger.error("Ошибка активации премиума: %s", e)
            await update.message.reply_text(
                "❌ Неверный формат. Пример: 123456789 30"
            )

    elif action == "deactivate":
        try:
            target_user_id = int(text)
            success = deactivate_premium(target_user_id)
            if success:
                await update.message.reply_text(
                    f"✅ Премиум отключен для {target_user_id}"
                )
            else:
                await update.message.reply_text("❌ Ошибка отключения премиума")
        except Exception:
            await update.message.reply_text(
                "❌ Неверный формат. Введите числовой user_id"
            )

    elif action == "find_user":
        if text.isdigit():
            user_info = get_user_info(user_id=int(text))
        else:
            user_info = get_user_info(username=text.lstrip("@"))

        if user_info:
            response = (
                f"👤 Пользователь найден:\n"
                f"ID: {user_info['user_id']}\n"
                f"Username: @{user_info['username']}\n"
                f"Имя: {user_info['full_name']}\n"
            )
            if user_info["premium_end"]:
                response += f"Премиум активен до: {user_info['premium_end']}"
            else:
                response += "Премиум: не активен"
            await update.message.reply_text(response)
        else:
            await update.message.reply_text("❌ Пользователь не найден")

    # Сбрасываем состояние и возвращаем меню
    context.user_data["action"] = None
    await admin_start(update, context)


# ==============================================================================
# 5. ТОЧКА ВХОДА
# ==============================================================================

def main():
    application = Application.builder().token(ADMIN_BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", admin_start))
    application.add_handler(CallbackQueryHandler(handle_admin_callback))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_admin_message)
    )

    logger.info("Админ-бот запущен")
    application.run_polling()


if __name__ == "__main__":
    main()