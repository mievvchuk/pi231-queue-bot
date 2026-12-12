"""Poll the public Telegram preview; persist drafts before requesting approval."""
import asyncio
import datetime
import html
import json
import logging
import re
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import aiohttp
from bs4 import BeautifulSoup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from queue_bot import config
from queue_bot.services import recognition, diagnostics, replacements
from queue_bot.services.errors import BotError, UnreadableTable

log = logging.getLogger(__name__)

# Bump when recognition changes to retry unresolved drafts dated today or later.
RECOGNIZER_VERSION = 5
# One table arrives as one photo or two halves; larger albums are not tables.
MAX_TABLE_PHOTOS = 2


def format_no_replacements(date_str):
    day = datetime.date.fromisoformat(date_str).strftime("%d.%m.%Y")
    return f"У групи {html.escape(config.STUDENT_GROUP)} замін немає. 📅 {day}"


def get_state(conn, key):
    row = conn.execute('SELECT value FROM bot_state WHERE key = ?', (key,)).fetchone()
    return json.loads(row['value']) if row else None


def set_state(conn, key, value):
    conn.execute('INSERT INTO bot_state (key, value) VALUES (?, ?) '
                 'ON CONFLICT(key) DO UPDATE SET value = excluded.value',
                 (key, json.dumps(value, ensure_ascii=False)))


def parse_posts(page, channel):
    posts = []
    for node in BeautifulSoup(page, 'html.parser').select('.tgme_widget_message[data-post]'):
        post = node['data-post']
        if not re.fullmatch(re.escape(channel) + r'/\d+', post):
            continue
        photos = []
        for photo in node.select('.tgme_widget_message_photo_wrap'):
            match = re.search(r"background-image:\s*url\(['\"]?(https://[^'\")]+)", photo.get('style', ''))
            if match:
                url = html.unescape(match[1])
                host = urlparse(url).hostname or ''
                if host.endswith('.telesco.pe') or host.endswith('.telegram-cdn.org'):
                    photos.append(url)
        if photos:
            posts.append({'id': int(post.split('/')[1]), 'photos': list(dict.fromkeys(photos)),
                          'url': 'https://t.me/' + post})
    return sorted(posts, key=lambda p: p['id'])


async def read_bounded(session, url, limit):
    async with session.get(url, headers={
        'User-Agent': 'Mozilla/5.0 (compatible; PI231ScheduleBot/1.0)',
        'Referer': 'https://t.me/',
    }) as response:
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            data.extend(chunk)
            if len(data) > limit:
                raise ValueError('Вміст перевищує допустимий розмір')
        return bytes(data)


async def download_post_images(session, post, channel):
    """Retry transient CDN failures, refreshing signed URLs from the post embed."""
    current = post
    for attempt in range(3):
        try:
            images = [await read_bounded(session, url, 15 * 1024 * 1024) for url in current['photos']]
            # Do not send an HTML CDN error page to the vision model as a JPEG.
            if any(not (image.startswith(b'\xff\xd8\xff') or image.startswith(b'\x89PNG\r\n\x1a\n')
                        or (image.startswith(b'RIFF') and image[8:12] == b'WEBP')) for image in images):
                raise BotError('Telegram CDN повернув файл, який не є зображенням.')
            return images
        except (aiohttp.ClientError, asyncio.TimeoutError, BotError) as error:
            if isinstance(error, aiohttp.ClientResponseError) and error.status not in {403, 404, 408, 429, 500, 502, 503, 504}:
                raise
            if attempt == 2:
                raise BotError(f'Не вдалося завантажити фото допису №{post["id"]} з Telegram CDN '
                               f'після 3 спроб ({type(error).__name__}'
                               f'{" HTTP " + str(error.status) if isinstance(error, aiohttp.ClientResponseError) else ""}).') from error
            log.warning('Telegram photo download failed for post %s, attempt %s: %s',
                        post['id'], attempt + 1, type(error).__name__)
            await asyncio.sleep(2 * (attempt + 1))
            for source in (post['url'] + '?embed=1&mode=tme', f'https://t.me/s/{channel}'):
                try:
                    page = await read_bounded(session, source, 4 * 1024 * 1024)
                    refreshed = parse_posts(page.decode('utf-8'), channel)
                    album = next((item for item in refreshed if item['id'] == post['id']
                                  and len(item['photos']) == len(post['photos'])), None)
                    if album:
                        current = album
                        break
                except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError):
                    log.warning('Could not refresh Telegram photo URL for post %s', post['id'])


def needs_recognition_retry(conn, draft, today):
    if (not draft or draft.get('status') != 'pending' or draft.get('version', 1) >= RECOGNIZER_VERSION
            or (draft.get('date') or '') < today):
        return False
    return not replacements.get_replacements(conn, date=draft['date'], group_name=config.STUDENT_GROUP)


async def poll_once(bot, conn, session):
    channel = config.REPLACEMENTS_CHANNEL
    set_state(conn, 'channel_last_attempt', datetime.datetime.now(ZoneInfo(config.TIMEZONE)).isoformat())
    if not re.fullmatch(r'[A-Za-z0-9_]+', channel):
        raise ValueError('Invalid REPLACEMENTS_CHANNEL')
    page = await read_bounded(session, f'https://t.me/s/{channel}', 4 * 1024 * 1024)
    posts = parse_posts(page.decode('utf-8'), channel)
    if not posts:
        raise ValueError('На сторінці не знайдено доступних фото; це не означає відсутність замін')
    cursor_key = f'channel_cursor:{channel}'
    cursor = get_state(conn, cursor_key)
    # First launch imports only the latest album, never the entire visible history.
    candidates = [p for p in posts if p['id'] > cursor] if cursor is not None else posts[-1:]
    today = datetime.datetime.now(ZoneInfo(config.TIMEZONE)).date().isoformat()
    stale = set()
    for post in posts:
        old = get_state(conn, f'channel_draft:{channel}:{post["id"]}')
        if needs_recognition_retry(conn, old, today):
            stale.add(post['id'])
    # New posts first, then a retry for at most one draft/album per poll.
    candidates = candidates + [p for p in posts if p['id'] in stale and p not in candidates]
    set_state(conn, 'channel_latest_post', posts[-1]['id'])
    recognized = False
    for post in candidates:
        key = f'channel_draft:{channel}:{post["id"]}'
        draft = get_state(conn, key)
        retrying = post['id'] in stale
        if retrying and not needs_recognition_retry(conn, draft, today):
            continue
        if draft is None and len(post['photos']) > MAX_TABLE_PHOTOS:
            # A table is one or two photos; bigger albums in this channel are ads. Do not spend an AI request on them.
            draft = dict(source=post['url'], status='skipped', reason='album', notified=True)
            set_state(conn, key, draft)
        if draft is None or retrying:
            if recognized:
                break
            recognized = True
            images = await download_post_images(session, post, channel)
            try:
                result = await recognition.recognize_replacements_from_images(
                    images, config.STUDENT_GROUP, conn, allow_empty=True)
                datetime.date.fromisoformat(result['date'])
            except UnreadableTable as error:
                if retrying and not needs_recognition_retry(conn, get_state(conn, key), today):
                    continue
                # Not a table (an announcement, a blurry shot): retrying the same photo every minute would block
                # every later post forever, so hand it to the owner once and move on.
                set_state(conn, key, dict(source=post['url'], status='failed', reason=str(error)[:700],
                                          version=RECOGNIZER_VERSION, notified=True))
                await bot.send_message(config.OWNER_ID,
                                       f'⚠️ <a href="{post["url"]}">Допис №{post["id"]}</a> не вдалося розпізнати як таблицю замін.\n'
                                       f'Причина: {html.escape(str(error)[:700])}\n'
                                       'Перевірте фото вручну; бот перейшов до наступних дописів.')
                set_state(conn, cursor_key, max(post['id'], get_state(conn, cursor_key) or 0))
                continue
            if retrying and not needs_recognition_retry(conn, get_state(conn, key), today):
                continue
            draft = dict(result, source=post['url'], status='pending', version=RECOGNIZER_VERSION,
                         photo_count=len(images))
            if draft['date'] < today:
                # Caught up on an old post: its day is over, asking to announce it would only be noise.
                draft.update(status='expired', notified=True)
            set_state(conn, key, draft)
        if draft['status'] == 'pending' and not draft.get('notified'):
            text = '🔁 <b>Повторне розпізнавання</b>\n' if retrying else ''
            text += f'📷 <a href="{post["url"]}">Допис із замінами</a>\n\n'
            text += replacements.format_review(draft['date'], draft['replacements'])
            keyboard = approval_keyboard(post['id'])
            await bot.send_message(config.OWNER_ID, text, reply_markup=keyboard)
            if get_state(conn, key) == draft:
                set_state(conn, key, dict(draft, notified=True))
        set_state(conn, cursor_key, max(post['id'], get_state(conn, cursor_key) or 0))
        log.info('Channel post %s processed, status=%s, replacements=%d, photos=%s',
                 post['id'], draft['status'], len(draft.get('replacements', [])), draft.get('photo_count'))
    set_state(conn, 'channel_last_success', datetime.datetime.now(ZoneInfo(config.TIMEZONE)).isoformat())


async def watch_channel(bot, conn):
    if not config.REPLACEMENTS_CHANNEL:
        return
    async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=60)) as session:
        while True:
            try:
                if config.RECOGNITION_PROVIDER != 'disabled':
                    await poll_once(bot, conn, session)
                    set_state(conn, 'channel_last_error', None)
                    set_state(conn, 'channel_error_reason', None)
            except Exception as error:
                log.exception('Channel import failed; will retry without advancing cursor')
                reason = diagnostics.redact(str(error)) if isinstance(error, BotError) else type(error).__name__
                set_state(conn, 'channel_error_reason', reason[:700])
                if not get_state(conn, 'channel_last_error'):
                    try:
                        reason = diagnostics.redact(str(error)) if isinstance(error, BotError) else type(error).__name__
                        await bot.send_message(config.OWNER_ID, '⚠️ Не вдалося перевірити фото каналу.\n'
                                               f'Причина: {html.escape(reason[:700])}\n'
                                               'Повторю спробу автоматично. Це не означає, що замін немає.')
                        set_state(conn, 'channel_last_error', True)
                    except Exception:
                        log.exception('Could not notify owner')
            await asyncio.sleep(config.CHANNEL_POLL_SECONDS)


def approval_keyboard(post_id, *, confirmed=False):
    rows = [] if confirmed else [[
        InlineKeyboardButton(text='✅ Опублікувати', callback_data=f'ch_yes:{post_id}'),
        InlineKeyboardButton(text='Відхилити', callback_data=f'ch_no:{post_id}'),
    ]]
    rows.append([InlineKeyboardButton(text='✏️ Редагувати', callback_data=f'ch_edit:{post_id}')])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def confirmed_results(conn, date_str=None):
    if conn is None:
        return []
    records = []
    for row in conn.execute('SELECT key, value FROM bot_state WHERE key LIKE ?',
                            (f'channel_draft:{config.REPLACEMENTS_CHANNEL}:%',)).fetchall():
        draft = json.loads(row['value'])
        if draft.get('status') == 'confirmed' and (date_str is None or draft['date'] == date_str):
            records.append(dict(draft, post_id=row['key'].rsplit(':', 1)[1]))
    return sorted(records, key=lambda d: (d['date'], int(d['post_id'])), reverse=True)


def monitoring_status(conn):
    channel = config.REPLACEMENTS_CHANNEL
    if not channel:
        return 'Моніторинг каналу вимкнений: канал не задано.'
    lines = [f'📡 <b>Моніторинг каналу @{html.escape(channel)}</b>']
    if config.RECOGNITION_PROVIDER == 'disabled':
        lines.append('⏸ Розпізнавання вимкнене. Потрібно налаштувати провайдер розпізнавання.')
    if conn is None:
        return '\n'.join(lines)
    success = get_state(conn, 'channel_last_success')
    attempt = get_state(conn, 'channel_last_attempt')
    error = get_state(conn, 'channel_error_reason')
    lines.append('Остання успішна перевірка: ' + html.escape(success or 'ще не виконана'))
    if attempt:
        lines.append('Остання спроба: ' + html.escape(attempt))
    latest = get_state(conn, 'channel_latest_post')
    if latest:
        lines.append(f'Останній допис із фото: №{latest}')
    if error:
        lines.append('⚠️ Помилка: ' + html.escape(error))
    pending = [json.loads(row['value']) for row in conn.execute(
        'SELECT value FROM bot_state WHERE key LIKE ?', (f'channel_draft:{channel}:%',)).fetchall()]
    lines.append(f'Очікують підтвердження: {sum(d.get("status") == "pending" for d in pending)}')
    return '\n'.join(lines)
