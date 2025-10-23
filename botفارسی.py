import logging
import requests
from bs4 import BeautifulSoup
from telegram.ext import ApplicationBuilder, CommandHandler
from telegram.error import TelegramError
from telegram import Update
from telegram.ext import ContextTypes
import asyncio
import re
import os
import json
import tempfile
from flask import Flask, request
import threading

# Flask app برای مدیریت دستورات
flask_app = Flask(__name__)

# تنظیم لاگینگ
logging.basicConfig(format='%(asctime)s - %(name)s - %(levelname)s - %(message)s', level=logging.INFO)
logger = logging.getLogger(__name__)

# فایل تنظیمات
CONFIG_FILE = 'config.json'
STATE_FILE = 'last_post_ids.json'
CHECK_INTERVAL = 25  # هر ۲۵ ثانیه
USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
MAX_POSTS_PER_CYCLE = 10  # حداکثر پست‌های جدید در هر چرخه

# لود کردن توکن از env
BOT_TOKEN = os.getenv('BOT_TOKEN') or None

# لود کردن تنظیمات
def load_config():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, 'r') as f:
            config = json.load(f)
            if 'channels' not in config:
                config['channels'] = []
            if 'admin_ids' not in config:
                config['admin_ids'] = []
            for channel in config['channels']:
                if 'word_replacements' not in channel:
                    channel['word_replacements'] = []
                if 'blacklist' not in channel:
                    channel['blacklist'] = []
                if 'whitelist' not in channel:
                    channel['whitelist'] = []
                if 'is_active' not in channel:
                    channel['is_active'] = True
            save_config(config)
            return config
    return {'channels': [], 'admin_ids': [], 'bot_token': BOT_TOKEN}

# ذخیره تنظیمات
def save_config(config):
    with open(CONFIG_FILE, 'w') as f:
        json.dump(config, f, indent=4)

# لود کردن آخرین ID پست‌ها
def load_last_post_ids():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, 'r') as f:
            return json.load(f)
    return {}

def save_last_post_id(source_url, post_id):
    last_post_ids = load_last_post_ids()
    last_post_ids[source_url] = post_id
    with open(STATE_FILE, 'w') as f:
        json.dump(last_post_ids, f)

async def notify_admins(application, message):
    config = load_config()
    if config['admin_ids']:
        for admin_id in config['admin_ids']:
            try:
                await application.bot.send_message(chat_id=admin_id, text=message)
            except TelegramError as e:
                logger.error(f"خطا در ارسال به ادمین {admin_id}: {str(e)}")

async def send_to_channel(application, text, photo_url, dest_channel):
    try:
        if photo_url:
            response = requests.get(photo_url, headers={'User-Agent': USER_AGENT}, timeout=15)
            response.raise_for_status()
            if len(response.content) > 5 * 1024 * 1024:  # محدود به ۵ مگابایت
                logger.warning(f"تصویر در {dest_channel} بیش از حد بزرگ است: {len(response.content)} بایت")
                if text:
                    await application.bot.send_message(chat_id=dest_channel, text=text)
                return False
            with tempfile.NamedTemporaryFile(delete=False, suffix='.jpg') as tmp_file:
                tmp_file.write(response.content)
                tmp_file_path = tmp_file.name
            with open(tmp_file_path, 'rb') as photo:
                await application.bot.send_photo(chat_id=dest_channel, photo=photo, caption=text if text else None)
            os.unlink(tmp_file_path)
        elif text:
            await application.bot.send_message(chat_id=dest_channel, text=text)
        logger.info(f"ارسال شد به {dest_channel}: {'تصویر+متن' if photo_url and text else photo_url or 'متن'}")
        await asyncio.sleep(1)  # جلوگیری از rate limit
        return True
    except Exception as e:
        error_message = f"خطا در ارسال به {dest_channel}: {str(e)}"
        logger.error(error_message)
        await notify_admins(application, error_message)
        return False

def replace_words(text, word_replacements):
    for item in word_replacements:
        word = item['word']
        replacement = item['replacement']
        text = re.sub(r'\b' + re.escape(word) + r'\b', replacement, text)
    return text

def is_blacklisted(text, blacklist):
    for word in blacklist:
        if re.search(r'\b' + re.escape(word) + r'\b', text):
            return True
    return False

def is_whitelisted(text, whitelist):
    if not whitelist:
        return True
    for word in whitelist:
        if re.search(r'\b' + re.escape(word) + r'\b', text):
            return True
    return False

def scrape_channel(source_url):
    last_post_ids = load_last_post_ids()
    last_post_id = last_post_ids.get(source_url, '0')
    config = load_config()
    
    channel_config = next((ch for ch in config['channels'] if ch['source_url'] == source_url), None)
    if not channel_config:
        logger.error(f"کانال {source_url} در تنظیمات پیدا نشد.")
        return []
    
    if not channel_config.get('is_active', True):
        logger.info(f"کپی برای کانال {source_url} غیرفعال است.")
        return []

    word_replacements = channel_config.get('word_replacements', [])
    blacklist = channel_config.get('blacklist', [])
    whitelist = channel_config.get('whitelist', [])

    try:
        headers = {'User-Agent': USER_AGENT}
        response = requests.get(source_url, headers=headers, timeout=15)
        response.raise_for_status()

        soup = BeautifulSoup(response.text, 'html.parser')
        posts = soup.find_all('div', class_='tgme_widget_message')

        if not posts:
            logger.info(f"هیچ پستی در {source_url} پیدا نشد.")
            return []

        new_posts = []
        latest_post_id = last_post_id
        for post in posts[-MAX_POSTS_PER_CYCLE:]:  # محدود به ۱۰ پست آخر
            post_data_attr = post.get('data-post', '')
            if not post_data_attr:
                continue

            post_id_match = re.search(r'/(\d+)$', post_data_attr)
            post_id = post_id_match.group(1) if post_id_match else None
            if not post_id or int(post_id) <= int(last_post_id):
                continue

            # به‌روزرسانی آخرین post_id
            if int(post_id) > int(latest_post_id):
                latest_post_id = post_id

            # استخراج متن
            text_div = post.find('div', class_='tgme_widget_message_text')
            post_text = None
            if text_div:
                raw_text = str(text_div)
                raw_text = re.sub(r'<a[^>]*>.*?</a>', '', raw_text)
                raw_text = re.sub(r'<br\s*/?>\s*<br\s*/?>', '\n\n', raw_text)
                raw_text = re.sub(r'<br\s*/?>', '\n', raw_text)
                raw_text = re.sub(r'<[^>]+>', '', raw_text)
                from html import unescape
                post_text = unescape(raw_text)
                
                # حذف حروف فارسی/عربی و اعداد
                post_text = re.sub(r'[\u0621-\u064A\u0660-\u0669\u06F0-\u06F9\u06A9\u06CC\u067E\u0686\u0698\u06AF]+', '', post_text)
                
                lines = [line.rstrip() for line in post_text.split('\n')]
                cleaned_lines = [line for line in lines if line.strip() or (lines.index(line) > 0 and lines[lines.index(line)-1].strip())]
                post_text = '\n'.join(cleaned_lines).strip()
                
                post_text = replace_words(post_text, word_replacements)

                if is_blacklisted(post_text, blacklist) or not is_whitelisted(post_text, whitelist):
                    logger.info(f"پست در {source_url} رد شد: {post_text[:50]}...")
                    continue

            # استخراج تصویر
            photo_url = None
            photo_div = post.find('a', class_='tgme_widget_message_photo_wrap')
            if photo_div:
                style = photo_div.get('style', '')
                url_match = re.search(r'url\([\'"]?(.*?)[\'"]?\)', style)
                if url_match:
                    photo_url = url_match.group(1)
                    if not photo_url.startswith('http'):
                        photo_url = 'https://t.me' + photo_url

            if post_text or photo_url:
                new_posts.append((post_id, post_text, photo_url))
                logger.info(f"پست جدید در {source_url}: ID {post_id}, متن: {post_text[:50] if post_text else 'بدون متن'}, تصویر: {'دارد' if photo_url else 'ندارد'}")

        if new_posts:
            save_last_post_id(source_url, latest_post_id)
        return new_posts  # لیست پست‌های جدید (post_id, text, photo_url)

    except requests.exceptions.RequestException as e:
        logger.error(f"خطا در درخواست HTTP برای {source_url}: {str(e)}")
        return []
    except Exception as e:
        logger.error(f"خطا در اسکرپینگ {source_url}: {str(e)}")
        return []

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("ربات فعال! چک هر ۲۵ ثانیه برای پست‌های جدید.")

async def add_source(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        args = context.args
        if len(args) < 2:
            await update.message.reply_text("لطفاً URL کانال مبدأ و مقصد را وارد کنید. مثال:\n/addsource https://t.me/s/channel @destination")
            return
        source_url = args[0]
        dest_channel = args[1]
        if not source_url.startswith('https://t.me/s/'):
            await update.message.reply_text("URL باید با https://t.me/s/ شروع شود.")
            return
        for channel in config['channels']:
            if channel['source_url'] == source_url:
                await update.message.reply_text(f"کانال {source_url} قبلاً اضافه شده.")
                return
        config['channels'].append({
            'source_url': source_url,
            'dest_channels': [dest_channel],
            'is_active': True,
            'word_replacements': [],
            'blacklist': [],
            'whitelist': []
        })
        save_config(config)
        await update.message.reply_text(f"کانال {source_url} با مقصد {dest_channel} اضافه شد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def remove_source(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        args = context.args
        if not args:
            await update.message.reply_text("لطفاً URL کانال مبدأ را وارد کنید. مثال:\n/removesource https://t.me/s/channel")
            return
        source_url = args[0]
        config['channels'] = [ch for ch in config['channels'] if ch['source_url'] != source_url]
        save_config(config)
        last_post_ids = load_last_post_ids()
        if source_url in last_post_ids:
            del last_post_ids[source_url]
            with open(STATE_FILE, 'w') as f:
                json.dump(last_post_ids, f)
        await update.message.reply_text(f"کانال {source_url} حذف شد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def add_destination(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        args = context.args
        if len(args) < 2:
            await update.message.reply_text("لطفاً URL کانال مبدأ و مقصد را وارد کنید. مثال:\n/adddestination https://t.me/s/channel @destination")
            return
        source_url = args[0]
        dest_channel = args[1]
        for channel in config['channels']:
            if channel['source_url'] == source_url:
                if dest_channel not in channel['dest_channels']:
                    channel['dest_channels'].append(dest_channel)
                    save_config(config)
                    await update.message.reply_text(f"مقصد {dest_channel} به {source_url} اضافه شد.")
                else:
                    await update.message.reply_text(f"مقصد {dest_channel} قبلاً برای {source_url} وجود دارد.")
                return
        await update.message.reply_text(f"کانال {source_url} پیدا نشد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def remove_destination(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        args = context.args
        if len(args) < 2:
            await update.message.reply_text("لطفاً URL کانال مبدأ و مقصد را وارد کنید. مثال:\n/removedestination https://t.me/s/channel @destination")
            return
        source_url = args[0]
        dest_channel = args[1]
        for channel in config['channels']:
            if channel['source_url'] == source_url:
                if dest_channel in channel['dest_channels']:
                    channel['dest_channels'].remove(dest_channel)
                    save_config(config)
                    await update.message.reply_text(f"مقصد {dest_channel} از {source_url} حذف شد.")
                    if not channel['dest_channels']:
                        config['channels'].remove(channel)
                        save_config(config)
                        await update.message.reply_text(f"کانال {source_url} به دلیل نداشتن مقصد حذف شد.")
                else:
                    await update.message.reply_text(f"مقصد {dest_channel} برای {source_url} وجود ندارد.")
                return
        await update.message.reply_text(f"کانال {source_url} پیدا نشد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def add_word(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        args = context.args
        if len(args) < 2:
            await update.message.reply_text("لطفاً URL کانال مبدأ، کلمه و (اختیاری) جایگزین را وارد کنید. مثال:\n/addword https://t.me/s/channel کلمه جایگزین")
            return
        source_url = args[0]
        word = args[1]
        replacement = args[2] if len(args) > 2 else ""
        for channel in config['channels']:
            if channel['source_url'] == source_url:
                for item in channel['word_replacements']:
                    if item['word'] == word:
                        await update.message.reply_text(f"کلمه {word} قبلاً در {source_url} وجود دارد.")
                        return
                channel['word_replacements'].append({'word': word, 'replacement': replacement})
                save_config(config)
                action = "حذف" if replacement == "" else f"جایگزینی با '{replacement}'"
                await update.message.reply_text(f"کلمه {word} برای {action} در {source_url} اضافه شد.")
                return
        await update.message.reply_text(f"کانال {source_url} پیدا نشد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def remove_word(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        args = context.args
        if len(args) < 2:
            await update.message.reply_text("لطفاً URL کانال مبدأ و کلمه را وارد کنید. مثال:\n/removeword https://t.me/s/channel کلمه")
            return
        source_url = args[0]
        word = args[1]
        for channel in config['channels']:
            if channel['source_url'] == source_url:
                channel['word_replacements'] = [item for item in channel['word_replacements'] if item['word'] != word]
                save_config(config)
                await update.message.reply_text(f"کلمه {word} از لیست جایگزینی {source_url} حذف شد.")
                return
        await update.message.reply_text(f"کانال {source_url} پیدا نشد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def add_black(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        args = context.args
        if len(args) < 2:
            await update.message.reply_text("لطفاً URL کانال مبدأ و کلمه را وارد کنید. مثال:\n/addblack https://t.me/s/channel کلمه")
            return
        source_url = args[0]
        word = args[1]
        for channel in config['channels']:
            if channel['source_url'] == source_url:
                if word not in channel['blacklist']:
                    channel['blacklist'].append(word)
                    save_config(config)
                    await update.message.reply_text(f"کلمه {word} به لیست سیاه {source_url} اضافه شد.")
                else:
                    await update.message.reply_text(f"کلمه {word} قبلاً در لیست سیاه {source_url} وجود دارد.")
                return
        await update.message.reply_text(f"کانال {source_url} پیدا نشد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def remove_black(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        args = context.args
        if len(args) < 2:
            await update.message.reply_text("لطفاً URL کانال مبدأ و کلمه را وارد کنید. مثال:\n/removeblack https://t.me/s/channel کلمه")
            return
        source_url = args[0]
        word = args[1]
        for channel in config['channels']:
            if channel['source_url'] == source_url:
                if word in channel['blacklist']:
                    channel['blacklist'].remove(word)
                    save_config(config)
                    await update.message.reply_text(f"کلمه {word} از لیست سیاه {source_url} حذف شد.")
                else:
                    await update.message.reply_text(f"کلمه {word} در لیست سیاه {source_url} وجود ندارد.")
                return
        await update.message.reply_text(f"کانال {source_url} پیدا نشد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def add_white(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        args = context.args
        if len(args) < 2:
            await update.message.reply_text("لطفاً URL کانال مبدأ و کلمه را وارد کنید. مثال:\n/addwhite https://t.me/s/channel کلمه")
            return
        source_url = args[0]
        word = args[1]
        for channel in config['channels']:
            if channel['source_url'] == source_url:
                if word not in channel['whitelist']:
                    channel['whitelist'].append(word)
                    save_config(config)
                    await update.message.reply_text(f"کلمه {word} به لیست سفید {source_url} اضافه شد.")
                else:
                    await update.message.reply_text(f"کلمه {word} قبلاً در لیست سفید {source_url} وجود دارد.")
                return
        await update.message.reply_text(f"کانال {source_url} پیدا نشد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def remove_white(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        args = context.args
        if len(args) < 2:
            await update.message.reply_text("لطفاً URL کانال مبدأ و کلمه را وارد کنید. مثال:\n/removewhite https://t.me/s/channel کلمه")
            return
        source_url = args[0]
        word = args[1]
        for channel in config['channels']:
            if channel['source_url'] == source_url:
                if word in channel['whitelist']:
                    channel['whitelist'].remove(word)
                    save_config(config)
                    await update.message.reply_text(f"کلمه {word} از لیست سفید {source_url} حذف شد.")
                else:
                    await update.message.reply_text(f"کلمه {word} در لیست سفید {source_url} وجود ندارد.")
                return
        await update.message.reply_text(f"کانال {source_url} پیدا نشد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def get_config(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        channels_info = ""
        for ch in config['channels']:
            channels_info += f"مبدأ: {ch['source_url']}\n"
            channels_info += f"  وضعیت: {'فعال' if ch.get('is_active', True) else 'غیرفعال'}\n"
            channels_info += f"  مقصد‌ها: {', '.join(ch['dest_channels'])}\n"
            channels_info += f"  کلمات برای جایگزینی/حذف:\n"
            channels_info += "\n".join(
                f"    کلمه: {item['word']}, جایگزین: {item['replacement'] or 'حذف'}"
                for item in ch['word_replacements']
            ) if ch['word_replacements'] else "    هیچ کلمه‌ای برای جایگزینی تنظیم نشده است.\n"
            channels_info += f"  لیست سیاه: {', '.join(ch['blacklist']) if ch['blacklist'] else 'خالی'}\n"
            channels_info += f"  لیست سفید: {', '.join(ch['whitelist']) if ch['whitelist'] else 'خالی'}\n"
        if not config['channels']:
            channels_info = "هیچ کانالی تنظیم نشده است."
        await update.message.reply_text(
            f"تنظیمات فعلی:\n"
            f"کانال‌ها:\n{channels_info}\n"
            f"توکن ربات: {'[مخفی]' if config['bot_token'] else 'تنظیم نشده'}\n"
            f"ادمین‌ها: {config['admin_ids'] if config['admin_ids'] else 'هیچ ادمینی تنظیم نشده'}"
        )
    else:
        await update.message.reply_text("شما اجازه مشاهده تنظیمات را ندارید.")

async def stop_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        if not config['channels']:
            await update.message.reply_text("هیچ کانالی تنظیم نشده است.")
            return
        for channel in config['channels']:
            channel['is_active'] = False
        save_config(config)
        await update.message.reply_text("کپی از همه کانال‌ها متوقف شد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def start_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        if not config['channels']:
            await update.message.reply_text("هیچ کانالی تنظیم نشده است.")
            return
        for channel in config['channels']:
            channel['is_active'] = True
        save_config(config)
        await update.message.reply_text("کپی از همه کانال‌ها شروع شد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def stop_channel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        args = context.args
        if not args:
            await update.message.reply_text("لطفاً URL کانال مبدأ را وارد کنید. مثال:\n/stop https://t.me/s/channel")
            return
        source_url = args[0]
        for channel in config['channels']:
            if channel['source_url'] == source_url:
                channel['is_active'] = False
                save_config(config)
                await update.message.reply_text(f"کپی از کانال {source_url} متوقف شد.")
                return
        await update.message.reply_text(f"کانال {source_url} پیدا نشد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def startchannel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config = load_config()
    user_id = update.effective_user.id
    if not config['admin_ids'] or user_id in config['admin_ids']:
        args = context.args
        if not args:
            await update.message.reply_text("لطفاً URL کانال مبدأ را وارد کنید. مثال:\n/startchannel https://t.me/s/channel")
            return
        source_url = args[0]
        for channel in config['channels']:
            if channel['source_url'] == source_url:
                channel['is_active'] = True
                save_config(config)
                await update.message.reply_text(f"کپی از کانال {source_url} شروع شد.")
                return
        await update.message.reply_text(f"کانال {source_url} پیدا نشد.")
    else:
        await update.message.reply_text("شما اجازه تغییر تنظیمات ندارید.")

async def check_new_posts(application):
    config = load_config()
    if not config['channels']:
        error_message = "هیچ کانال مبدأ یا مقصدی تنظیم نشده است!"
        logger.error(error_message)
        await notify_admins(application, error_message)
        return

    for channel in config['channels']:
        if not channel.get('is_active', True):
            continue
        source_url = channel['source_url']
        dest_channels = channel['dest_channels']
        for dest_channel in dest_channels[:]:
            try:
                await application.bot.get_chat(dest_channel)
            except TelegramError as e:
                error_message = f"دسترسی به کانال مقصد {dest_channel} ممکن نیست: {str(e)}"
                logger.error(error_message)
                await notify_admins(application, error_message)
                continue

        new_posts = scrape_channel(source_url)
        for post_id, text, photo_url in sorted(new_posts, key=lambda x: int(x[0])):  # مرتب‌سازی بر اساس post_id
            for dest_channel in dest_channels:
                await send_to_channel(application, text, photo_url, dest_channel)
                await asyncio.sleep(1)  # فاصله برای جلوگیری از rate limit

# Flask webhook برای دستورات
@flask_app.route('/webhook', methods=['POST'])
async def webhook():
    update = Update.de_json(request.get_json(), application.bot)
    await application.process_update(update)
    return 'OK'

async def main():
    global application
    config = load_config()
    if not config['bot_token']:
        logger.error("توکن ربات در config.json یا env پیدا نشد!")
        await notify_admins(None, "توکن ربات تنظیم نشده است!")
        return

    application = ApplicationBuilder().token(config['bot_token']).build()

    # اضافه کردن هندلرها
    application.add_handler(CommandHandler('start', start))
    application.add_handler(CommandHandler('addsource', add_source))
    application.add_handler(CommandHandler('removesource', remove_source))
    application.add_handler(CommandHandler('adddestination', add_destination))
    application.add_handler(CommandHandler('removedestination', remove_destination))
    application.add_handler(CommandHandler('addword', add_word))
    application.add_handler(CommandHandler('removeword', remove_word))
    application.add_handler(CommandHandler('addblack', add_black))
    application.add_handler(CommandHandler('removeblack', remove_black))
    application.add_handler(CommandHandler('addwhite', add_white))
    application.add_handler(CommandHandler('removewhite', remove_white))
    application.add_handler(CommandHandler('getconfig', get_config))
    application.add_handler(CommandHandler('stopall', stop_all))
    application.add_handler(CommandHandler('startall', start_all))
    application.add_handler(CommandHandler('stop', stop_channel))
    application.add_handler(CommandHandler('startchannel', startchannel))

    # تست اولیه ربات
    try:
        bot_info = await application.bot.get_me()
        logger.info(f"ربات راه‌اندازی شد: @{bot_info.username}")
        for channel in config['channels']:
            for dest_channel in channel['dest_channels']:
                try:
                    await application.bot.send_message(chat_id=dest_channel, text="تست: ربات با فرمت دقیق و خط خالی!")
                except TelegramError as e:
                    error_message = f"خطا در ارسال پیام تست به کانال مقصد {dest_channel}: {str(e)}"
                    logger.error(error_message)
                    await notify_admins(application, error_message)
    except TelegramError as e:
        logger.error(f"خطا در اتصال به تلگرام: {str(e)}")
        await notify_admins(application, f"خطا در اتصال به تلگرام: {str(e)}")
        return

    # تنظیم چک دوره‌ای
    if application.job_queue is None:
        logger.error("JobQueue در دسترس نیست! لطفاً python-telegram-bot[job-queue] را نصب کنید.")
        await notify_admins(application, "JobQueue در دسترس نیست!")
        return
    application.job_queue.run_repeating(check_new_posts, interval=CHECK_INTERVAL, first=5)

    # شروع ربات با webhook
    await application.initialize()
    await application.start()
    await application.updater.start_webhook(listen="0.0.0.0", port=8080, webhook_url=f"{request.url_root}webhook", webhook_path="/webhook")
    logger.info("ربات در Replit فعال شد!")

if __name__ == '__main__':
    # Flask را در thread جدا اجرا کنید
    def run_flask():
        flask_app.run(host='0.0.0.0', port=8080)
    
    threading.Thread(target=run_flask, daemon=True).start()
    asyncio.run(main())