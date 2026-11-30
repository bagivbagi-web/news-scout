# -*- coding: utf-8 -*-
"""Бот-разведчик: присылает в Telegram новости, интересные аудитории паблика.

Обычный запуск (так его запускает GitHub):   python bot.py
Проверка без отправки и без токена:          python bot.py --test

Нужен только Python, ничего устанавливать не надо.
Настройки лежат в папке config — менять сам код не нужно.

Как отбираются новости: за каждое слово из списка новость получает баллы.
Набрала меньше порога — не приходит. Первыми идут самые «тяжёлые».
"""
import concurrent.futures
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import ai

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config"
STATE_FILE = ROOT / "data" / "seen.json"
USER_AGENT = "Mozilla/5.0 (compatible; NewsScoutBot/1.0)"
KEEP_DAYS = 7              # сколько дней помнить отправленные ссылки
FIRST_RUN_LIMIT = 5        # сколько новостей прислать при самом первом запуске
LOCAL, WORLD = "местные", "мировые"
KEYWORD_FILES = {LOCAL: "keywords.txt", WORLD: "keywords_world.txt"}

DEFAULTS = {
    "лимит_местных": "6",
    "лимит_мировых": "2",
    "мировых_в_день": "5",
    "порог_местных": "3",
    "порог_мировых": "4",
    "свежесть_часов": "8",
    "язык_перевода": "ru",
    "похожесть": "0.3",
    "пауза": "нет",
    "ии": "нет",
}


# ---------------------------------------------------------------- настройки

def read_lines(name):
    """Строки из файла настроек без пустых строк и комментариев (#)."""
    text = (CONFIG / name).read_text(encoding="utf-8-sig")
    return [s.strip() for s in text.splitlines() if s.strip() and not s.strip().startswith("#")]


def read_settings():
    settings = dict(DEFAULTS)
    for line in read_lines("settings.txt"):
        if "=" in line:
            key, value = line.split("=", 1)
            settings[key.strip().lower()] = value.strip()
    return settings


def number(settings, key):
    try:
        return float(settings[key].replace(",", "."))
    except ValueError:
        print(f"В settings.txt непонятное значение «{key}», беру {DEFAULTS[key]}")
        return float(DEFAULTS[key])


def read_sources():
    sources = []
    for line in read_lines("sources.txt"):
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 3 or parts[1].lower() not in ("rss", "telegram"):
            print(f"Пропускаю непонятную строку в sources.txt: {line}")
            continue
        flags = [p.lower() for p in parts[3:]]
        sources.append({
            "name": parts[0],
            "type": parts[1].lower(),
            "address": parts[2],
            "group": LOCAL if LOCAL in flags else WORLD,
            "filter": "без фильтра" not in flags,
        })
    return sources


def normalize(text):
    """Приводит узбекский текст к одному написанию: апострофы и новая латиница."""
    text = re.sub("[ʻʼ‘’`´]", "'", text)
    for new, old in (("ö", "o'"), ("Ö", "O'"), ("ğ", "g'"), ("Ğ", "G'"),
                     ("ş", "sh"), ("Ş", "Sh"), ("ç", "ch"), ("Ç", "Ch")):
        text = text.replace(new, old)
    return text.replace("ё", "е").replace("Ё", "Е")


def make_pattern(words):
    """Один шаблон поиска из списка слов. Звёздочка в конце = любое окончание."""
    parts = []
    for word in map(normalize, words):
        if word.endswith("*"):
            parts.append(re.escape(word[:-1]) + r"\w*")
        else:
            parts.append(re.escape(word) + r"(?:s|es)?")
    if not parts:
        return None
    return re.compile(r"(?<!\w)(?:" + "|".join(parts) + r")(?!\w)", re.IGNORECASE)


def read_weighted(name):
    """Список слов с баллами: строка [5] означает «слова ниже стоят 5 баллов»."""
    groups, weight = {}, 3
    for line in read_lines(name):
        header = re.fullmatch(r"\[\D*(\d+)\D*\]", line)
        if header:
            weight = int(header.group(1))
        else:
            groups.setdefault(weight, []).append(line)
    return [(w, make_pattern(words)) for w, words in groups.items()]


def score(text, weighted):
    """Сумма баллов за разные слова из списка, найденные в тексте."""
    text = normalize(text)
    return sum(weight * len({m.lower()[:5] for m in pattern.findall(text)})
               for weight, pattern in weighted)


# ---------------------------------------------------------------- сбор новостей

def download(url):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read(5_000_000)


def clean(text):
    """Убирает HTML-теги, спецсимволы и лишние пробелы."""
    text = re.sub(r"<[^>]+>", " ", html.unescape(text or ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def parse_date(text):
    if not text:
        return None
    text = text.strip()
    for parse in (parsedate_to_datetime,
                  lambda t: datetime.fromisoformat(t.replace("Z", "+00:00"))):
        try:
            date = parse(text)
        except (ValueError, TypeError, IndexError):
            continue
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.timestamp()
    return None


def read_rss(source):
    root = ET.fromstring(download(source["address"]).lstrip())
    items = []
    for entry in root.iter():
        if entry.tag.split("}")[-1] not in ("item", "entry"):
            continue
        fields, link = {}, ""
        for child in entry:
            tag = child.tag.split("}")[-1]
            if tag == "link":
                href = child.get("href")
                if href and child.get("rel", "alternate") == "alternate":
                    link = href
                elif not href and child.text:
                    link = child.text.strip()
            else:
                fields.setdefault(tag, child.text or "")
        title = clean(fields.get("title"))
        if "news.google.com" in source["address"]:
            title = title.rsplit(" - ", 1)[0].strip()  # убираем «- Reuters» в конце
        if len(title) < 15 or not link.startswith(("http://", "https://")):
            continue
        date = parse_date(fields.get("pubDate") or fields.get("published")
                          or fields.get("updated") or fields.get("date"))
        items.append({"title": title, "text": title, "link": link, "date": date})
    return items


def read_telegram(source):
    channel = source["address"].lstrip("@").rstrip("/").split("/")[-1]
    page = download(f"https://t.me/s/{urllib.parse.quote(channel)}").decode("utf-8", "replace")
    items = []
    for block in page.split('data-post="')[1:]:
        post = block.split('"', 1)[0]
        body = re.search(r'<div class="tgme_widget_message_text js-message_text"[^>]*>(.*?)</div>',
                         block, re.DOTALL)
        if not body:
            continue
        text = re.sub(r"<br\s*/?>", " ", body.group(1))
        text = clean(re.sub(r"<(?!br)[^>]+>", "", text))
        text = re.sub(r"(https?://\S+|@\w+)", "", text).strip()
        if len(text) < 15:
            continue
        date = re.search(r'<time datetime="([^"]+)"', block)
        title = text if len(text) <= 300 else text[:297].rsplit(" ", 1)[0] + "…"
        items.append({"title": title, "text": text, "link": f"https://t.me/{post}",
                      "date": parse_date(date.group(1)) if date else None})
    if not items:
        raise ValueError("на странице канала нет сообщений (проверьте имя канала)")
    return items


def collect(sources):
    """Опрашивает все источники. Если один не отвечает, остальные работают дальше."""
    def one(source):
        reader = read_telegram if source["type"] == "telegram" else read_rss
        try:
            return source, reader(source), None
        except Exception as error:  # любой сбой источника не должен ронять бота
            return source, [], f"{type(error).__name__}: {error}"

    results, working = [], 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for source, items, error in pool.map(one, sources):
            if error:
                print(f"  ✗ {source['name']}: {error}")
                continue
            working += 1
            print(f"  ✓ {source['name']}: {len(items)}")
            for item in items:
                item["source"] = source["name"]
                item["group"] = source["group"]
                item["filter"] = source["filter"]
            results.append(items)
    return results, working


# ---------------------------------------------------------------- перевод

def google_api(text, language):
    query = urllib.parse.urlencode({"client": "gtx", "sl": "auto", "tl": language, "dt": "t", "q": text})
    data = json.loads(download("https://translate.googleapis.com/translate_a/single?" + query))
    return "".join(part[0] for part in data[0] if part and part[0])


def google_page(text, language):
    query = urllib.parse.urlencode({"sl": "auto", "tl": language, "q": text})
    page = download("https://translate.google.com/m?" + query).decode("utf-8", "replace")
    return html.unescape(re.search(r'class="result-container">(.*?)</div>', page, re.DOTALL).group(1))


def my_memory(text, language):
    english = re.search(r"\b(the|of|to|in|for|as|on|and|with|is)\b", text, re.IGNORECASE)
    query = urllib.parse.urlencode({"q": text[:490], "langpair": f"{'en' if english else 'uz'}|{language}"})
    data = json.loads(download("https://api.mymemory.translated.net/get?" + query))
    if str(data.get("responseStatus")) != "200":
        raise ValueError("лимит MyMemory")
    return html.unescape(data["responseData"]["translatedText"])


class Translator:
    """Бесплатный машинный перевод без ключа. Если один сервис отказал, пробует
    следующий. Если отказали все — шлём оригинал."""

    SERVICES = (google_api, google_page, my_memory)

    def __init__(self, language):
        self.language = language
        self.errors = {service: 0 for service in self.SERVICES}
        self.cache = {}

    def __call__(self, text):
        # Русский заголовок не трогаем: «перевод» может исказить его (сумы -> рубли).
        russian = (len(re.findall("[а-яё]", text.lower())) > len(re.findall("[a-z]", text.lower()))
                   and not re.search("[ўқғҳ]", text.lower()))
        if self.language.lower() == "ru" and russian:
            return ""
        if text in self.cache:
            return self.cache[text]
        if self.language.lower() in ("", "нет"):
            return ""
        for service in self.SERVICES:
            if self.errors[service] >= 2:  # два отказа подряд — до конца запуска не трогаем
                continue
            try:
                result = service(text, self.language).strip()
                self.errors[service] = 0
            except Exception as error:
                self.errors[service] += 1
                code = getattr(error, "code", "")
                print(f"  перевод ({service.__name__}) не сработал: {type(error).__name__} {code}")
                continue
            self.cache[text] = "" if result.lower() == text.lower() else result
            return self.cache[text]
        return ""


# ---------------------------------------------------------------- отбор

def link_key(link):
    """Короткий отпечаток ссылки без рекламных меток вроде utm_source."""
    parts = urllib.parse.urlsplit(link)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query)
             if not k.lower().startswith("utm_")]
    plain = f"{parts.netloc.lower()}{parts.path.rstrip('/')}?{urllib.parse.urlencode(query)}"
    return hashlib.sha1(plain.encode("utf-8")).hexdigest()[:16]


COMMON_WORDS = set("the and for with from that this are was its has have will after over into says "
                   "said how why what new как что для это его она они при после из-за том будут "
                   "года году узбекистане узбекистана ташкенте".split())


def words_of(title):
    """Основы слов заголовка (первые буквы), чтобы разные окончания не мешали."""
    return {w[:5] for w in re.findall(r"\w+", normalize(title).lower())
            if (len(w) > 2 or w.isdigit()) and w not in COMMON_WORDS}


def similar(a, b, threshold):
    return bool(a and b) and len(a & b) / len(a | b) >= threshold


def select(per_source, seen, settings, translate):
    """Оставляет свежие, подходящие и ещё не отправленные новости, лучшие — первыми."""
    oldest = time.time() - number(settings, "свежесть_часов") * 3600
    threshold = number(settings, "похожесть")
    needed = {LOCAL: number(settings, "порог_местных"), WORLD: number(settings, "порог_мировых")}
    keywords = {group: read_weighted(name) for group, name in KEYWORD_FILES.items()}
    stopwords = make_pattern(read_lines("stopwords.txt"))
    seen_keys = {entry["k"] for entry in seen}

    candidates = []
    for items in per_source:
        for item in items:
            if item["date"] and item["date"] < oldest:
                continue
            item["key"] = link_key(item["link"])
            if item["key"] in seen_keys:
                continue
            if stopwords and stopwords.search(normalize(item["title"])):
                continue
            item["score"] = score(item["title"], keywords[item["group"]])
            if item["filter"] and item["score"] < needed[item["group"]]:
                continue
            candidates.append(item)
    candidates.sort(key=lambda i: (i["score"], i["date"] or 0), reverse=True)

    # Повторы ищем по русскому переводу: так склеиваются новости на разных языках.
    history = [words_of(entry.get("n") or entry["t"]) for entry in seen]
    chosen = []
    for item in candidates:
        item["translation"] = translate(item["title"])
        item["words"] = words_of(item["translation"] or item["title"])
        if any(similar(item["words"], old, threshold) for old in history):
            continue
        twin = next((c for c in chosen if c["key"] == item["key"]
                     or similar(item["words"], c["words"], threshold)), None)
        if twin:
            twin["twins"].append(item)
            continue
        item["twins"] = []
        chosen.append(item)
    return chosen


def apply_limits(items, seen, settings):
    """Не больше заданного числа новостей за запуск, мировых — ещё и за сутки."""
    day_ago = time.time() - 86400
    world_today = sum(1 for e in seen if e.get("g") == WORLD and e.get("sent") and e["ts"] > day_ago)
    left = {LOCAL: int(number(settings, "лимит_местных")),
            WORLD: max(0, min(int(number(settings, "лимит_мировых")),
                              int(number(settings, "мировых_в_день")) - world_today))}
    picked = []
    for item in items:
        if left[item["group"]] > 0:
            left[item["group"]] -= 1
            picked.append(item)
    return picked


# ---------------------------------------------------------------- Telegram

def send(token, chat_id, text, preview=True):
    """Отправляет сообщение. Возвращает True, если получилось."""
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
               "link_preview_options": {"is_disabled": not preview}}
    for _ in range(3):
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=30):
                time.sleep(1.1)  # Telegram не любит частые сообщения
                return True
        except urllib.error.HTTPError as error:
            try:
                answer = json.loads(error.read())
            except ValueError:
                answer = {}
            if error.code == 429:
                time.sleep(answer.get("parameters", {}).get("retry_after", 10) + 1)
                continue
            # Адрес запроса не печатаем: в нём токен.
            print(f"Telegram отказал ({error.code}): {answer.get('description', '')}")
            if error.code in (401, 404):
                print("Проверьте секрет TELEGRAM_BOT_TOKEN.")
            if error.code in (400, 403):
                print("Проверьте TELEGRAM_CHAT_ID и нажмите Start в чате со своим ботом.")
            return False
        except Exception as error:
            print(f"Не удалось связаться с Telegram: {type(error).__name__}")
            time.sleep(5)
    return False


def format_item(item):
    flag = "🇺🇿" if item["group"] == LOCAL else "🌍"
    lines = [f"{flag} <b>{html.escape(item['source'])}</b>"]
    if item.get("translation"):
        lines += [html.escape(item["translation"]), "", f"<i>{html.escape(item['title'])}</i>"]
    else:
        lines.append(html.escape(item["title"]))
    if item.get("note"):  # сюда позже попадут оценка и черновик от ИИ
        lines += ["", html.escape(item["note"])]
    link = html.escape(item["link"])
    lines += ["", link if len(item["link"]) <= 150 else f'<a href="{link}">Открыть новость</a>']
    return "\n".join(lines)


# ---------------------------------------------------------------- память

def load_state():
    """Возвращает список отправленного и признак первого запуска."""
    if not STATE_FILE.exists():
        return [], True
    try:
        seen = json.loads(STATE_FILE.read_text(encoding="utf-8"))["items"]
    except (ValueError, KeyError, TypeError):
        print("Файл data/seen.json повреждён, начинаю заново.")
        return [], True
    limit = time.time() - KEEP_DAYS * 86400
    return [entry for entry in seen if entry.get("ts", 0) > limit], False


def remember(seen, item, sent=True):
    for position, one in enumerate([item] + item.get("twins", [])):
        seen.append({"k": one["key"], "t": one["title"][:200],
                     "n": (one.get("translation") or "")[:200], "g": one["group"],
                     "sent": sent and position == 0, "ts": int(time.time())})


def save_state(seen):
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps({"items": seen}, ensure_ascii=False, indent=0),
                          encoding="utf-8")


# ---------------------------------------------------------------- запуск

def main():
    test = "--test" in sys.argv
    settings = read_settings()
    if settings["пауза"].lower() in ("да", "yes", "true", "1") and not test:
        print("Бот на паузе (config/settings.txt).")
        return 0

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not test and not (token and chat_id):
        print("Не заданы секреты TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID.")
        return 1

    sources = read_sources()
    print(f"Опрашиваю источники ({len(sources)}):")
    per_source, working = collect(sources)
    if not working:
        print("Ни один источник не ответил.")
        return 1

    seen, first_run = load_state()
    items = select(per_source, seen, settings, Translator(settings["язык_перевода"]))
    print(f"Новых подходящих новостей: {len(items)}")

    if first_run:
        picked, skipped = items[:FIRST_RUN_LIMIT], items[FIRST_RUN_LIMIT:]
    else:
        picked, skipped = apply_limits(items, seen, settings), []
    picked = ai.enrich(picked, settings)
    # В чате самая важная новость должна оказаться внизу, то есть последней.
    picked.sort(key=lambda i: (i["score"], i["date"] or 0))
    print(f"Отправляю: {len(picked)}")

    if test:
        for item in picked:
            print(f"\n[{item['score']} б.] " + format_item(item))
        others = [i for i in items if i not in picked]
        print(f"\nЕщё подходящих, но сверх лимита: {len(others)}")
        for item in others:
            print(f"  [{item['score']} б.] {item['source']}: {item['translation'] or item['title']}")
        print("\nПроверка: ничего не отправлено.")
        return 0

    ok = True
    if first_run:
        ok = send(token, chat_id,
                  f"✅ <b>Бот-разведчик запущен.</b>\nОтвечают источников: {working} из "
                  f"{len(sources)}. Дальше буду присылать только новое.")
        if not ok:
            return 1  # память не сохраняем, чтобы первый запуск повторился

    try:
        for item in picked:
            if not send(token, chat_id, format_item(item)):
                ok = False
                break
            remember(seen, item)
        if ok:
            for item in skipped:  # первый запуск: старое помечаем как уже виденное
                remember(seen, item, sent=False)
    finally:
        save_state(seen)
    return 0 if ok else 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    sys.exit(main())
