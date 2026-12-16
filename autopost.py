#!/usr/bin/env python3
"""
Автопостинг новых материалов ardexpert.ru из RSS в Telegram-канал.
Запускается GitHub Actions каждые 15 минут (MIRIDEA, 12.2026).

Переменные окружения:
  TG_TOKEN  — токен бота (секрет репозитория)
  TG_CHAT   — канал, например @stroitelny_expert
Состояние (что уже опубликовано) хранится в state.json в этом репозитории.
"""
import html
import json
import os
import re
import sys
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

FEEDS = [
    "https://ardexpert.ru/rss/article",
    "https://ardexpert.ru/rss/event",
]
MAX_PER_RUN = 3          # не больше постов за запуск
MAX_FAILS = 3            # после стольких неудачных попыток материал пропускается
MAX_AGE_DAYS = 30        # старше не публикуем
FEED_FAIL_ALERT = 4      # столько запусков подряд без ленты — считаем аварией
SEND_FAIL_ALERT = 3      # столько запусков подряд без единой успешной отправки — авария
# Первый запуск: всё, что опубликовано на сайте не позже этого момента, считается
# уже отправленным (последний пост старой схемы — /article/29862 от 07.12.2026)
SEED_CUTOFF = os.environ.get("SEED_CUTOFF", "2026-12-07T11:21:00+00:00")

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
UA = "Mozilla/5.0 (compatible; ardexpert-autopost/2.0)"
TOKEN = os.environ.get("TG_TOKEN", "").strip()
CHAT = os.environ.get("TG_CHAT", "@stroitelny_expert").strip()


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def tg(method, data=None, files=None):
    url = "https://api.telegram.org/bot%s/%s" % (TOKEN, method)
    if files:
        boundary = uuid.uuid4().hex
        body = b""
        for k, v in (data or {}).items():
            body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, k, v)).encode()
        for k, (name, content, ctype) in files.items():
            body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n" % (boundary, k, name, ctype)).encode()
            body += content + b"\r\n"
        body += ("--%s--\r\n" % boundary).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    else:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data or {}).encode())
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            res = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            res = json.loads(e.read().decode())
        except Exception:
            res = {"ok": False, "description": "HTTP %s" % e.code}
    except Exception as e:
        res = {"ok": False, "description": str(e)}
    if res.get("ok"):
        return True, res.get("result"), ""
    return False, None, res.get("description", "unknown error")


def cut(text, limit):
    if len(text) <= limit:
        return text
    text = text[: limit - 1]
    pos = text.rfind(" ")
    if pos > limit * 0.6:
        text = text[:pos]
    return text.rstrip(" ,.;:—-") + "…"


def clean(s):
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    s = s.replace("​", "")
    return re.sub(r"\s+", " ", s).strip()


def read_feeds():
    items, ok = {}, 0
    for url in FEEDS:
        try:
            root = ET.fromstring(fetch(url))
        except Exception as e:
            log("Лента %s недоступна: %s" % (url, e))
            continue
        ok += 1
        for it in root.iter("item"):
            link = (it.findtext("link") or "").strip()
            if not link or "erid" in link.lower():
                continue  # рекламу без маркировки в Telegram не публикуем
            guid = (it.findtext("guid") or "").strip() or link
            try:
                ts = parsedate_to_datetime(it.findtext("pubDate")).timestamp()
            except Exception:
                ts = time.time()
            enc = it.find("enclosure")
            items[guid] = {
                "guid": guid,
                "title": clean(it.findtext("title")),
                "text": clean(it.findtext("description")),
                "link": link,
                "image": enc.get("url") if enc is not None else "",
                "time": ts,
            }
    return items, ok


def caption_for(it):
    more = '\n\n<a href="%s">Читать на сайте →</a>' % html.escape(it["link"], quote=True)
    title = "<b>%s</b>" % html.escape(it["title"])
    room = 1000 - len(it["title"]) - len("Читать на сайте →") - 4
    text = ""
    if it["text"] and room > 50:
        text = "\n\n" + html.escape(cut(it["text"], room))
    return title + text + more


def publish(it):
    cap = caption_for(it)
    err = ""
    if it["image"]:
        try:
            img = fetch(it["image"], timeout=60)
            ok, _, err = tg("sendPhoto", {"chat_id": CHAT, "caption": cap, "parse_mode": "HTML"},
                            {"photo": ("cover.jpg", img, "image/jpeg")})
            if ok:
                return True, ""
        except Exception as e:
            err = "картинка не скачалась: %s" % e
        log("Фото не отправилось (%s), пробую текстом: %s" % (err, it["link"]))
    ok, _, err = tg("sendMessage", {"chat_id": CHAT, "text": cap, "parse_mode": "HTML"})
    return ok, err


def main():
    if not TOKEN:
        log("ОШИБКА: не задан секрет TG_TOKEN")
        return 1

    if "--check" in sys.argv:
        ok, me, err = tg("getMe")
        if not ok:
            log("ОШИБКА: бот недоступен — " + err)
            return 1
        ok, member, err = tg("getChatMember", {"chat_id": CHAT, "user_id": me["id"]})
        can = ok and (member["status"] == "creator" or (member["status"] == "administrator" and member.get("can_post_messages")))
        log("Бот @%s, канал %s: %s" % (me["username"], CHAT, "права есть" if can else "НЕТ прав на публикацию (" + (err or member["status"]) + ")"))
        return 0 if can else 1

    state = {"posted": {}, "fails": {}, "feed_fail_runs": 0, "send_fail_runs": 0}
    first_run = True
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            state.update(json.load(f))
        first_run = False

    items, feeds_ok = read_feeds()
    alert = False

    if feeds_ok == 0:
        state["feed_fail_runs"] += 1
        log("Ни одна лента не загрузилась (запусков подряд: %d)" % state["feed_fail_runs"])
        alert = state["feed_fail_runs"] >= FEED_FAIL_ALERT
    else:
        state["feed_fail_runs"] = 0

    if first_run and items:
        from datetime import datetime
        cutoff = datetime.fromisoformat(SEED_CUTOFF).timestamp()
        n = 0
        for g, it in items.items():
            if it["time"] <= cutoff:
                state["posted"][g] = int(time.time())
                n += 1
        log("Первый запуск: отмечено как уже опубликованные — %d (до %s)" % (n, SEED_CUTOFF))

    now = time.time()
    queue = sorted(
        (it for g, it in items.items() if g not in state["posted"] and it["time"] > now - MAX_AGE_DAYS * 86400),
        key=lambda x: x["time"],
    )
    log("В очереди новых материалов: %d" % len(queue))

    sent = failed = 0
    for it in queue:
        if sent >= MAX_PER_RUN:
            break
        ok, err = publish(it)
        if ok:
            state["posted"][it["guid"]] = int(time.time())
            state["fails"].pop(it["guid"], None)
            sent += 1
            log("Опубликовано: " + it["link"])
            time.sleep(3)
            continue
        failed += 1
        n = state["fails"].get(it["guid"], 0) + 1
        state["fails"][it["guid"]] = n
        log("ОШИБКА публикации %s (попытка %d): %s" % (it["link"], n, err))
        if n >= MAX_FAILS:
            state["posted"][it["guid"]] = int(time.time())
            state["fails"].pop(it["guid"], None)
            log("Материал пропущен после %d неудачных попыток: %s" % (n, it["link"]))
        if failed >= 2 and sent == 0:
            break  # похоже, проблема не в материале, а в связи с Telegram

    if queue and sent == 0 and failed:
        state["send_fail_runs"] += 1
        alert = alert or state["send_fail_runs"] >= SEND_FAIL_ALERT
    elif sent:
        state["send_fail_runs"] = 0

    # история за 120 дней
    for g in list(state["posted"]):
        if state["posted"][g] < now - 120 * 86400 and g not in items:
            del state["posted"][g]

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=0, sort_keys=True)

    if alert:
        log("АВАРИЯ: автопостинг не работает несколько запусков подряд")
        return 1  # GitHub пришлёт письмо владельцу репозитория о сбое
    return 0


if __name__ == "__main__":
    sys.exit(main())
