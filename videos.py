# -*- coding: utf-8 -*-
"""Поисковик роликов: находит свежие вирусные Shorts на YouTube и присылает в Telegram.

Обычный запуск (так его запускает GitHub):   python videos.py
Проверка без отправки:                       python videos.py --test

Нужен бесплатный ключ YouTube Data API (секрет YOUTUBE_API_KEY).
Что искать — config/video_queries.txt, настройки — config/video_settings.txt.
Заголовки бот не придумывает: понравившийся ролик перешлите в чат с Claude.
"""
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config"
STATE_FILE = ROOT / "data" / "videos_seen.json"
API = "https://www.googleapis.com/youtube/v3/"
KEEP_DAYS = 30

DEFAULTS = {
    "мин_просмотров": "300000",
    "свежесть_часов": "48",
    "макс_длина_секунд": "90",
    "роликов_за_запуск": "8",
    "регион": "",
    "пауза": "нет",
}


def read_lines(name):
    text = (CONFIG / name).read_text(encoding="utf-8-sig")
    return [s.strip() for s in text.splitlines() if s.strip() and not s.strip().startswith("#")]


def read_settings():
    settings = dict(DEFAULTS)
    for line in read_lines("video_settings.txt"):
        if "=" in line:
            key, value = line.split("=", 1)
            settings[key.strip().lower()] = value.strip()
    return settings


def youtube(method, key, **params):
    """Запрос к YouTube Data API. Ключ в журнал не попадает."""
    query = urllib.parse.urlencode({**params, "key": key})
    try:
        with urllib.request.urlopen(API + method + "?" + query, timeout=30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            reason = json.loads(error.read())["error"]["message"]
        except (ValueError, KeyError, TypeError):
            reason = ""
        raise RuntimeError(f"YouTube ответил {error.code}: {reason}") from None


def seconds_of(duration):
    """ISO-длительность вида PT1M5S -> секунды."""
    parts = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", duration or "")
    if not parts:
        return 0
    d, h, m, s = (int(p or 0) for p in parts.groups())
    return d * 86400 + h * 3600 + m * 60 + s


def find(key, settings, queries, seen_ids):
    """Ищет по каждому запросу самые просматриваемые свежие короткие ролики."""
    since = datetime.fromtimestamp(time.time() - float(settings["свежесть_часов"]) * 3600, timezone.utc)
    found = {}
    for query in queries:
        params = {"part": "snippet", "q": query, "type": "video", "videoDuration": "short",
                  "order": "viewCount", "maxResults": 15,
                  "publishedAfter": since.strftime("%Y-%m-%dT%H:%M:%SZ")}
        if settings["регион"]:
            params["regionCode"] = settings["регион"]
        try:
            result = youtube("search", key, **params)
        except RuntimeError as error:
            print(f"  ✗ «{query}»: {error}")
            if "quota" in str(error).lower():
                break  # дневной лимит исчерпан — дальше смысла нет
            continue
        ids = [i["id"]["videoId"] for i in result.get("items", []) if i["id"].get("videoId")]
        print(f"  ✓ «{query}»: {len(ids)}")
        for video_id in ids:
            if video_id not in seen_ids:
                found.setdefault(video_id, query)
    if not found:
        return []

    videos = []
    ids = list(found)
    for start in range(0, len(ids), 50):
        details = youtube("videos", key, part="snippet,statistics,contentDetails",
                          id=",".join(ids[start:start + 50]))
        for item in details.get("items", []):
            views = int(item.get("statistics", {}).get("viewCount", 0))
            length = seconds_of(item.get("contentDetails", {}).get("duration"))
            if views < float(settings["мин_просмотров"]) or not 0 < length <= float(settings["макс_длина_секунд"]):
                continue
            published = datetime.fromisoformat(item["snippet"]["publishedAt"].replace("Z", "+00:00"))
            hours = max(1.0, (time.time() - published.timestamp()) / 3600)
            snippet = item["snippet"]
            thumbs = snippet.get("thumbnails", {})
            videos.append({
                "id": item["id"], "query": found[item["id"]],
                "title": html.unescape(snippet.get("title", "")),
                "channel": snippet.get("channelTitle", ""),
                "channel_id": snippet.get("channelId", ""),
                "views": views, "hours": hours, "length": length,
                "speed": views / hours,  # просмотров в час — главный признак вирусности
                "thumb": (thumbs.get("maxres") or thumbs.get("high") or thumbs.get("medium") or {}).get("url"),
            })
    videos.sort(key=lambda v: v["speed"], reverse=True)
    return videos


def short_number(n):
    for size, word in ((1e9, "млрд"), (1e6, "млн"), (1e3, "тыс.")):
        if n >= size:
            return f"{n / size:.1f}".rstrip("0").rstrip(".").replace(".", ",") + " " + word
    return str(int(n))


def caption(v):
    age = f"{int(v['hours'])} ч назад" if v["hours"] < 48 else f"{int(v['hours'] // 24)} дн назад"
    return "\n".join([
        f"🎬 <b>{html.escape(v['title'][:200])}</b>",
        "",
        f"👁 {short_number(v['views'])} просмотров · {age} · {v['length']} с",
        f"🔥 {short_number(v['speed'])} просмотров в час",
        f"👤 Автор: <a href=\"https://www.youtube.com/channel/{v['channel_id']}\">{html.escape(v['channel'])}</a>",
        f"🔎 Запрос: {html.escape(v['query'])}",
        "",
        f"https://www.youtube.com/shorts/{v['id']}",
    ])


def telegram(token, method, payload):
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                     data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
    for _ in range(3):
        try:
            with urllib.request.urlopen(request, timeout=30):
                time.sleep(1.1)
                return True
        except urllib.error.HTTPError as error:
            try:
                answer = json.loads(error.read())
            except ValueError:
                answer = {}
            if error.code == 429:
                time.sleep(answer.get("parameters", {}).get("retry_after", 10) + 1)
                continue
            print(f"Telegram отказал ({error.code}): {answer.get('description', '')}")
            return False
        except Exception as error:
            print(f"Не удалось связаться с Telegram: {type(error).__name__}")
            time.sleep(5)
    return False


def send(token, chat_id, v):
    text = caption(v)
    if v["thumb"] and telegram(token, "sendPhoto", {"chat_id": chat_id, "photo": v["thumb"],
                                                    "caption": text, "parse_mode": "HTML"}):
        return True
    return telegram(token, "sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML"})


def load_seen():
    if not STATE_FILE.exists():
        return {}
    try:
        seen = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    limit = time.time() - KEEP_DAYS * 86400
    return {k: ts for k, ts in seen.items() if ts > limit}


def save_seen(seen):
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(seen, indent=0), encoding="utf-8")


def main():
    test = "--test" in sys.argv
    settings = read_settings()
    if settings["пауза"].lower() in ("да", "yes", "true", "1") and not test:
        print("Поисковик роликов на паузе (config/video_settings.txt).")
        return 0
    key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not key:
        print("Не задан секрет YOUTUBE_API_KEY.")
        return 1
    if not test and not (token and chat_id):
        print("Не заданы секреты TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID.")
        return 1

    seen = load_seen()
    queries = read_lines("video_queries.txt")
    print(f"Ищу по запросам ({len(queries)}):")
    try:
        videos = find(key, settings, queries, seen)
    except RuntimeError as error:
        print(error)
        return 1
    picked = videos[:int(float(settings["роликов_за_запуск"]))]
    print(f"Подходящих роликов: {len(videos)}, отправляю: {len(picked)}")

    if test:
        for v in picked:
            print("\n" + caption(v))
        return 0
    for v in reversed(picked):  # самый вирусный окажется внизу чата
        if not send(token, chat_id, v):
            break
        seen[v["id"]] = int(time.time())
    save_seen(seen)
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    sys.exit(main())
