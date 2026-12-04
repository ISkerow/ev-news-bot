import argparse
import asyncio
import html
import itertools
import logging
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, Router, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from aiogram.utils.token import TokenValidationError

import config
from database import Database
from parser import NewsParser

logging.basicConfig(level=logging.INFO, format="%(asctime)s - [%(levelname)s] - %(message)s")
logger = logging.getLogger("NewsBot")

# Часовой пояс для тихих часов; при опечатке в TIMEZONE не падаем, а работаем по UTC
try:
    TZ = ZoneInfo(config.TIMEZONE)
except Exception:
    logging.getLogger("NewsBot").warning(f"Неизвестный часовой пояс «{config.TIMEZONE}», используем UTC")
    TZ = ZoneInfo("UTC")


# Telegram разрешает не больше 1024 символов в подписи к фото
CAPTION_LIMIT = 1024

# Пауза между постами в демо-режиме: Telegram принимает примерно 20 сообщений
# в минуту на канал, 5 секунд дают запас и при этом показ идёт быстро
DEMO_POST_DELAY = 5

# Цена в тексте: число рядом с юанями или долларами (в любом порядке).
# Нужна именно цена, поэтому одного слова «доллар» без суммы мало.
PRICE_PATTERN = re.compile(
    r"\d[\d\s .,]*\s*(юан|юань|доллар|usd|cny|¥|\$)"
    r"|[¥$]\s*\d",
    re.IGNORECASE,
)


def mentions_price(*texts: str) -> bool:
    """Есть ли в тексте цена в юанях или долларах."""
    return any(PRICE_PATTERN.search(t or "") for t in texts)


def today_start_utc() -> str:
    """Начало сегодняшнего дня в TIMEZONE, переведённое в UTC (формат как в базе)."""
    day_start = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return day_start.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def is_quiet_now(hour: int | None = None) -> bool:
    """Сейчас тихие часы? (hour подставляется в тестах)"""
    if config.QUIET is None:
        return False
    if hour is None:
        hour = datetime.now(TZ).hour
    start, end = config.QUIET
    if start <= end:  # дневное окно, например 13-17
        return start <= hour < end
    return hour >= start or hour < end  # окно через полночь, например 23-7


# Без токена или с опечаткой в нём — понятная подсказка вместо длинной ошибки aiogram
try:
    bot = Bot(token=config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
except TokenValidationError:
    sys.exit("BOT_TOKEN не задан или в нём опечатка. Скопируйте .env.example в .env "
             "и впишите токен от @BotFather.")
dp = Dispatcher(storage=MemoryStorage())
router = Router()
db = Database(config.DB_NAME)

class QueueManager:
    def __init__(self, bot: Bot, db: Database):
        # PriorityQueue: свежие новости публикуются раньше залежавшихся
        self.queue = asyncio.PriorityQueue()
        self._counter = itertools.count()  # разрыв ничьей, чтобы не сравнивать dict'ы
        self.pending = set()   # URL уже в очереди — повторно не кладём
        self.skipped = set()   # URL, отброшенные как дубль истории
        self.bot = bot
        self.db = db
        self.paused = False
        self._quiet_logged = False
        self._limit_logged = False

    def put_news(self, item: dict) -> bool:
        """Кладёт новость в очередь. Порядок: сначала приоритетный источник,
        внутри — свежие вперёд. False — уже там или отброшена."""
        url = item['url']
        if url in self.pending or url in self.skipped:
            return False
        published = item.get('published') or datetime.now(timezone.utc)
        # 0 — приоритетный источник, 1 — остальные: меньшее число берётся первым
        rank = 0 if item.get('source') == config.PRIORITY_SOURCE else 1
        self.pending.add(url)
        self.queue.put_nowait((rank, -published.timestamp(), next(self._counter), item))
        return True

    def _mark_skipped(self, url: str):
        """Помним отброшенные URL, чтобы не тащить их из лент снова.
        Множество не растим бесконечно — старые записи уже не встретятся в лентах."""
        if len(self.skipped) >= 1000:
            self.skipped.clear()
        self.skipped.add(url)

    async def _is_interesting(self, item: dict) -> bool:
        """Нужна ли новость покупателю машины. Если ИИ недоступен — публикуем:
        лучше лишний пост, чем пустой канал."""
        verdict = await NewsParser.is_interesting_for_buyer(
            item['title_en'], item.get('summary_en', '')
        )
        if verdict is False:
            self._mark_skipped(item['url'])
            logger.info(f"Пропуск, не интересно покупателю: «{item['title_en'][:60]}»")
            return False
        return True

    async def _is_duplicate_story(self, item: dict) -> bool:
        """Та же история уже выходила с другого сайта? Сравниваем заголовки за
        config.DEDUP_WINDOW_HOURS (по умолчанию 5 суток).
        Лексика даёт кандидатов, финальное решение — за ИИ (если подключён):
        'BYD starts production' и 'BYD halts production' по словам почти одинаковы."""
        since_dt = datetime.now(timezone.utc) - timedelta(hours=config.DEDUP_WINDOW_HOURS)
        since = since_dt.strftime('%Y-%m-%d %H:%M:%S')
        for title in await self.db.get_recent_titles(since):
            score = NewsParser.title_similarity(item['title_en'], title)
            if score < config.SIMILARITY_CANDIDATE:
                continue  # даже отдалённо не похоже — ИИ не тревожим

            verdict = await NewsParser.is_same_story(item['title_en'], title)
            if verdict is None:  # ИИ недоступен — решаем по лексическому порогу
                verdict = score >= config.SIMILARITY_THRESHOLD
                how = f"схожесть {score:.2f}"
            else:
                how = f"ИИ, схожесть {score:.2f}"

            if verdict:
                self._mark_skipped(item['url'])
                logger.info(
                    f"Пропуск дубля истории ({how}): "
                    f"«{item['title_en'][:60]}» ≈ «{title[:60]}»"
                )
                return True
        return False

    @staticmethod
    def _build_keyboard(title_ru: str):
        """Кнопки заявки под постом, в один ряд: WhatsApp и Telegram.
        Оба текста заявки одинаковые, с подставленным заголовком новости.
        Ничего не настроено — пробуем MANAGER_URL, иначе пост уйдёт без кнопок."""
        message = quote(config.WHATSAPP_MESSAGE.replace("{title}", title_ru))
        row = []
        if config.WHATSAPP_PHONE:
            # В номере оставляем только цифры: wa.me не принимает плюсы, пробелы и скобки
            phone = ''.join(c for c in config.WHATSAPP_PHONE if c.isdigit())
            row.append(InlineKeyboardButton(
                text=config.BUTTON_TEXT, url=f"https://wa.me/{phone}?text={message}"
            ))
        if config.TELEGRAM_USERNAME:
            nick = config.TELEGRAM_USERNAME.lstrip("@").strip()
            row.append(InlineKeyboardButton(
                text=config.TELEGRAM_BUTTON_TEXT, url=f"https://t.me/{nick}?text={message}"
            ))
        if not row and config.MANAGER_URL:
            row.append(InlineKeyboardButton(text=config.BUTTON_TEXT, url=config.MANAGER_URL))
        return InlineKeyboardMarkup(inline_keyboard=[row]) if row else None

    def _build_text(self, item: dict, title_ru: str, summary_ru: str, limit: int | None = None) -> str:
        """Собирает текст поста. limit — максимум символов (подпись к фото ограничена
        1024). Если не влезаем, сокращаем описание: заголовок и ссылку режем в последнюю
        очередь, они важнее."""
        source = item.get('source', '')
        footer_parts = []
        if source:
            footer_parts.append(f"📰 {source}")
        if item.get('published'):
            mins = int((datetime.now(timezone.utc) - item['published']).total_seconds() // 60)
            footer_parts.append(f"{mins} мин назад" if mins < 60 else f"{mins // 60} ч назад")
        # Адрес экранируем вместе с кавычками: ' или & в ссылке иначе ломают разметку
        footer_parts.append(f"<a href='{html.escape(item['url'], quote=True)}'>Читать оригинал</a>")
        source_tag = ''.join(c for c in source if c.isalnum())

        # Экранируем < > & — иначе Telegram отклонит HTML-разметку
        def assemble(summary: str) -> str:
            parts = [f"<b>{html.escape(title_ru, quote=False)}</b>"]
            if summary:
                parts.append(html.escape(summary, quote=False))
            # Цены в новостях китайские — помечаем, чтобы их не приняли за местные
            if config.PRICE_NOTE and mentions_price(title_ru, summary):
                parts.append(html.escape(config.PRICE_NOTE, quote=False))
            parts.append(" · ".join(footer_parts))
            parts.append("#EV #AutoNews" + (f" #{source_tag}" if source_tag else ""))
            # Призыв идёт последним — прямо над кнопкой заявки
            if config.CTA_TEXT:
                parts.append(html.escape(config.CTA_TEXT, quote=False))
            return "\n\n".join(parts)

        text = assemble(summary_ru)
        if limit and len(text) > limit and summary_ru:
            keep = len(summary_ru) - (len(text) - limit) - 1
            shortened = summary_ru[:keep].rsplit(" ", 1)[0] + "…" if keep > 40 else ""
            text = assemble(shortened)
        return text

    async def _send_post(self, item: dict, text: str, kb, chat_id=None):
        """С обложкой — фото-пост, иначе текстовый. Флуд-лимит пробрасываем наверх.
        chat_id задаётся для предпросмотра — тогда пост уходит админу, а не в канал."""
        chat_id = chat_id or config.CHANNEL_ID
        if item.get('image'):
            try:
                msg = await self.bot.send_photo(
                    chat_id=chat_id,
                    photo=item['image'],
                    caption=text,
                    reply_markup=kb
                )
                logger.info("Пост опубликован с фото")
                return msg
            except TelegramRetryAfter:
                raise
            except Exception as e:
                logger.warning(f"Фото не отправилось ({e}), публикуем текстом")
        return await self.bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=kb,
            disable_web_page_preview=False
        )

    async def render(self, item: dict):
        """Готовит пост (картинка, текст, кнопки), ничего не отправляя."""
        if not item.get('image'):
            item['image'] = await NewsParser.fetch_og_image(item['url'])
        rewritten = await NewsParser.rewrite_with_ai(item['title_en'], item.get('summary_en', ''))
        if rewritten:
            title_ru, summary_ru = rewritten['title'], rewritten['summary']
        else:
            title_ru = await asyncio.to_thread(NewsParser.translate_title, item['title_en'])
            summary_ru = ""
            if item.get('summary_en'):
                summary_ru = await asyncio.to_thread(NewsParser.translate_title, item['summary_en'])
        text = self._build_text(
            item, title_ru, summary_ru,
            limit=CAPTION_LIMIT if item.get('image') else None,
        )
        return title_ru, text, self._build_keyboard(title_ru)

    async def publish(self, item: dict):
        """Готовит и публикует одну новость: картинка, текст, кнопка, отправка, запись в базу.
        Используется и обычным расписанием, и демо-режимом."""
        title_ru, text, kb = await self.render(item)

        # Флуд-лимит: Telegram сам называет паузу — ждём и повторяем один раз
        try:
            msg = await self._send_post(item, text, kb)
        except TelegramRetryAfter as e:
            logger.warning(f"Флуд-лимит Telegram: ждём {e.retry_after} сек и повторяем")
            await asyncio.sleep(e.retry_after + 1)
            msg = await self._send_post(item, text, kb)

        await self.db.add_news(item['url'], title_ru, msg.message_id, item['title_en'])
        logger.info(f"✅ Опубликовано: {title_ru}")

    async def worker(self):
        """Разгребает очередь по одной новости с жестким интервалом."""
        while True:
            if self.paused:
                await asyncio.sleep(5)
                continue
            if is_quiet_now():
                if not self._quiet_logged:
                    logger.info(f"🌙 Тихие часы ({config.QUIET_HOURS}) — новости копятся в очереди")
                    self._quiet_logged = True
                await asyncio.sleep(60)
                continue
            self._quiet_logged = False
            if config.MAX_POSTS_PER_DAY > 0:
                stats = await self.db.get_stats(today_start_utc())
                if stats['today'] >= config.MAX_POSTS_PER_DAY:
                    if not self._limit_logged:
                        logger.info(
                            f"Дневной лимит ({config.MAX_POSTS_PER_DAY} постов) исчерпан — ждём завтра"
                        )
                        self._limit_logged = True
                    await asyncio.sleep(600)
                    continue
                self._limit_logged = False
            _, _, _, item = await self.queue.get()
            attempted = False  # была ли реальная отправка (дубликаты не тормозят очередь)
            try:
                # Пока новость ждала в очереди, она могла протухнуть
                if NewsParser.is_too_old(item.get('published'), config.QUEUE_GRACE_HOURS):
                    logger.warning(
                        f"Пропуск устаревшей новости (ждала в очереди дольше "
                        f"{config.MAX_NEWS_AGE_HOURS}+{config.QUEUE_GRACE_HOURS} ч): "
                        f"{item['title_en'][:70]}"
                    )
                elif await self.db.url_exists(item['url']):
                    pass  # уже публиковали — проверяем до обращений к ИИ, так дешевле
                elif await self._is_duplicate_story(item) or not await self._is_interesting(item):
                    pass  # лог внутри; URL добавлен в skipped
                else:
                    attempted = True
                    await self.publish(item)
            except Exception as e:
                logger.error(f"Ошибка публикации: {e}")
            finally:
                self.pending.discard(item['url'])
                self.queue.task_done()
                # Интервал держим после каждой попытки отправки (успех или ошибка),
                # а пропущенные дубликаты очередь не тормозят
                if attempted:
                    await asyncio.sleep(config.POST_DELAY)

queue_manager = QueueManager(bot, db)

@router.message(Command("start"))
async def cmd_start(message: types.Message):
    await message.answer("🤖 Бот запущен. Система автоматизации активна.")

@router.message(Command("stats"))
async def cmd_stats(message: types.Message):
    if message.from_user.id != config.ADMIN_ID:
        return
    stats = await db.get_stats(today_start_utc())
    keywords = await db.get_keywords()
    if queue_manager.paused:
        status = "⏸ на паузе"
    elif is_quiet_now():
        status = f"🌙 тихие часы ({config.QUIET_HOURS})"
    else:
        status = "▶️ активна"
    await message.answer(
        f"📊 <b>Статистика</b>\n\n"
        f"Всего опубликовано: {stats['total']}\n"
        f"Сегодня: {stats['today']}"
        + (f" из {config.MAX_POSTS_PER_DAY}" if config.MAX_POSTS_PER_DAY else "") + "\n"
        f"В очереди: {queue_manager.queue.qsize()}\n"
        f"Ключевых слов: {len(keywords)}\n"
        f"Публикация: {status}"
    )

@router.message(Command("keywords"))
async def cmd_keywords(message: types.Message):
    if message.from_user.id != config.ADMIN_ID:
        return
    keywords = await db.get_keywords()
    if not keywords:
        return await message.answer("Список ключевых слов пуст.")
    await message.answer("🔑 Ключевые слова:\n" + ", ".join(keywords))

@router.message(Command("add_kw"))
async def cmd_add_kw(message: types.Message, command: CommandObject):
    if message.from_user.id != config.ADMIN_ID:
        return
    if not command.args:
        return await message.answer("Использование: /add_kw слово или фраза")
    word = command.args.lower().strip()
    if await db.add_keyword(word):
        await message.answer(f"✅ Добавлено: «{word}»")
    else:
        await message.answer(f"«{word}» уже в списке.")

@router.message(Command("del_kw"))
async def cmd_del_kw(message: types.Message, command: CommandObject):
    if message.from_user.id != config.ADMIN_ID:
        return
    if not command.args:
        return await message.answer("Использование: /del_kw слово")
    word = command.args.lower().strip()
    if await db.remove_keyword(word):
        await message.answer(f"🗑 Удалено: «{word}»")
    else:
        await message.answer(f"«{word}» нет в списке.")

@router.message(Command("brands"))
async def cmd_brands(message: types.Message):
    if message.from_user.id != config.ADMIN_ID:
        return
    brands = await db.get_brands()
    if not brands:
        return await message.answer("Список марок пуст — публикуются все EV-новости.")
    lines = [f"{i}. {html.escape(b)}" for i, b in enumerate(brands, 1)]
    await message.answer("🚘 Марки в фильтре:\n" + "\n".join(lines))

@router.message(Command("add_brand"))
async def cmd_add_brand(message: types.Message, command: CommandObject):
    if message.from_user.id != config.ADMIN_ID:
        return
    if not command.args:
        return await message.answer("Использование: /add_brand Leapmotor")
    name = command.args.strip()
    if await db.add_brand(name):
        await message.answer(f"✅ Марка добавлена: «{html.escape(name)}»")
    else:
        await message.answer(f"«{html.escape(name)}» уже в списке.")

@router.message(Command("del_brand"))
async def cmd_del_brand(message: types.Message, command: CommandObject):
    if message.from_user.id != config.ADMIN_ID:
        return
    arg = (command.args or "").strip()
    if not arg:
        return await message.answer("Использование: /del_brand номер из /brands (или название)")
    if arg.isdigit():
        brands = await db.get_brands()
        idx = int(arg)
        if not 1 <= idx <= len(brands):
            return await message.answer("Нет марки с таким номером — сверьтесь со /brands.")
        arg = brands[idx - 1]
    if await db.remove_brand(arg):
        await message.answer(f"🗑 Марка удалена: «{html.escape(arg)}»")
    else:
        await message.answer("Такой марки нет в списке.")

@router.message(Command("sources"))
async def cmd_sources(message: types.Message):
    if message.from_user.id != config.ADMIN_ID:
        return
    sources = await db.get_sources()
    if not sources:
        return await message.answer("Список источников пуст.")
    lines = [f"{i}. {html.escape(u)}" for i, u in enumerate(sources, 1)]
    await message.answer("📰 Источники:\n" + "\n".join(lines), disable_web_page_preview=True)

@router.message(Command("add_source"))
async def cmd_add_source(message: types.Message, command: CommandObject):
    if message.from_user.id != config.ADMIN_ID:
        return
    if not command.args:
        return await message.answer("Использование: /add_source https://site.com/feed/")
    url = command.args.strip()
    if not url.startswith("http"):
        url = "https://" + url
    entries = await NewsParser.check_feed(url)
    if entries is None:
        return await message.answer(
            "⚠️ По этой ссылке не нашлась рабочая RSS-лента — источник не добавлен.\n"
            "Проверьте адрес: обычно лента живёт на /feed/ или /rss/."
        )
    if await db.add_source(url):
        await message.answer(f"✅ Источник добавлен и проверен: лента отдаёт {entries} записей.")
    else:
        await message.answer("Этот источник уже в списке.")

@router.message(Command("del_source"))
async def cmd_del_source(message: types.Message, command: CommandObject):
    if message.from_user.id != config.ADMIN_ID:
        return
    arg = (command.args or "").strip()
    if not arg:
        return await message.answer("Использование: /del_source номер из /sources (или URL целиком)")
    if arg.isdigit():
        sources = await db.get_sources()
        idx = int(arg)
        if not 1 <= idx <= len(sources):
            return await message.answer("Нет источника с таким номером — сверьтесь со /sources.")
        arg = sources[idx - 1]
    if await db.remove_source(arg):
        await message.answer(f"🗑 Источник удалён: {html.escape(arg)}", disable_web_page_preview=True)
    else:
        await message.answer("Такого источника нет в списке.")

@router.message(Command("pause"))
async def cmd_pause(message: types.Message):
    if message.from_user.id != config.ADMIN_ID:
        return
    queue_manager.paused = True
    await message.answer("⏸ Публикация приостановлена. Новости копятся в очереди.")

@router.message(Command("resume"))
async def cmd_resume(message: types.Message):
    if message.from_user.id != config.ADMIN_ID:
        return
    queue_manager.paused = False
    await message.answer("▶️ Публикация возобновлена.")

@router.message(Command("preview"))
async def cmd_preview(message: types.Message):
    """Присылает готовый пост сюда, в личку, ничего не публикуя в канал."""
    if message.from_user.id != config.ADMIN_ID:
        return
    await message.answer("Готовлю пост…")
    try:
        news = await NewsParser.fetch_rss(
            await db.get_keywords(), await db.get_sources(), await db.get_brands()
        )
        for item in news:
            if await db.url_exists(item['url']):
                continue
            _, text, kb = await queue_manager.render(item)
            await queue_manager._send_post(item, text, kb, chat_id=message.chat.id)
            return await message.answer(
                "👆 Так пост выйдет в канал. В канал он не отправлен."
            )
    except Exception as e:
        # Сбой сети, лимит Telegram и т. п. — админ должен узнать, а не ждать ответа
        logger.error(f"/preview не сработал: {e}")
        return await message.answer(f"⚠️ Не удалось подготовить пост: {html.escape(str(e))[:200]}")
    await message.answer("Новых подходящих новостей сейчас нет.")

@router.message(Command("last"))
async def cmd_last(message: types.Message):
    if message.from_user.id != config.ADMIN_ID:
        return
    posts = await db.get_recent_posts(5)
    if not posts:
        return await message.answer("В канале пока нет постов.")
    lines = [f"{i}. {html.escape(p['title'] or '(без заголовка)')[:70]}"
             for i, p in enumerate(posts, 1)]
    await message.answer(
        "🗂 Последние посты:\n" + "\n".join(lines) +
        "\n\nУдалить: /del номер"
    )

@router.message(Command("del"))
async def cmd_del(message: types.Message, command: CommandObject):
    if message.from_user.id != config.ADMIN_ID:
        return
    arg = (command.args or "").strip()
    if not arg.isdigit():
        return await message.answer("Использование: /del номер из /last")
    posts = await db.get_recent_posts(5)
    idx = int(arg)
    if not 1 <= idx <= len(posts):
        return await message.answer("Нет поста с таким номером — сверьтесь со /last.")
    post = posts[idx - 1]
    try:
        await bot.delete_message(chat_id=config.CHANNEL_ID, message_id=post['message_id'])
    except Exception as e:
        # Пост мог быть удалён вручную или устареть — из базы убираем в любом случае
        logger.warning(f"Сообщение {post['message_id']} не удалилось из канала: {e}")
    await db.delete_post_from_db(post['url'])
    await message.answer(f"🗑 Удалено: {html.escape(post['title'] or '')[:70]}")

@router.message(Command("delete_last"))
async def cmd_delete_last(message: types.Message):
    # Постороннему не отвечаем вовсе: молчание не подсказывает, что команда есть
    if message.from_user.id != config.ADMIN_ID:
        return

    last_post = await db.get_last_post()
    if not last_post:
        return await message.answer("В базе нет отправленных постов.")

    try:
        await bot.delete_message(chat_id=config.CHANNEL_ID, message_id=last_post["message_id"])
        await db.delete_post_from_db(last_post["url"])
        await message.answer(f"🗑 Успешно удалено:\n{last_post['title']}")
    except Exception as e:
        await message.answer(f"⚠️ Ошибка при удалении: {e}")

async def scheduled_parser():
    while True:
        logger.info("🔍 Запуск парсинга RSS...")
        news = await NewsParser.fetch_rss(
            await db.get_keywords(), await db.get_sources(), await db.get_brands()
        )
        added = 0
        for item in news:
            if not await db.url_exists(item['url']) and queue_manager.put_news(item):
                added += 1
        logger.info(f"✅ Найдено новых целевых новостей: {added}")
        await asyncio.sleep(1800)

# Меню, которое Telegram показывает по «/». Порядок — от частого к редкому.
ADMIN_COMMANDS = [
    BotCommand(command="stats", description="Статистика: посты, очередь, статус"),
    BotCommand(command="preview", description="Показать следующий пост, не публикуя"),
    BotCommand(command="last", description="Последние 5 постов"),
    BotCommand(command="del", description="Удалить пост по номеру из /last"),
    BotCommand(command="brands", description="Марки в фильтре"),
    BotCommand(command="add_brand", description="Добавить марку"),
    BotCommand(command="del_brand", description="Убрать марку"),
    BotCommand(command="keywords", description="Ключевые слова"),
    BotCommand(command="add_kw", description="Добавить ключевое слово"),
    BotCommand(command="del_kw", description="Убрать ключевое слово"),
    BotCommand(command="sources", description="RSS-источники"),
    BotCommand(command="add_source", description="Добавить источник"),
    BotCommand(command="del_source", description="Убрать источник"),
    BotCommand(command="pause", description="Приостановить публикацию"),
    BotCommand(command="resume", description="Возобновить публикацию"),
    BotCommand(command="delete_last", description="Удалить последний пост"),
    BotCommand(command="start", description="Проверить, что бот работает"),
]


async def setup_commands():
    """Меню по «/» показываем только админу: подписчикам канала список команд
    управления видеть незачем. Остальным меню очищаем — вдруг раньше его
    настраивали через BotFather глобально."""
    if not config.ADMIN_ID:
        logger.warning("ADMIN_ID не задан — меню команд не настроено")
        return
    try:
        await bot.set_my_commands([], scope=BotCommandScopeDefault())
        await bot.set_my_commands(
            ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=config.ADMIN_ID)
        )
        logger.info(f"Меню из {len(ADMIN_COMMANDS)} команд настроено для админа")
    except Exception as e:
        # Не критично: команды работают и без меню
        logger.warning(f"Не удалось настроить меню команд: {e}")


async def prepare_db():
    """Готовит базу: таблицы и стартовые списки слов и источников."""
    # Печатаем путь к базе: если переменные заданы неверно, база молча уедет
    # в файл внутри контейнера и дедупликация будет теряться при каждом деплое
    logger.info(f"База данных: {config.DB_NAME}")
    await db.init_db()
    # Переносим стартовые списки в базу: источники — только при первом запуске,
    # ключевые слова — досеваем, чтобы пополнение keywords.json доезжало до базы
    added = await db.add_missing_keywords(NewsParser.load_keywords())
    if added:
        logger.info(f"Добавлены ключевые слова из keywords.json: {', '.join(added)}")
    await db.seed_sources(config.RSS_URLS)
    await db.seed_brands(config.KZ_BRANDS)


async def run_demo(count: int):
    """Демо-режим: публикует несколько свежих новостей подряд и завершается.
    Расписание, тихие часы и дневной лимит не действуют — это ручной показ."""
    await prepare_db()
    logger.info(f"🎬 Демо-режим: публикуем {count} свежих новостей в канал {config.CHANNEL_ID}")
    news = await NewsParser.fetch_rss(
        await db.get_keywords(), await db.get_sources(), await db.get_brands()
    )

    published = 0
    held_back = []  # отсеянные фильтром интереса — запас на случай нехватки

    async def send(item) -> bool:
        nonlocal published
        try:
            await queue_manager.publish(item)
        except Exception as e:
            logger.error(f"Не удалось опубликовать «{item['title_en'][:60]}»: {e}")
            return False
        published += 1
        if published < count:
            # Короткая пауза между постами, чтобы не словить флуд-лимит Telegram
            await asyncio.sleep(DEMO_POST_DELAY)
        return True

    for item in news:
        if published >= count:
            break
        if await db.url_exists(item['url']):
            continue  # уже публиковали раньше
        if await queue_manager._is_duplicate_story(item):
            continue  # та же история с другого сайта
        if not await queue_manager._is_interesting(item):
            held_back.append(item)  # не про выбор машины, но пусть будет в запасе
            continue
        await send(item)

    # Запасной набор: в дни отчётов все новости оказываются «не про выбор машины».
    # По умолчанию выключен — включается через DEMO_FALLBACK=true.
    if config.DEMO_FALLBACK and published < count and held_back:
        to_add = min(count - published, len(held_back))
        logger.info(f"Подходящих новостей мало — добираем {to_add} из отсеянных")
        for item in held_back:
            if published >= count:
                break
            queue_manager.skipped.discard(item['url'])
            await send(item)

    if published < count:
        logger.warning(
            f"Свежих новостей хватило только на {published} из {count}. "
            "Попробуйте позже или расширьте список марок в config.KZ_BRANDS."
        )
    logger.info(f"🎬 Демо завершено: опубликовано {published} постов")
    await bot.session.close()


async def main():
    await prepare_db()
    dp.include_router(router)

    # Ссылки на задачи держим в переменных: без них сборщик мусора вправе
    # уничтожить задачу прямо посреди работы, и бот молча перестанет
    # публиковать или опрашивать ленты
    background_tasks = {
        asyncio.create_task(queue_manager.worker()),
        asyncio.create_task(scheduled_parser()),
    }
    for task in background_tasks:
        task.add_done_callback(background_tasks.discard)

    await bot.delete_webhook(drop_pending_updates=True)
    await setup_commands()
    logger.info("🚀 Бот успешно запущен!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="EV News Bot")
    parser.add_argument(
        "--demo", nargs="?", type=int, const=3, metavar="N",
        help="опубликовать N свежих новостей сразу и выйти (по умолчанию 3)",
    )
    args = parser.parse_args()
    try:
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        asyncio.run(run_demo(args.demo) if args.demo else main())
    except KeyboardInterrupt:
        logger.info("Бот остановлен.")
