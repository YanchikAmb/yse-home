# Общая библиотека профилей Яндекс Музыки. У каждой комнаты свой плеер и выбор.
import contextlib
import json
import logging
import math
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np
import yse_route

logging.getLogger("yandex_music").setLevel(logging.CRITICAL)

HOST = "0.0.0.0"
PORT = int(os.environ.get("YSE_BASE", "18765")) + 1
SPEAKER_IP = os.environ.get("YSE_SPEAKER", "")
SPEAKER = ["/storage/yse/bin/yse-ssh", SPEAKER_IP]
ROOT = "/data/opt/yandex-station"
ID_RE = re.compile(r"^[0-9a-f]{8}$")
FFMPEG = "ffmpeg"
LIBVA = "/lib/x86_64-linux-gnu/libva.so.2.1400.0"
BANDS = 16


def speaker_ip():
    """Адрес, с которого колонка сейчас шлёт звук. Иначе YSE_SPEAKER."""
    ip = os.environ.get("YSE_SPEAKER", "") or SPEAKER_IP
    try:
        import yse_peer
        ip = yse_peer.current() or ip
    except Exception:
        pass
    if ip:
        SPEAKER[1] = ip
    return ip

pending = {}
pending_lock = threading.Lock()
play_lock = threading.Lock()
request_context = threading.local()
request_epoch = 0
duck_token = 0
player = {
    "proc": None,
    "tracks": [],
    "pending": [],
    "index": 0,
    "gen": 0,
    "paused": False,
    "ducked": False,
    "stopped": True,
    "manual": False,
    "quiet": False,
    "person": "",
    "title": "",
    "kind": "",
    "station": "",
    "batch_id": "",
    "now_title": "",
    "now_artist": "",
    "now_id": "",
    "now_mark": "",
    "lyrics": "",
    "lyrics_none": False,
    "follow": "",
    "started": 0.0,
    "thread": None,
    "url": "",
}
WAVE = "user:onyourwave"
mark_lock = threading.Lock()
last_mark = {"key": None, "at": 0.0}


def log(text):
    print(text, flush=True)


def speaker(cmd, timeout=12):
    return subprocess.run(SPEAKER + [cmd], capture_output=True, timeout=timeout)


def speaker_text(cmd):
    proc = speaker(cmd)
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", "replace")


ACCOUNT_PATH = "/storage/yse/music-account.json"  # Старый общий вход, только для импорта.
MUSIC_DIR = "/storage/yse/.music"


@contextlib.contextmanager
def registry(write=False):
    """Одно хранилище для процессов всех комнат. Транзакции не охватывают сеть."""
    os.makedirs(MUSIC_DIR, mode=0o700, exist_ok=True)
    path = os.path.join(MUSIC_DIR, "profiles.db")
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    with contextlib.closing(sqlite3.connect(path, timeout=5)) as db, db:
        if not db.execute("PRAGMA user_version").fetchone()[0]:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS profiles(
                    id TEXT PRIMARY KEY, uid TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
                    voice TEXT UNIQUE NOT NULL, login TEXT NOT NULL, token TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS aliases(id TEXT PRIMARY KEY, owner TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS rooms(port INTEGER PRIMARY KEY, owner TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS imported(port INTEGER PRIMARY KEY);
                PRAGMA user_version=1;
                COMMIT;
            """)
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db


def save_profile(account, *, login=False):
    """Повторный вход обновляет тот же Яндекс ID, а не создаёт второго человека."""
    key, uid = account["id"], str(account.get("uid") or "")
    name = " ".join(account["name"].split())[:40]
    token = account["token"].strip()
    if (not ID_RE.fullmatch(key) or not uid.isdigit() or not name or not token
            or len(token) > 2000 or "\n" in token or "\r" in token):
        raise ValueError("invalid music profile")
    with registry(True) as db:
        row = db.execute("SELECT id,voice FROM profiles WHERE uid=?", (uid,)).fetchone()
        owner = row[0] if row else key
        alias = db.execute("SELECT owner FROM aliases WHERE id=?", (key,)).fetchone()
        if alias and alias[0] != owner:
            raise ValueError("conflicting profile id")
        voice = folded(name)
        if row and login and row[1] != voice:
            raise ValueError("different voice for existing profile")
        if not row:
            db.execute("INSERT INTO profiles VALUES (?,?,?,?,?,?)",
                       (key, uid, name, voice, account.get("login", ""), token))
        elif login:
            db.execute("UPDATE profiles SET token=?,login=? WHERE id=?", (token, account["login"], owner))
        db.execute("INSERT OR IGNORE INTO aliases VALUES (?,?)", (key, owner))
        if login:
            db.execute("INSERT OR REPLACE INTO rooms VALUES (?,?)", (PORT, owner))
    return owner


def profile_id(key):
    if not ID_RE.fullmatch(key or ""):
        return ""
    with registry() as db:
        row = db.execute("SELECT owner FROM aliases WHERE id=?", (key,)).fetchone()
    return row[0] if row else ""


def person_token(person_id):
    with registry() as db:
        row = db.execute("SELECT token FROM profiles WHERE id=?", (person_id,)).fetchone()
    return row[0] if row else ""


def music_accounts():
    with registry() as db:
        return dict(db.execute("SELECT id,voice FROM profiles"))


def people_view():
    with registry() as db:
        people = [dict(id=key, name=name, login=login)
                  for key, name, login in db.execute("SELECT id,name,login FROM profiles ORDER BY rowid")]
    return {"who": active_id(), "people": people}


def person_by_name(name, accounts=None):
    wanted = folded(name)
    if not wanted:
        return ""
    if accounts is None:
        accounts = music_accounts()
    if wanted in accounts:
        return wanted
    matches = [key for key, value in accounts.items() if value == wanted]
    return matches[0] if len(matches) == 1 else ""


def voice_target(text, voice):
    mode, _ = yse_route.music_request(text)
    personal = mode in ("likes", "playlist") or bool(re.search(r"\b(?:мою волну|моя волна)\b", text))
    named = re.fullmatch(r"(?:включи|запусти|поставь) музыку ([а-яa-z]+)", text)
    if not (voice or named or personal):
        return active_id(), text, "active"
    accounts = music_accounts()
    if named:
        owner = person_by_name(named[1], accounts)
        if not owner:
            # «Музыку Маши / Антона»: сравниваем полную форму, а не подстроку.
            def possessive(name):
                if name.endswith("а"):
                    return name[:-1] + ("и" if name[-2:-1] in "гкхжчшщ" else "ы")
                if name.endswith("я"):
                    return name[:-1] + "и"
                if name.endswith(("й", "ь")):
                    return name[:-1] + "я"
                return name + "а"
            names = {name for name in accounts.values() if name and possessive(name) == named[1]}
            if len(names) == 1:
                owner = person_by_name(names.pop(), accounts)
        if owner:
            return owner, "включи мою музыку", "named"
    if voice:
        owner = person_by_name(voice, accounts)
        if owner:
            return owner, text, "voice"
        return "", text, "profile_missing"
    if personal:
        if len(accounts) == 1:
            return next(iter(accounts)), text, "single"
        return "", text, "voice_required" if accounts else "плейлист не найден"
    return active_id(), text, "active"


def active_id():
    with registry() as db:
        row = db.execute("SELECT owner FROM rooms WHERE port=?", (PORT,)).fetchone()
        if not row:
            row = db.execute("SELECT id FROM profiles ORDER BY rowid LIMIT 1").fetchone()
    return row[0] if row else ""


def set_active(person_id):
    with registry(True) as db:
        db.execute("INSERT OR REPLACE INTO rooms SELECT ?,id FROM profiles WHERE id=?", (PORT, person_id))


def load_account():
    try:
        with open(ACCOUNT_PATH, encoding="utf-8") as fh:
            account = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(account, dict) or not ID_RE.match(str(account.get("id") or "")):
        return None
    token = str(account.get("token") or "").strip()
    if not token or "\n" in token or len(token) > 2000:
        return None
    account["token"] = token
    account["name"] = " ".join(str(account.get("name") or "").split())[:40]
    account["login"] = " ".join(str(account.get("login") or "").split())[:60]
    return account


def import_profile(key, name, token):
    from yandex_music import Client
    account = Client(token).init().me.account
    return save_profile(dict(id=key, uid=account.uid, login=account.login or "", name=name, token=token))


def import_legacy():
    """Разовый перенос старых входов сервиса. Только Яндекс ID определяет дубликаты."""
    with registry() as db:
        if db.execute("SELECT 1 FROM imported WHERE port=?", (PORT,)).fetchone():
            return
    shared = load_account()
    if shared and not profile_id(shared["id"]):
        import_profile(shared["id"], shared["name"], shared["token"])
    selected = shared["id"] if shared else ""
    if os.environ.get("YSE_PLAY") != "http":
        speaker_ip()
        listing = speaker(
            "cd %s/people || exit 1; "
            "for d in *; do [ -s \"$d/token\" ] || continue; "
            "printf '%%s\\t' \"$d\"; tr -d '\\n' < \"$d/name\"; printf '\\n'; done" % ROOT)
        if listing.returncode:
            raise OSError("legacy speaker unavailable")
        for line in listing.stdout.decode("utf-8", "replace").splitlines():
            key, _, name = line.partition("\t")
            if not ID_RE.fullmatch(key) or not name or profile_id(key):
                continue
            try:
                token = speaker_text("cat %s/people/%s/token" % (ROOT, key)).strip()
                if token:
                    import_profile(key, name, token)
            except Exception as exc:
                log("legacy music skipped %s" % type(exc).__name__)
        selected = speaker_text("cat %s/settings/music.who 2>/dev/null" % ROOT).strip() or selected
    with registry(True) as db:
        db.execute("INSERT OR IGNORE INTO rooms SELECT ?,owner FROM aliases WHERE id=?", (PORT, selected))
        db.execute("INSERT OR IGNORE INTO imported VALUES (?)", (PORT,))
    log("music profiles ready count=%d" % len(music_accounts()))


def account_loop():
    while True:
        try:
            import_legacy()
            return
        except Exception as exc:
            log("music migration %s" % type(exc).__name__)
        time.sleep(180)


def client_for(person_id):
    from yandex_music import Client

    token = person_token(person_id)
    if not token:
        return None
    client = Client(token).init()
    return client


def folded(text):
    return (text or "").lower().replace("ё", "е").strip()


_lists = {}
_lists_lock = threading.Lock()
_owners = {}
GENERATED = ("playlistOfTheDay", "neverHeard", "missedLikes", "recentTracks")


def generated_rows(client, person_id):
    """«Плейлист дня», «Дежавю», «Тайник», «Премьера» из ленты. Владелец у них не человек, а Яндекс:
    номер владельца запоминаем, чтобы collect_tracks открыл список по kind."""
    try:
        found = client.feed().generated_playlists or []
    except Exception as exc:
        log("feed %s" % type(exc).__name__)
        return []
    rows = []
    owners = {}
    for item in sorted(found, key=lambda g: GENERATED.index(g.type) if g.type in GENERATED else 99):
        playlist = getattr(item, "data", None)
        if not getattr(item, "ready", True) or playlist is None or playlist.kind is None or not playlist.title:
            continue
        owner = getattr(getattr(playlist, "owner", None), "uid", None)
        if owner is None:
            continue
        owners[str(playlist.kind)] = int(owner)
        rows.append({"kind": str(playlist.kind), "title": playlist.title,
                     "tracks": int(getattr(playlist, "track_count", 0) or 0), "day": item.type == "playlistOfTheDay"})
    with _lists_lock:
        _owners[person_id] = owners
    return rows


def playlist_owner(person_id, kind, uid):
    with _lists_lock:
        known = _owners.get(person_id)
    if known is None:
        client = client_for(person_id)
        if client is not None:
            generated_rows(client, person_id)
        with _lists_lock:
            known = _owners.get(person_id) or {}
    return known.get(str(kind), uid)


def playlist_rows(person_id):
    """Список плейлистов. Лайки целиком не качаем: из-за них запрос не успевал за 12 с и страница оставалась пустой."""
    now = time.time()
    with _lists_lock:
        hit = _lists.get(person_id)
        if hit and now - hit[0] < 600:
            return hit[1]
    started = time.time()
    client = client_for(person_id)
    if client is None or client.me is None or client.me.account is None:
        return None
    uid = client.me.account.uid
    rows = [
        {"kind": "wave", "title": "Моя волна", "tracks": 0},
        {"kind": "likes", "title": "Мне нравится", "tracks": 0},
    ]
    rows += generated_rows(client, person_id)
    try:
        found = client.users_playlists_list(uid) or []
    except Exception as exc:
        log("playlists %s" % type(exc).__name__)
        found = []
    for item in found:
        title = item.title or ""
        kind = getattr(item, "kind", None)
        if kind is None or not title:
            continue
        if folded(title) in ("моя волна", "мне нравится"):
            continue
        count = getattr(item, "track_count", 0) or 0
        rows.append({"kind": str(kind), "title": title, "tracks": int(count)})
    with _lists_lock:
        _lists[person_id] = (time.time(), rows)
    log("playlists %d %.1fs" % (len(rows), time.time() - started))
    return rows


FILLER = {
    "включи", "включите", "поставь", "поставьте", "запусти", "запустите",
    "играй", "играть", "пожалуйста", "плейлист", "музыку", "музыка",
    "мою", "мой", "моя", "мое", "моё", "мне", "колонка", "колонку", "джарвис",
}


def choose_kind(body, rows):
    text = folded(body)
    text = re.sub(r"[^0-9a-zа-я\s-]", " ", text)
    if "волн" in text:
        return "wave"
    words = [word for word in text.split() if word not in FILLER]
    if any(word.startswith("нрав") or word.startswith("лайк") for word in words):
        return "likes"
    wanted = " ".join(words).strip()
    if len(wanted) >= 3:
        for row in rows or []:
            title = folded(row["title"])
            if wanted in title or title in wanted:
                return row["kind"]
        for row in rows or []:
            title_words = [word for word in folded(row["title"]).split() if len(word) >= 4]
            if any(word in words for word in title_words):
                return row["kind"]
    if not wanted:
        day = [row["kind"] for row in rows or [] if row.get("day")]
        return day[0] if day else "likes"
    return ""


# Голос разбирается здесь, а не в choose_kind: то сравнение ловило кусок слова
# внутри чужого имени («нормальную» → «Пара Нормальных»).
LIGHT = {
    "включи", "включите", "поставь", "поставьте", "запусти", "запустите",
    "играй", "играть", "пожалуйста", "давай", "послушаем", "послушать",
    "сделай", "сделайте",
    "музыку", "музыка", "музыке", "джарвис", "колонка", "колонку",
    "для", "под", "в", "во", "на", "стиле", "жанре", "что-нибудь", "чтонибудь",
    "что", "то", "нибудь", "что-то", "что-нибудь", "какой", "какая", "какое", "какие",
    "какой-нибудь", "какая-нибудь", "какое-нибудь",
    "самую", "самое", "самый",
}


def phrase_text(body):
    text = folded(body)
    text = re.sub(r"[^0-9a-zа-я\s-]", " ", text)
    return " ".join(text.split())


def content_words(text):
    return [word for word in text.split() if word not in LIGHT]


def clean_title(title):
    text = folded(title)
    text = re.sub(r"[^0-9a-zа-я\s-]", " ", text)
    return " ".join(text.split())


# Настроение, которое Яндекс ставит энергии волны, а не отдельной станцией.
MOOD_ENERGY = yse_route.MOOD_ENERGY
ROTOR_BASES = yse_route.ROTOR_BASES


def rotor_base(station):
    return (station or "").split("@", 1)[0]


def tune_rotor(client, station):
    """Жанр и настроение вместе идут одной волной: станция жанра и энергия настроения.
    Без настроения энергия сбрасывается, иначе прошлый «весёлый рок» так и останется весёлым."""
    base = rotor_base(station)
    kind = base.split(":", 1)[0] if ":" in base else ""
    if kind not in ROTOR_BASES:
        return base
    energy = station.split("@", 1)[1] if "@" in (station or "") else "all"
    try:
        client.rotor_station_settings2(base, energy or "all", "default", language="any")
    except Exception as exc:
        log("mood %s" % type(exc).__name__)
    return base


def station_word(word):
    return yse_route.station_word(word)


def station_choice(words):
    return yse_route.station_choice(words)


def playlist_choice(text, words, rows):
    """Свой плейлист только при полном совпадении названия, не по куску слова."""
    said = "плейлист" in text.split()
    wanted = " ".join(word for word in words if word != "плейлист")
    for row in rows or []:
        title = clean_title(row.get("title") or "")
        if not title:
            continue
        rest = " ".join(word for word in title.split() if word != "плейлист")
        generated = bool(row.get("day")) or title in ("дежавю", "премьера", "тайник")
        exact = wanted == title or (said and wanted == rest)
        if wanted and exact and (said or generated or len(wanted.split()) > 1):
            return row["kind"]
        if row.get("day") and wanted in ("дня", "день", "плейлист дня"):
            return row["kind"]
    return ""


def holiday_theme(text):
    """Рождество и Новый год — тема подборки, не имя похожего исполнителя."""
    raw = folded(text)
    if re.search(r"рождеств|christmas|\bsanta\b|санта|клаус", raw):
        return "christmas"
    if re.search(r"новогод|новый год|new year", raw):
        return "newyear"
    return ""


def holiday_query(text, theme):
    songs = "песн" in folded(text)
    if theme == "christmas":
        return "рождественские песни" if songs else "рождественская музыка"
    return "новогодние песни" if songs else "новогодняя музыка"


HOLIDAY_TITLE = {
    "christmas": ("рождеств", "christmas", "santa", "санта", "клаус"),
    "newyear": ("новогод", "новый год", "new year"),
}
HOLIDAY_FALLBACK = {
    "christmas": ("новогод", "новый год", "праздн"),
    "newyear": ("рождеств", "christmas", "праздн"),
}


def purpose_query(text):
    """«музыка для сна» — подборка по назначению. Обрывок слова цепляет чужого исполнителя."""
    raw = phrase_text(text)
    match = re.search(r"\bмузык\w*\s+(для|под)\s+(.+)$", raw)
    if not match:
        return ""
    skip = {"пожалуйста", "джарвис", "колонка", "колонку"}
    tail = " ".join(word for word in match.group(2).split() if word not in skip)
    if not content_words(tail):
        return ""
    return "музыка %s %s" % (match.group(1), tail)


def purpose_covers(title, query):
    words = [word for word in query_words(query) if word not in ("для", "под")]
    blob = folded(title)
    return bool(words) and all(word in blob for word in words)


def classify_phrase(body, rows):
    """(режим, значение, подпись). Сеть не вызывает."""
    text = phrase_text(body)
    words = content_words(text)
    mode, value = yse_route.music_request(text)
    if mode == "likes" or text == "мне нравится":
        return "likes", "", "Мне нравится"
    if mode == "wave":
        return "wave", WAVE, "Моя волна"
    if mode == "radio":
        return "radio", value, value
    if mode == "chart":
        return "chart", "", "Чарт"
    if mode == "playlist":
        matches = [r for r in rows or [] if clean_title(r["title"]) == value
                   or (value == "плейлист дня" and r.get("day"))]
        if len(matches) == 1:
            return "playlist", matches[0]["kind"], ""
        if not matches and value and "мой плейлист" not in text and value not in yse_route._GENERATED:
            return "public_playlist", value, ""
        return "missing", "", ""
    if mode in ("track", "album", "artist"):
        return mode, value, ""
    if mode == "station":
        words = content_words(value)
    if yse_route.ambient(body):
        return "search", artist_query(body), ""
    if re.search(r"\bволн", text) and not re.search(r"нов\w*\s+волн", text):
        return "wave", WAVE, "Моя волна"
    kind = playlist_choice(text, words, rows)
    if kind:
        return "playlist", kind, ""
    theme = holiday_theme(text)
    if theme:
        return "search", holiday_query(text, theme), ""
    if not words:
        return "wave", WAVE, "Моя волна"
    station, title = station_choice(words)
    if station == "chart":
        return "chart", "", "Чарт"
    if station == "wave":
        return "wave", WAVE, "Моя волна"
    if station:
        return "rotor", station, title
    purpose = purpose_query(text)
    if purpose:
        return "search", purpose, ""
    return "search", " ".join(words), ""


def artist_query(body):
    text = folded(body)
    text = re.sub(r"[^0-9a-zа-я\s-]", " ", text)
    extra = {
        "исполнителя", "исполнитель", "артиста", "артист", "группу", "группа",
        "песни", "песню", "песня", "треки", "трек", "певца", "певец", "моего", "мою",
    }
    words = [word for word in text.split() if word not in FILLER and word not in extra]
    return " ".join(words).strip()


RU_LATIN = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "", "ы": "i",
    "ь": "", "э": "e", "ю": "u", "я": "a",
}


def skeletons(value):
    found = set()
    for kh in ("x", "h"):
        chars = []
        for ch in folded(value):
            if ch == "х":
                chars.append(kh)
            elif ch in RU_LATIN:
                chars.append(RU_LATIN[ch])
            elif "a" <= ch <= "z":
                chars.append(ch)
        cons = "".join(ch for ch in "".join(chars) if ch not in "aeiouy")
        if len(cons) >= 3:
            found.add(cons)
    return found


LOAN_BITS = (
    ("ейбой", "ayboy"),
    ("ей", "ay"),
    ("ой", "oy"),
    ("ай", "ay"),
)


def latin_query(value):
    text = folded(value)
    for src, dst in LOAN_BITS:
        text = text.replace(src, dst)
    chars = []
    for ch in text:
        if ch == "х":
            chars.append("h")
        elif ch in RU_LATIN:
            chars.append(RU_LATIN[ch])
        else:
            chars.append(ch)
    return "".join(chars)


def search_names(query):
    names = []
    for item in (query, latin_query(query)):
        item = " ".join((item or "").split())
        if item and item not in names:
            names.append(item)
    return names


def name_close(query, name):
    def norm(value):
        return folded(value).replace(" ", "").replace("э", "е").replace("ё", "е")

    left = norm(query)
    right = norm(name)
    if len(left) >= 3 and len(right) >= 3 and (left in right or right in left):
        return True
    left_lat = latin_query(query).replace(" ", "")
    right_lat = latin_query(name).replace(" ", "")
    if len(left_lat) >= 4 and len(right_lat) >= 4 and (
        left_lat == right_lat or left_lat in right_lat or right_lat in left_lat
    ):
        return True
    stem = left
    for tail in ("ой", "ей", "ом", "ем", "ая", "ую", "а", "я", "у", "ю", "е", "ы"):
        if stem.endswith(tail) and len(stem) - len(tail) >= 4:
            stem = stem[: -len(tail)]
            break
    if stem and len(right) >= 3 and (stem in right or right.startswith(stem) or stem.startswith(right)):
        return True
    left_sets = skeletons(query)
    right_sets = skeletons(name)
    return any(item in other or other in item for item in left_sets for other in right_sets)


def find_artist(client, query):
    for q in search_names(query):
        found = client.search(q, type_="artist")
        bucket = getattr(found, "artists", None) if found is not None else None
        artists = list(getattr(bucket, "results", None) or [])
        for artist in artists[:8]:
            name = getattr(artist, "name", "") or ""
            if name_close(query, name) or name_close(q, name):
                return artist
    return None


def open_artist(client, query):
    artist = find_artist(client, query)
    if artist is None:
        stem = artist_query(query)
        if stem != query:
            artist = find_artist(client, stem)
    if artist is None:
        return [], ""
    tracks = []
    try:
        info = client.artists_brief_info(artist.id)
        tracks = usable_tracks(getattr(info, "popular_tracks", None) if info is not None else None)
    except Exception as exc:
        log("artist %s" % type(exc).__name__)
    if not tracks:
        page = client.artists_tracks(artist.id, page=0, page_size=25)
        tracks = usable_tracks(getattr(page, "tracks", None) if page is not None else None)
    title = getattr(artist, "name", "") or query
    return tracks, title


def track_url(track):
    infos = track.get_download_info(get_direct_links=True) or []
    best = None
    best_rate = -1
    for info in infos:
        if getattr(info, "preview", False):
            continue
        codec = (getattr(info, "codec", "") or "").lower()
        if codec not in ("mp3", "aac"):
            continue
        rate = int(getattr(info, "bitrate_in_kbps", 0) or 0)
        link = getattr(info, "direct_link", None)
        if not link and hasattr(info, "get_direct_link"):
            link = info.get_direct_link()
        if link and rate >= best_rate:
            best = link
            best_rate = rate
    return best


def alarm_label(title, artist):
    """Короткая подпись мелодии: без кавычек, чтобы её можно было положить в файл и в JSON."""
    text = " ".join(str(title or "").split())
    who = " ".join(str(artist or "").split())
    if who:
        text = "%s — %s" % (text, who) if text else who
    kept = []
    for ch in text:
        if ch.isalnum() or ch in " -—.,":
            kept.append(ch)
    return "".join(kept).strip()[:80] or "Своя мелодия"


def put_alarm(pcm, label):
    """Сырой сигнал 16 кГц на колонку. Будильник играет его вместо маримбы."""
    if not pcm or len(pcm) < 8000:
        raise RuntimeError("Мелодия пустая")
    label = alarm_label(label, "")
    script = (
        "cat > %s/alarm.raw && mkdir -p %s/settings && printf '%%s\\n' '%s' > %s/settings/alarm.label"
        % (ROOT, ROOT, label, ROOT)
    )
    proc = subprocess.run(SPEAKER + [script], input=pcm, capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("Колонка не приняла мелодию")


def bake_alarm(data, label):
    """Любой звук → моно, 16 кГц, не длиннее трёх минут."""
    tmp = "/tmp/yse-alarm-src-%s" % os.environ.get("YSE_BASE", "0")
    with open(tmp, "wb") as handle:
        handle.write(data)
    try:
        env = os.environ.copy()
        env["LD_PRELOAD"] = LIBVA
        proc = subprocess.run(
            [FFMPEG, "-y", "-i", tmp, "-t", "180", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
            capture_output=True,
            timeout=90,
            env=env,
        )
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    if proc.returncode != 0 or len(proc.stdout) < 8000:
        raise RuntimeError("Не разобрала этот звук")
    put_alarm(proc.stdout, label)


def clear_alarm_tone():
    speaker("rm -f %s/alarm.raw %s/settings/alarm.label" % (ROOT, ROOT), timeout=15)


def alarm_search(query):
    """None — в музыку не вошли. Иначе первые треки по запросу."""
    query = " ".join((query or "").split())[:120]
    if len(query) < 2:
        return []
    client = client_for(active_id())
    if client is None:
        return None
    found = client.search(query, type_="track")
    bucket = getattr(found, "tracks", None) if found is not None else None
    tracks = list(getattr(bucket, "results", None) or [])
    out = []
    for track in tracks[:6]:
        artists = getattr(track, "artists", None) or []
        artist = str(getattr(artists[0], "name", "") or "") if artists else ""
        track_id = str(getattr(track, "id", "") or "")
        if not track_id.isdigit():
            continue
        out.append({
            "id": track_id,
            "title": str(getattr(track, "title", "") or ""),
            "artist": artist,
        })
    return out


def alarm_apply_track(track_id):
    if not str(track_id).isdigit():
        raise RuntimeError("Не тот трек")
    client = client_for(active_id())
    if client is None:
        raise RuntimeError("Сначала войдите в Яндекс Музыку")
    found = client.tracks([str(track_id)])
    track = found[0] if found else None
    if track is None:
        raise RuntimeError("Трек не найден")
    try:
        url = track_url(track)
    except Exception as exc:
        log("alarm link %s" % type(exc).__name__)
        url = ""
    if not url:
        raise RuntimeError("У этого трека нет файла")
    link = url
    data = b""
    for _hop in range(6):
        req = urllib.request.Request(link, headers={"User-Agent": "Lavf/58.76.100", "Accept": "*/*"})
        try:
            with urllib.request.urlopen(req, timeout=40) as resp:
                data = resp.read(12 * 1024 * 1024)
            break
        except urllib.error.HTTPError as exc:
            where = exc.headers.get("Location") if exc.code in (301, 302, 303, 307, 308) else None
            if not where:
                raise
            link = urllib.parse.urljoin(link, where)
    else:
        raise RuntimeError("У этого трека нет файла")
    artists = getattr(track, "artists", None) or []
    artist = str(getattr(artists[0], "name", "") or "") if artists else ""
    label = alarm_label(getattr(track, "title", ""), artist)
    bake_alarm(data, label)
    return label


def track_names(track):
    title = getattr(track, "title", "") or ""
    names = []
    for artist in getattr(track, "artists", None) or []:
        name = getattr(artist, "name", "") or ""
        if name:
            names.append(name)
    plain = str(getattr(track, "id", "") or "")
    albums = getattr(track, "albums", None) or []
    album = getattr(albums[0], "id", None) if albums else None
    mark = "%s:%s" % (plain, album) if plain and album else plain
    return title, ", ".join(names), plain, mark


def usable_tracks(items):
    found = []
    for track in items or []:
        if track is not None and getattr(track, "id", None):
            found.append(track)
    return found


def short_id(short):
    tid = getattr(short, "id", None)
    if not tid:
        tid = getattr(short, "track_id", None)
    if not tid:
        return ""
    album = getattr(short, "album_id", None)
    if album:
        return "%s:%s" % (tid, album)
    return str(tid)


def collect_tracks(person_id, kind):
    client = client_for(person_id)
    if client is None or client.me is None or client.me.account is None:
        return [], ""
    uid = playlist_owner(person_id, kind, client.me.account.uid)
    playlist = client.users_playlists(int(kind), uid)
    if playlist is None:
        return [], ""
    if hasattr(playlist, "fetch_tracks"):
        playlist.fetch_tracks()
    title = playlist.title or ""
    tracks = []
    for short in playlist.tracks or []:
        track = getattr(short, "track", None) or short
        if track is None or not getattr(track, "id", None):
            continue
        tracks.append(track)
    return tracks, title


def open_rotor(client, station, title):
    base = tune_rotor(client, station)
    result = client.rotor_station_tracks(base)
    sequence = getattr(result, "sequence", None) or []
    tracks = usable_tracks(getattr(item, "track", None) for item in sequence)
    batch = getattr(result, "batch_id", "") or ""
    try:
        client.rotor_station_feedback_radio_started(base, from_="yse", batch_id=batch or None)
    except Exception as exc:
        log("wave radio %s" % type(exc).__name__)
    return tracks, title, batch


def open_wave(client):
    return open_rotor(client, WAVE, "Моя волна")


def open_likes(client):
    liked = client.users_likes_tracks()
    ids = []
    for short in getattr(liked, "tracks", None) or []:
        item = short_id(short)
        if item:
            ids.append(item)
    for start in range(0, len(ids), 20):
        first = usable_tracks(client.tracks(ids[start:start + 20]))
        if first:
            return first, "Мне нравится", ids[start + 20:]
    return [], "Мне нравится", []


def plain_lyrics(raw):
    if not raw:
        return ""
    text = raw.replace("\r", "")
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = []
    for line in text.split("\n"):
        line = re.sub(r"\[\d{1,2}:\d{2}(?:[.:]\d+)?\]", "", line).strip()
        if line:
            lines.append(line)
    body = "\n".join(lines)
    if len(body) > 1800:
        body = body[:1800].rsplit("\n", 1)[0]
    return body


def fill_lyrics(gen, idx, person_id, track_id):
    text = ""
    try:
        client = client_for(person_id)
        if client is not None and track_id:
            info = client.tracks_lyrics(track_id)
            if info is not None:
                text = plain_lyrics(info.fetch_lyrics() or "")
    except Exception as exc:
        log("lyric %s" % type(exc).__name__)
    with play_lock:
        if player["gen"] == gen and player["index"] == idx and player["now_id"] == track_id:
            player["lyrics"] = text
            player["lyrics_none"] = not text


def wave_event(person_id, kind, track_id, batch_id, seconds):
    try:
        client = client_for(person_id)
        if client is None:
            return
        with play_lock:
            station = rotor_base(player.get("station") or WAVE)
        if kind == "start":
            client.rotor_station_feedback_track_started(station, track_id, batch_id=batch_id or None)
        elif kind == "finish":
            client.rotor_station_feedback_track_finished(
                station, track_id, seconds, batch_id=batch_id or None
            )
        elif kind == "skip":
            client.rotor_station_feedback_skip(station, track_id, seconds, batch_id=batch_id or None)
        elif kind in ("like", "dislike"):
            client.rotor_station_feedback(
                station, kind, track_id=track_id, batch_id=batch_id or None, total_played_seconds=seconds
            )
    except Exception as exc:
        log("wave %s %s" % (kind, type(exc).__name__))


def extend_queue(client):
    with play_lock:
        generation = player["gen"]
        kind = player["kind"]
        person = player["person"]
        if kind == "wave":
            if player["index"] < max(len(player["tracks"]) - 1, 0):
                return
            last = player["tracks"][-1] if player["tracks"] else None
            queue = str(getattr(last, "id", "") or "") if last is not None else ""
            station = rotor_base(player.get("station") or WAVE)
            pending = None
        elif kind == "likes":
            if player["index"] < len(player["tracks"]) - 5 or not player["pending"]:
                return
            pending = player["pending"][:20]
            player["pending"] = player["pending"][20:]
            queue = ""
        else:
            return
    if client is None:
        client = client_for(person)
    if client is None:
        return
    try:
        if kind == "wave":
            result = client.rotor_station_tracks(station, queue=queue or None)
            found = usable_tracks(getattr(item, "track", None) for item in (getattr(result, "sequence", None) or []))
            batch = getattr(result, "batch_id", "") or ""
        else:
            found = usable_tracks(client.tracks(pending))
            batch = ""
    except Exception as exc:
        log("queue %s" % type(exc).__name__)
        if pending:
            with play_lock:
                if player["gen"] == generation:
                    player["pending"] = list(pending) + player["pending"]
        return
    with play_lock:
        if player["gen"] != generation:
            return
        have = set()
        for track in player["tracks"]:
            have.add(str(getattr(track, "id", "") or ""))
        for track in found:
            tid = str(getattr(track, "id", "") or "")
            if tid and tid not in have:
                player["tracks"].append(track)
                have.add(tid)
        if batch:
            player["batch_id"] = batch


def kill_player():
    global duck_token
    proc = player["proc"]
    player["proc"] = None
    player["paused"] = False
    player["ducked"] = False
    duck_token += 1
    if proc is None:
        return
    if hasattr(proc, "stop"):
        proc.stop()
        return
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGCONT)
    except OSError:
        pass
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        proc.wait(timeout=0.3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass


def band_levels(pcm):
    usable = len(pcm) - (len(pcm) % 4)
    if usable < 512:
        return None
    width = 256
    mono = []
    for i in range(width):
        off = (i * usable // width) // 4 * 4
        left = int.from_bytes(pcm[off:off + 2], "little", signed=True)
        right = int.from_bytes(pcm[off + 2:off + 4], "little", signed=True)
        mono.append((left + right) * 0.5)
    energy = 0.0
    for sample in mono:
        energy += sample * sample
    if energy / len(mono) < 40000:
        return bytes(BANDS)
    out = bytearray(BANDS)
    for band in range(BANDS):
        freq = (band + 1) * 3
        coeff = 2.0 * math.cos(2.0 * math.pi * freq / width)
        prev = 0.0
        prev2 = 0.0
        for sample in mono:
            current = sample + coeff * prev - prev2
            prev2 = prev
            prev = current
        power = prev * prev + prev2 * prev2 - coeff * prev * prev2
        level = int(min(255, math.sqrt(max(power, 0.0)) / 1800))
        out[band] = level
    return bytes(out)


class LinuxMix:
    """Один на комнату, а не на трек. SIL снимает только предварительное приглушение."""
    def __init__(self):
        self.lock = threading.Lock()
        self.owner = ""
        self.until = 0.0
        self.hint = 0.0

    def command(self, action, sid=""):
        with self.lock:
            now = time.monotonic()
            if now >= self.until:
                self.owner = ""
            if action == "begin":
                self.owner, self.until, self.hint = sid, now + 15, 0.0
            elif action in ("keep", "follow", "end"):
                if not sid or self.owner != sid:
                    return False
                if action == "keep":
                    self.until = now + 15
                else:
                    # ear64 открывает новый TCP-сеанс после записи follow.go.
                    # Не поднимать фон между ними; если ухо не откроется — отпустить.
                    self.owner = ""
                    self.until = now + 2 if action == "follow" else 0.0
            elif action == "wake":
                if not self.owner:
                    self.until = now + 3
                    self.hint = 0.0
            elif action in ("down", "up", "hold"):
                if now >= self.until:
                    self.hint = 0.0 if action == "up" else now + 5
            else:
                return False
            return True

    def active(self):
        with self.lock:
            return time.monotonic() < max(self.until, self.hint)


linux_mix = LinuxMix()


class MusicOutput:
    """Подача стерео S16LE на Linux в темпе динамика, а не на всю очередь SSH."""
    BLOCK = 960 * 4  # 20 мс, 48 кГц

    def __init__(self):
        self.next_write = None
        self.gain = 0.08 if linux_mix.active() else 1.0

    def scale(self, data):
        target = 0.08 if linux_mix.active() else 1.0
        if self.gain == target == 1.0:
            return data
        samples = np.frombuffer(data, dtype="<i2").reshape(-1, 2)
        # Быстро вниз (20 мс), мягче вверх (180 мс), одинаково для обоих каналов.
        step = 0.92 * len(samples) / (960 if target < self.gain else 8640)
        end = min(target, self.gain + step) if target > self.gain else max(target, self.gain - step)
        gain = np.linspace(self.gain, end, len(samples), endpoint=False)[:, None] if end != self.gain else end
        self.gain = end
        return np.rint(samples * gain).astype("<i2").tobytes()

    def write(self, pipe, data):
        for offset in range(0, len(data), self.BLOCK):
            block = data[offset:offset + self.BLOCK]
            now = time.monotonic()
            if self.next_write is None or now - self.next_write > 0.15:
                # Старт/возобновление после паузы: заполнить короткий буфер aplay.
                self.next_write = now - 0.10
            if self.next_write > now:
                time.sleep(self.next_write - now)
            pipe.write(self.scale(block))
            pipe.flush()
            self.next_write += len(block) / 192000


class Stream:
    def __init__(self, url, offset=0.0):
        env = os.environ.copy()
        env["LD_PRELOAD"] = LIBVA
        self.offset = offset
        self.bytes_out = 0
        self.cut = False
        seek = ["-ss", "%.2f" % offset] if offset > 0 else []
        net = []
        if url.startswith("http"):
            net = ["-reconnect", "1", "-reconnect_streamed", "1",
                   "-reconnect_on_network_error", "1", "-reconnect_delay_max", "5"]
        self.ff = subprocess.Popen(
            [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error"]
            + net + seek + ["-i", url, "-f", "s16le", "-ar", "48000", "-ac", "2", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, start_new_session=True,
        )
        if os.environ.get("YSE_PLAY") == "http":
            script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "yse_pcm_push.py")
            play_cmd = [sys.executable, script, "http://%s:18080/api/pcm" % speaker_ip(), "48000", "2", "music"]
        else:
            play_cmd = SPEAKER + ["dev=plughw:0,0; grep -q softvol /etc/asound.conf 2>/dev/null && dev=default; "
                                  "aplay -D \"$dev\" -f S16_LE -r 48000 -c 2 -t raw -"]
        self.play = subprocess.Popen(
            play_cmd,
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.eq = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.pid = self.ff.pid
        self._eq_logged = False
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()

    def _drain(self):
        try:
            self._err_text = self.ff.stderr.read(500)
        except Exception:
            self._err_text = b""

    def _note_error(self):
        text = getattr(self, "_err_text", b"") or b""
        err = text.decode("utf-8", "replace").strip().splitlines()
        if not err:
            return
        line = re.sub(r"\S*https?://\S+", "<url>", err[-1])
        if "token" in line.lower():
            log("ffmpeg fail")
            return
        log("ffmpeg fail %s" % line[:120])

    @property
    def played(self):
        return self.offset + self.bytes_out / (48000 * 4)

    @property
    def failed(self):
        return not self.cut and self.ff.returncode not in (None, 0)

    def _pump(self):
        self._err_text = b""
        drainer = threading.Thread(target=self._drain, daemon=True)
        drainer.start()
        output = None if os.environ.get("YSE_PLAY") == "http" else MusicOutput()
        try:
            while True:
                chunk = self.ff.stdout.read(4800 * 4)
                if not chunk:
                    break
                try:
                    if output is not None:
                        output.write(self.play.stdin, chunk)
                    else:
                        self.play.stdin.write(chunk)
                        self.play.stdin.flush()
                except (BrokenPipeError, OSError):
                    break
                self.bytes_out += len(chunk)
                levels = band_levels(chunk)
                if levels:
                    if not self._eq_logged:
                        self._eq_logged = True
                        log("eq %d" % max(levels))
                    try:
                        self.eq.sendto(levels, (speaker_ip(), 18767))
                    except OSError:
                        pass
        finally:
            try:
                if not self.cut and output is None:
                    quiet = b"\0" * (48000 * 4)
                    for _ in range(3):
                        self.play.stdin.write(quiet)
                        self.play.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            try:
                self.play.stdin.close()
            except OSError:
                pass
            # Колонка доигрывает то, что уже принято. Пока она не ответила,
            # следующий трек нельзя начинать: он сбрасывает ещё звучащий буфер.
            try:
                self.play.wait(timeout=90)
            except subprocess.TimeoutExpired:
                log("play drain timeout")
                try:
                    os.killpg(self.play.pid, signal.SIGTERM)
                except OSError:
                    pass
                try:
                    self.play.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
            try:
                self.eq.sendto(bytes(BANDS), (speaker_ip(), 18767))
            except OSError:
                pass
            if self.ff.poll() is None:
                try:
                    os.killpg(self.ff.pid, signal.SIGTERM)
                except OSError:
                    pass
            self.ff.wait()
            drainer.join(1)
            self._note_error()

    def poll(self):
        if self.thread.is_alive():
            return None
        code = self.ff.poll()
        return 0 if code is None else code

    def wait(self, timeout=None):
        self.thread.join(timeout)
        return self.poll()

    def _signal(self, sig):
        for proc in (self.ff, self.play):
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, sig)
                except OSError:
                    pass

    def pause(self):
        self._signal(signal.SIGSTOP)

    def resume(self):
        self._signal(signal.SIGCONT)

    def stop(self):
        self.cut = True
        self._signal(signal.SIGCONT)
        self._signal(signal.SIGTERM)
        self.thread.join(0.2)
        if self.thread.is_alive():
            self._signal(signal.SIGKILL)
            self.thread.join(0.3)


def start_stream(url, offset=0.0):
    return Stream(url, offset)


CACHE = "/tmp/yse-music-%d" % PORT


def fetch_track(url):
    os.makedirs(CACHE, exist_ok=True)
    for name in os.listdir(CACHE):
        try:
            os.unlink(os.path.join(CACHE, name))
        except OSError:
            pass
    path = os.path.join(CACHE, "%d.audio" % int(time.time() * 1000))
    size = 0
    try:
        link = url
        for _hop in range(6):
            req = urllib.request.Request(link, headers={"User-Agent": "Lavf/58.76.100", "Accept": "*/*"})
            try:
                resp = urllib.request.urlopen(req, timeout=20)
                break
            except urllib.error.HTTPError as exc:
                where = exc.headers.get("Location") if exc.code in (301, 302, 303, 307, 308) else None
                if not where:
                    raise
                link = urllib.parse.urljoin(link, where)
        else:
            raise OSError("redirects")
        with resp, open(path, "wb") as out:
            while True:
                block = resp.read(65536)
                if not block:
                    break
                size += len(block)
                if size > 80 * 1024 * 1024:
                    raise OSError("too big")
                out.write(block)
    except (OSError, ValueError) as exc:
        log("fetch fail %s %s" % (type(exc).__name__, getattr(exc, "code", "")))
        try:
            os.unlink(path)
        except OSError:
            pass
        return url
    return path


def track_seconds(track):
    try:
        return float(getattr(track, "duration_ms", 0) or 0) / 1000.0
    except (TypeError, ValueError):
        return 0.0


def play_loop(gen):
    loop_client = None
    while True:
        with play_lock:
            if player["gen"] != gen:
                return
            person = player["person"]
            kind = player["kind"]
        try:
            extend_queue(loop_client)
        except Exception as exc:
            log("queue %s" % type(exc).__name__)
        with play_lock:
            if player["gen"] != gen:
                return
            idx = player["index"]
            tracks = player["tracks"]
            seed = ""
            if idx >= len(tracks):
                if player.get("follow") == "similar" and tracks:
                    seed = str(getattr(tracks[-1], "id", "") or "")
                    player["follow"] = ""
                if not seed:
                    player["stopped"] = True
                    player["paused"] = False
                    return
        if seed:
            if not continue_similar(gen, person, seed):
                return
            continue
        with play_lock:
            if player["gen"] != gen:
                return
            idx = player["index"]
            tracks = player["tracks"]
            if idx >= len(tracks):
                player["stopped"] = True
                player["paused"] = False
                return
            track = tracks[idx]
            batch = player["batch_id"]
        try:
            url = track_url(track)
        except Exception as exc:
            log("track fail %s" % type(exc).__name__)
            url = None
        if not url:
            with play_lock:
                if player["gen"] == gen and player["index"] == idx:
                    player["index"] += 1
            continue
        title, artist, plain, mark = track_names(track)
        with play_lock:
            if player["gen"] != gen:
                return
            player["now_title"] = title
            player["now_artist"] = artist
            player["now_id"] = plain
            player["now_mark"] = mark
            player["lyrics"] = ""
            player["lyrics_none"] = False
            player["started"] = time.time()
            player["stopped"] = False
            player["paused"] = False
        threading.Thread(
            target=fill_lyrics, args=(gen, idx, person, plain), daemon=True
        ).start()
        src = fetch_track(url)
        with play_lock:
            if player["gen"] != gen:
                return
        proc = start_stream(src)
        if kind == "wave" and plain:
            threading.Thread(
                target=wave_event, args=(person, "start", plain, batch, 0), daemon=True
            ).start()
        with play_lock:
            if player["gen"] != gen:
                proc.stop()
                return
            player["proc"] = proc
            player["paused"] = False
        proc.wait()
        length = track_seconds(track)
        log("track end at %ds of %ds%s" % (int(proc.played), int(length), " cut" if proc.cut else ""))
        retries = 0
        while not proc.cut and retries < 3 and (
            (length and proc.played < length - 5) or (proc.failed and not length)
        ):
            with play_lock:
                if player["gen"] != gen or player["index"] != idx or player["manual"] or player["proc"] is not proc:
                    break
            retries += 1
            log("stream resume %d at %ds of %ds" % (retries, int(proc.played), int(length)))
            time.sleep(1)
            if src.startswith("http") or not os.path.exists(src):
                try:
                    url = track_url(track)
                except Exception as exc:
                    log("track fail %s" % type(exc).__name__)
                    break
                if not url:
                    break
                src = fetch_track(url)
            with play_lock:
                if player["gen"] != gen or player["proc"] is not proc:
                    return
            again = start_stream(src, proc.played)
            with play_lock:
                if player["gen"] != gen or player["proc"] is not proc:
                    again.stop()
                    return
                player["proc"] = again
                if player["paused"] or player.get("ducked"):
                    again.pause()
            proc = again
            proc.wait()
        with play_lock:
            if player["proc"] is proc:
                player["proc"] = None
            if player["gen"] != gen:
                return
            manual = player["manual"]
            player["manual"] = False
            started = player["started"] or time.time()
            if not manual and player["index"] == idx:
                player["index"] += 1
                finish = kind == "wave" and plain
            else:
                finish = False
        if finish:
            wave_event(person, "finish", plain, batch, max(0.0, time.time() - started))


def playing_same(person_id, kind, station=""):
    """Этот плейлист уже звучит. Повторное «включи» не начинает песню сначала."""
    with play_lock:
        proc = player["proc"]
        alive = proc is not None and proc.poll() is None
        same = (not station) or player.get("station") == station
        if (
            player["person"] == person_id
            and player["kind"] == str(kind)
            and same
            and alive
            and not player["stopped"]
        ):
            return ("paused" if player["paused"] else "playing"), player["title"] or ""
    return "", ""


def begin(person_id, kind):
    state, title = playing_same(person_id, kind, WAVE if str(kind) == "wave" else "")
    if state == "playing":
        log("playlist keep %s" % (title or kind))
        return True, title
    if state == "paused":
        ctrl("resume")
        log("playlist resume %s" % (title or kind))
        return True, title
    client = client_for(person_id)
    if client is None:
        return False, ""
    pending = []
    batch = ""
    station = ""
    try:
        if kind == "wave":
            tracks, title, batch = open_wave(client)
            station = WAVE
        elif kind == "likes":
            tracks, title, pending = open_likes(client)
        else:
            tracks, title = collect_tracks(person_id, kind)
    except Exception as exc:
        log("begin %s" % type(exc).__name__)
        return False, ""
    if not tracks:
        return False, title
    follow = "" if str(kind) == "wave" else "similar"
    return begin_tracks(person_id, tracks, title, str(kind), pending, batch, station, follow)


def begin_tracks(person_id, tracks, title, kind, pending=None, batch="", station="", follow=""):
    if not tracks:
        return False, title
    with play_lock:
        if getattr(request_context, "epoch", request_epoch) != request_epoch:
            log("player port=%s cancelled=stale" % PORT)
            return False, ""
        if getattr(request_context, "ambient", False):
            follow = ""
        log("player port=%s begin=%s follow=%s" % (PORT, kind, follow or "none"))
        player["gen"] += 1
        gen = player["gen"]
        kill_player()
        player["tracks"] = tracks
        player["pending"] = pending or []
        player["index"] = 0
        player["person"] = person_id
        player["title"] = title
        player["kind"] = str(kind)
        player["station"] = station
        player["batch_id"] = batch
        player["follow"] = follow
        player["paused"] = False
        player["stopped"] = False
        player["manual"] = False
        player["now_title"] = ""
        player["now_artist"] = ""
        player["now_id"] = ""
        player["now_mark"] = ""
        player["lyrics"] = ""
        thread = threading.Thread(target=play_loop, args=(gen,), daemon=True)
        player["thread"] = thread
    set_active(person_id)
    thread.start()
    return True, title


def continue_similar(gen, person, seed):
    """После трека, альбома, чарта или плейлиста — волна от последнего трека."""
    client = client_for(person)
    station = "track:%s" % seed
    got, batch = [], ""
    if client is not None and seed:
        try:
            got, _title, batch = open_rotor(client, station, "")
        except Exception as exc:
            log("similar %s" % type(exc).__name__)
            got = []
        if not got:
            try:
                got, _title, batch = open_rotor(client, WAVE, "Моя волна")
                station = WAVE
            except Exception as exc:
                log("similar %s" % type(exc).__name__)
                got = []
    with play_lock:
        if player["gen"] != gen:
            return False
        if not got:
            player["stopped"] = True
            player["paused"] = False
            return False
        player["tracks"] = got
        player["index"] = 0
        player["kind"] = "wave"
        player["station"] = station
        player["batch_id"] = batch
        player["follow"] = ""
        if station == WAVE:
            player["title"] = "Моя волна"
    return True


def begin_rotor(person_id, station, title):
    state, have = playing_same(person_id, "wave", station)
    if state == "playing":
        log("playlist keep %s" % (have or title))
        return True, have or title
    if state == "paused":
        ctrl("resume")
        log("playlist resume %s" % (have or title))
        return True, have or title
    client = client_for(person_id)
    if client is None:
        return False, ""
    try:
        tracks, title, batch = open_rotor(client, station, title)
    except Exception as exc:
        log("begin %s" % type(exc).__name__)
        return False, ""
    if not tracks:
        return False, title
    return begin_tracks(person_id, tracks, title, "wave", batch=batch, station=station, follow="")


def kept(person_id, kind, station=""):
    state, title = playing_same(person_id, kind, station)
    if state == "playing":
        log("playlist keep %s" % (title or kind))
        return True, title
    if state == "paused":
        ctrl("resume")
        log("playlist resume %s" % (title or kind))
        return True, title
    return False, ""


def tracks_of(playlist):
    if hasattr(playlist, "fetch_tracks"):
        try:
            playlist.fetch_tracks()
        except Exception as exc:
            log("playlist %s" % type(exc).__name__)
    found = []
    for short in getattr(playlist, "tracks", None) or []:
        track = getattr(short, "track", None) or short
        if track is not None and getattr(track, "id", None):
            found.append(track)
    return found


def open_chart(person_id):
    same, title = kept(person_id, "chart")
    if same:
        return True, title, ""
    client = client_for(person_id)
    if client is None:
        return False, "", "плейлист не найден"
    info = client.chart()
    chart = getattr(info, "chart", None) if info is not None else None
    items = getattr(chart, "tracks", None) if chart is not None else None
    tracks = usable_tracks(getattr(item, "track", None) for item in (items or []))
    if not tracks:
        return False, "", "не нашёл"
    ok, shown = begin_tracks(person_id, tracks, "Чарт", "chart", follow="similar")
    return ok, shown or "Чарт", "" if ok else "в списке пусто"


def album_kind(album, full=None):
    for item in (full, album):
        kind = str(getattr(item, "type", "") or getattr(item, "meta_type", "") or "")
        if kind:
            return kind
    return "album"


def open_album(person_id, client, album, query=""):
    full = client.albums_with_tracks(album.id)
    tracks = []
    for volume in getattr(full, "volumes", None) or []:
        tracks.extend(usable_tracks(volume))
    if not tracks:
        return False, "", "не нашёл"
    title = str(getattr(full, "title", "") or getattr(album, "title", "") or "")
    kind = album_kind(album, full)
    digits = [word for word in query_words(query) if word.isdigit()]
    if digits:
        hits = [track for track in tracks
                if any(digit in title_tokens(getattr(track, "title", "") or "") for digit in digits)]
        if len(hits) == 1:
            return play_named_track(person_id, hits[0], query or title)
    follow = "" if kind in ("audiobook", "podcast") else "similar"
    ok, shown = begin_tracks(person_id, tracks, title, "album", follow=follow)
    return ok, shown, "" if ok else "не нашёл"


def artist_popular(client, artist):
    tracks = []
    try:
        info = client.artists_brief_info(artist.id)
        tracks = usable_tracks(getattr(info, "popular_tracks", None) if info is not None else None)
    except Exception as exc:
        log("artist %s" % type(exc).__name__)
    if not tracks:
        page = client.artists_tracks(artist.id, page=0, page_size=25)
        tracks = usable_tracks(getattr(page, "tracks", None) if page is not None else None)
    return tracks, str(getattr(artist, "name", "") or "")


def play_artist(person_id, client, artist, query):
    tracks, title = artist_popular(client, artist)
    name = title or str(getattr(artist, "name", "") or query)
    log("artist tracks %s" % name[:40])
    if not tracks:
        return False, "", "не нашёл"
    ok, shown = begin_tracks(person_id, tracks, name, "artist")
    return ok, shown, "" if ok else "не нашёл"


def match_artist(client, query):
    for q in search_names(query):
        found = client.search(q, type_="artist")
        bucket = getattr(found, "artists", None) if found is not None else None
        artists = list(getattr(bucket, "results", None) or [])
        for artist in artists[:8]:
            name = getattr(artist, "name", "") or ""
            if name_close(query, name) or name_close(q, name):
                return artist
        if artists and name_close(query, getattr(artists[0], "name", "") or ""):
            return artists[0]
    return None


SONG_SKIP = {
    "песню", "песня", "песни", "песен", "трек", "трека", "треки",
    "группа", "группы", "группу", "исполнителя", "исполнитель", "артиста", "артист",
}


def query_words(query):
    """Слова запроса без «включи» и без «песню/группа». Короткие числа вроде «25» остаются."""
    skip = set(FILLER) | SONG_SKIP
    words = []
    for word in folded(query).split():
        if word in skip:
            continue
        if len(word) >= 3 or word.isdigit():
            words.append(word)
    return words


def title_words(query, artist_name):
    """Слова запроса, которые не входят в имя исполнителя."""
    parts = [word for word in folded(artist_name).split() if len(word) >= 2]
    return [word for word in query_words(query) if not any(name_close(word, part) for part in parts)]


def play_named_track(person_id, track, query):
    title, artist, _plain, _mark = track_names(track)
    label = "%s — %s" % (artist, title) if artist and title else (title or query)
    follow = "" if yse_route.ambient(query) else "similar"
    ok, shown = begin_tracks(person_id, [track], label, "track", follow=follow)
    return ok, shown, "" if ok else "не нашёл"


def track_covers(track, words):
    title, who, _plain, _mark = track_names(track)
    blob = folded("%s %s" % (who, title))
    return blob, all(word in blob for word in words)


def title_tokens(title):
    """Слова названия без хвоста в скобках: версия не обязана звучать в запросе."""
    core = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", title or "")
    return [word for word in clean_title(core).split() if len(word) >= 3 or word.isdigit()]


def item_fields(item, kind):
    if kind == "track":
        title, who, _plain, _mark = track_names(item)
        version = str(getattr(item, "version", "") or "")
        albums = getattr(item, "albums", None) or []
        album = " ".join(str(getattr(row, "title", "") or "") for row in albums)
        return title, who, version, album
    title = str(getattr(item, "title", "") or getattr(item, "name", "") or "")
    names = []
    for artist in getattr(item, "artists", None) or []:
        name = getattr(artist, "name", "") or ""
        if name:
            names.append(name)
    return title, ", ".join(names), str(getattr(item, "version", "") or ""), ""


def has_token(word, bag):
    return any(word == item or name_close(word, item) for item in bag)


def search_rows(found, attr):
    bucket = getattr(found, attr, None) if found is not None else None
    rows = getattr(bucket, "results", None)
    return list(rows) if isinstance(rows, (list, tuple)) else []


def named_media_score(query, item, kind):
    """Запрос называет произведение: слова названия есть в фразе или фраза целиком внутри названия."""
    words = query_words(query)
    if not words or item is None or not getattr(item, "id", None):
        return None
    title, who, version, album = item_fields(item, kind)
    core = title_tokens(title)
    ident = []
    for part in (title, who, version, album):
        ident.extend(word for word in clean_title(part).split() if len(word) >= 3 or word.isdigit())
    if not ident:
        return None
    title_ident = []
    for part in (title, version, album):
        title_ident.extend(word for word in clean_title(part).split() if len(word) >= 3 or word.isdigit())
    core_hit = [word for word in core if has_token(word, words)]
    query_hit = [word for word in words if has_token(word, ident)]
    artist = title_tokens(who)
    artist_named = bool(artist) and all(has_token(word, words) for word in artist)
    leftover = [word for word in words if not has_token(word, ident)]
    core_named = bool(core) and len(core_hit) == len(core)
    # Имя исполнителя само по себе не делает случайный его трек названным произведением.
    query_named = bool(title_ident) and all(has_token(word, title_ident) for word in words)
    if not (core_named or query_named):
        return None
    if len(words) == 1 and not core_named and not artist_named:
        if not (len(core) == 1 and has_token(words[0], core)):
            return None
    full_bag = []
    for part in (title, version, album):
        full_bag.extend(word for word in clean_title(part).split() if len(word) >= 2 or word.isdigit())
    leftover_hit = sum(1 for word in leftover if has_token(word, full_bag) or has_token(word, ident))
    return (1 if artist_named else 0, len(core_hit), len(query_hit), leftover_hit, -len(leftover), -len(core))


def query_variants(query):
    """Полный запрос и тот же набор без одного слова: лишнее слово версии не должно прятать название."""
    words = query_words(query)
    found = []
    for item in (query, " ".join(words)):
        item = " ".join((item or "").split())
        if item and item not in found:
            found.append(item)
    if len(words) >= 3:
        for index in range(len(words)):
            item = " ".join(words[:index] + words[index + 1:])
            if item and item not in found:
                found.append(item)
    return found


def pick_named_media(client, query):
    """Ищем названный трек, альбом или аудиокнигу. Плейлист по обрывку запроса не берём."""
    ranked = []
    seen = set()

    def consider(kind, item, order):
        key = (kind, str(getattr(item, "id", "") or ""))
        if not key[1] or key in seen:
            return
        seen.add(key)
        score = named_media_score(query, item, kind)
        if score is not None:
            ranked.append((score, -order, kind, item))

    order = 0
    for variant in query_variants(query):
        try:
            found = client.search(variant)
        except Exception as exc:
            log("search %s" % type(exc).__name__)
            found = None
        best = getattr(found, "best", None) if found is not None else None
        best_kind = str(getattr(best, "type", "") or "")
        best_item = getattr(best, "result", None) if best is not None else None
        if best_kind in ("track", "album", "podcast") and best_item is not None:
            consider("album" if best_kind == "podcast" else best_kind, best_item, order)
            order += 1
        for row in search_rows(found, "tracks")[:8]:
            consider("track", row, order)
            order += 1
        for kind, attr in (("track", "tracks"), ("album", "albums"), ("album", "podcasts")):
            try:
                typed = client.search(variant, type_="podcast" if attr == "podcasts" else kind)
            except Exception as exc:
                log("search %s" % type(exc).__name__)
                continue
            for row in search_rows(typed, attr)[:8]:
                consider(kind, row, order)
                order += 1
    if not ranked:
        return None
    ranked.sort(reverse=True)
    _score, _order, kind, item = ranked[0]
    return kind, item


def play_named_media(person_id, client, hit, query):
    kind, item = hit
    if kind == "track":
        return play_named_track(person_id, item, query)
    return open_album(person_id, client, item, query)


def pick_holiday_playlist(client, theme, query):
    found = client.search(query, type_="playlist")
    ranked = []
    for item in list(getattr(getattr(found, "playlists", None), "results", None) or [])[:12]:
        title = folded(getattr(item, "title", "") or "")
        if not title:
            continue
        if any(stem in title for stem in HOLIDAY_TITLE[theme]):
            ranked.append((0, item))
        elif any(stem in title for stem in HOLIDAY_FALLBACK[theme]):
            ranked.append((1, item))
    ranked.sort(key=lambda row: row[0])
    return ranked[0][1] if ranked else None


def open_holiday(person_id, client, query):
    theme = holiday_theme(query)
    playlist = pick_holiday_playlist(client, theme, query)
    if playlist is None:
        return False, "", "не нашёл"
    title = str(getattr(playlist, "title", "") or query)
    tracks = tracks_of(playlist)
    if not tracks:
        return False, "", "не нашёл"
    log("holiday %s %s" % (theme, title[:40]))
    ok, shown = begin_tracks(person_id, tracks, title, "plist", follow="similar")
    return ok, shown, "" if ok else "не нашёл"


def pick_purpose_playlist(client, query):
    found = client.search(query)
    best = getattr(found, "best", None) if found is not None else None
    kind = str(getattr(best, "type", "") or "")
    result = getattr(best, "result", None) if best is not None else None
    if kind == "playlist" and result is not None and purpose_covers(getattr(result, "title", "") or "", query):
        return result
    ranked = []
    for item in list(getattr(getattr(found, "playlists", None), "results", None) or [])[:12]:
        if purpose_covers(getattr(item, "title", "") or "", query):
            ranked.append(item)
    if ranked:
        return ranked[0]
    typed = client.search(query, type_="playlist")
    for item in list(getattr(getattr(typed, "playlists", None), "results", None) or [])[:12]:
        if purpose_covers(getattr(item, "title", "") or "", query):
            return item
    return None


def open_purpose(person_id, client, query):
    playlist = pick_purpose_playlist(client, query)
    if playlist is None:
        return False, "", "не нашёл"
    title = str(getattr(playlist, "title", "") or query)
    tracks = tracks_of(playlist)
    if not tracks:
        return False, "", "не нашёл"
    log("purpose %s" % title[:40])
    ok, shown = begin_tracks(person_id, tracks, title, "plist", follow="similar")
    return ok, shown, "" if ok else "не нашёл"


def best_named_track(client, name):
    """Если те же слова — название песни, не брать одноимённого исполнителя."""
    hit = pick_named_media(client, name)
    if hit and hit[0] == "track":
        return hit[1]
    return None


def open_search(person_id, query):
    client = client_for(person_id)
    if client is None:
        return False, "", "плейлист не найден"
    if yse_route.ambient(query):
        result = client.search(query, type_="track")
        names = query_words(query)
        for track in (getattr(getattr(result, "tracks", None), "results", None) or [])[:10]:
            if names and getattr(track, "id", None) and track_covers(track, names)[1]:
                return play_named_track(person_id, track, query)
        return False, "", "не нашёл"
    if holiday_theme(query):
        return open_holiday(person_id, client, query)
    purpose = bool(purpose_query(query))
    if purpose:
        opened = open_purpose(person_id, client, query)
        if opened[0]:
            return opened
    artist = None if purpose else match_artist(client, query)
    extra = title_words(query, getattr(artist, "name", "") or "") if artist is not None else []
    if artist is not None and not extra:
        return play_artist(person_id, client, artist, query)
    hit = pick_named_media(client, query)
    if hit:
        log("named %s" % hit[0])
        return play_named_media(person_id, client, hit, query)
    if extra:
        return False, "", "не нашёл"
    found = client.search(query)
    best = getattr(found, "best", None) if found is not None else None
    kind = str(getattr(best, "type", "") or "")
    result = getattr(best, "result", None) if best is not None else None
    words = query_words(query)
    log("search %s best %s" % (query[:40], kind or "none"))
    if kind == "artist" and result is not None and getattr(result, "id", None):
        if title_words(query, getattr(result, "name", "") or ""):
            return False, "", "не нашёл"
        return play_artist(person_id, client, result, query)
    if kind == "track" and result is not None and getattr(result, "id", None):
        _blob, ok = track_covers(result, words)
        if words and not ok:
            return False, "", "не нашёл"
        return play_named_track(person_id, result, query)
    if kind == "album" and result is not None and getattr(result, "id", None):
        album_title = folded(str(getattr(result, "title", "") or ""))
        if words and not all(word in album_title for word in words):
            return False, "", "не нашёл"
        return open_album(person_id, client, result)
    if kind == "playlist" and result is not None:
        title = str(getattr(result, "title", "") or query)
        if words and not all(word in folded(title) for word in words):
            return False, "", "не нашёл"
        tracks = tracks_of(result)
        if tracks:
            ok, shown = begin_tracks(person_id, tracks, title, "plist", follow="similar")
            return ok, shown, "" if ok else "не нашёл"
    if kind:
        return False, "", "не нашёл"
    bucket = getattr(found, "tracks", None) if found is not None else None
    tracks = list(getattr(bucket, "results", None) or [])
    if tracks and getattr(tracks[0], "id", None):
        blob, ok = track_covers(tracks[0], words)
        if words and ok:
            log("track %s" % blob[:40])
            return play_named_track(person_id, tracks[0], query)
    return False, "", "не нашёл"


def exact_artist(person_id, body):
    """Без явного музыкального объекта не искать похожие треки или плейлисты."""
    name = artist_query(body)
    if (not name or len(name) < 3 or yse_route.intent(body) != "command" or
            yse_route.leading_verb(body) not in {"включи", "включите", "запусти", "запустите"}):
        return False, "", "уточните"
    client = client_for(person_id)
    if client is None:
        return False, "", "плейлист не найден"
    found = client.search(name)
    best = getattr(found, "best", None) if found is not None else None
    best_kind = str(getattr(best, "type", "") or "")
    best_item = getattr(best, "result", None) if best is not None else None
    if best_kind == "track" and best_item is not None and named_media_score(name, best_item, "track"):
        title, who, version, album = item_fields(best_item, "track")
        ident = []
        title_ident = []
        for part in (title, who, version, album):
            ident.extend(word for word in clean_title(part).split() if len(word) >= 3 or word.isdigit())
        for part in (title, version, album):
            title_ident.extend(word for word in clean_title(part).split() if len(word) >= 3 or word.isdigit())
        words = query_words(name)
        leftover = [word for word in words if not has_token(word, ident)]
        artist_named = bool(title_tokens(who)) and all(has_token(word, words) for word in title_tokens(who))
        query_named = bool(title_ident) and all(has_token(word, title_ident) for word in words)
        if query_named or not leftover or artist_named:
            return play_named_track(person_id, best_item, name)
    result = client.search(name, type_="artist")
    artists = getattr(getattr(result, "artists", None), "results", None) or []
    hits = [a for a in artists if clean_title(getattr(a, "name", "")) == clean_title(name)]
    if len(hits) == 1:
        return play_artist(person_id, client, hits[0], name)
    hit = pick_named_media(client, name)
    if hit:
        return play_named_media(person_id, client, hit, name)
    return False, "", "уточните"


def typed_search(person_id, mode, query, choices=None):
    """Явное «песню/альбом/группу» не заменяем лучшим совпадением другого типа."""
    client = client_for(person_id)
    if client is None:
        return False, "", "плейлист не найден"
    if mode == "artist":
        artist = match_artist(client, query)
        return play_artist(person_id, client, artist, query) if artist else (False, "", "не нашёл")
    if mode == "public_playlist":
        result = client.search(query, type_="playlist")
        for item in (getattr(getattr(result, "playlists", None), "results", None) or [])[:10]:
            if clean_title(item.title) == query:
                tracks = tracks_of(item)
                if tracks:
                    ok, shown = begin_tracks(person_id, tracks, item.title, "plist", follow="similar")
                    return ok, shown, "" if ok else "не нашёл"
        return False, "", "playlist_missing"
    result = client.search(query, type_=mode)
    items = getattr(getattr(result, mode + "s", None), "results", None) or []
    words = clean_title(query).split()
    candidates = []
    for item in items[:10]:
        if not getattr(item, "id", None):
            continue
        title, artist, _, _ = track_names(item)
        tokens = clean_title(title + " " + artist).split()
        if words and all(w in tokens for w in words):
            if mode == "album":
                return open_album(person_id, client, item)
            return play_named_track(person_id, item, query)
        if mode == "track" and choices is not None and title and artist:
            # Не включать наугад первый результат. Варианты только от названного исполнителя.
            name = clean_title(artist).split()
            if name and all(word in words for word in name) and set(words) - set(name):
                candidate = {"artist": artist, "title": title}
                if candidate not in candidates and len(title) <= 70 and len(artist) <= 70:
                    candidates.append(candidate)
    if candidates:
        choices.extend(candidates[:2])
        return False, "", "track_choice"
    return False, "", "не нашёл"


RADIO_DROP = {"радио", "радиостанция", "радиостанции", "радиостанцию", "fm", "фм", "radio", "station"}
_radio_cache = {"at": 0.0, "region": "", "rows": []}


def radio_norm(text):
    text = folded(text)
    text = re.sub(r"[^0-9a-zа-я\s-]", " ", text)
    words = [word for word in text.replace("-", " ").split() if word not in RADIO_DROP]
    return " ".join(words)


def radio_forms(text):
    base = radio_norm(text)
    forms = {base, latin_query(base), latin_query(base).replace(" ", "")}
    compact = radio_norm(latin_query(base))
    if compact:
        forms.add(compact)
        forms.add(compact.replace(" ", ""))
    return {item for item in forms if item}


def radio_score(query, name, slug=""):
    wanted = radio_forms(query)
    known = radio_forms(name) | radio_forms((slug or "").replace("-", " "))
    if not wanted or not known:
        return 0
    if wanted & known:
        return 3
    for left in wanted:
        for right in known:
            if len(left) >= 4 and len(right) >= 4 and (left in right or right in left):
                return 2
    return 0


def radio_best(query, rows, name_key="name", slug_key="slug"):
    best = None
    score = 0
    for row in rows or []:
        current = radio_score(query, row.get(name_key) or "", row.get(slug_key) or "")
        if current > score:
            best, score = row, current
    return best if score else None


def radio_json(url, token="", timeout=12):
    headers = {"Accept": "application/json", "User-Agent": "yse-home/1.0"}
    if token:
        headers["Authorization"] = "OAuth " + token
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def yandex_radio_region(token):
    try:
        data = radio_json("https://api.music.yandex.net/radio/v1/user/region", token)
    except (OSError, ValueError, TypeError):
        return "osinniki"
    if isinstance(data, dict):
        region = data.get("region") if isinstance(data.get("region"), dict) else data
        slug = str((region or {}).get("slug") or data.get("slug") or "")
        if slug:
            return slug
    return "osinniki"


def yandex_radio_stations(token):
    now = time.time()
    region = yandex_radio_region(token)
    if _radio_cache["rows"] and _radio_cache["region"] == region and now - _radio_cache["at"] < 600:
        return _radio_cache["rows"]
    rows = []
    cont = ""
    for _page in range(12):
        url = "https://api.music.yandex.net/radio/v1/stations?userRegion=%s" % urllib.parse.quote(region)
        if cont:
            url += "&continueFrom=%s" % urllib.parse.quote(cont)
        data = radio_json(url, token)
        rows.extend(data.get("stations") or data.get("items") or [])
        if not data.get("hasNext"):
            break
        cont = data.get("continueFrom") or ""
        if not cont:
            break
    _radio_cache.update(at=now, region=region, rows=rows)
    return rows


def yandex_radio_stream(token, station):
    region = _radio_cache.get("region") or yandex_radio_region(token)
    slug = station.get("slug") or ""
    stream = station.get("userDefaultStreamSlug") or ""
    if not stream:
        streams = station.get("streams") or []
        stream = (streams[0] or {}).get("slug") if streams else ""
    if not slug or not stream:
        detail = radio_json(
            "https://api.music.yandex.net/radio/v1/stations/%s?userRegion=%s"
            % (urllib.parse.quote(slug), urllib.parse.quote(region)),
            token,
        )
        stream = detail.get("userDefaultStreamSlug") or stream
        slug = detail.get("slug") or slug
    if not slug or not stream:
        return ""
    data = radio_json(
        "https://api.music.yandex.net/radio/v1/stations/%s/streams/%s/url?userRegion=%s"
        % (urllib.parse.quote(slug), urllib.parse.quote(stream), urllib.parse.quote(region)),
        token,
    )
    return str(data.get("url") or "")


def hls_candidates(url):
    found = []
    for item in (url,):
        if item and item not in found:
            found.append(item)
    path = urllib.parse.urlparse(url or "")
    if path.path.endswith(".m3u8"):
        folder = path.path.rsplit("/", 1)[0]
        for name in ("master.m3u8", "hi.m3u8"):
            alt = urllib.parse.urlunparse((path.scheme, path.netloc, folder + "/" + name, "", "", ""))
            if alt not in found:
                found.append(alt)
    return found


def stream_alive(url):
    if not url or not url.startswith("http"):
        return False
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            if getattr(resp, "status", 200) != 200:
                return False
            head = resp.read(64)
    except (OSError, ValueError):
        return False
    if not head:
        return False
    text = head.lstrip()[:15].lower()
    if text.startswith(b"<!doctype") or text.startswith(b"<html") or text.startswith(b"{") or text.startswith(b"["):
        return False
    return True


def playable_stream(url):
    for candidate in hls_candidates(url):
        if stream_alive(candidate):
            return candidate
    return ""


def radio_browser_rows(query):
    rows = []
    seen = set()
    for name in search_names(query):
        url = "https://de1.api.radio-browser.info/json/stations/search?limit=20&hidebroken=false&name=%s" % (
            urllib.parse.quote(name)
        )
        try:
            found = radio_json(url, timeout=10)
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(found, list):
            continue
        for row in found:
            key = row.get("stationuuid") or row.get("url")
            if key and key not in seen:
                seen.add(key)
                rows.append(row)
    local = [row for row in rows if str(row.get("countrycode") or "").upper() == "BY"]
    pool = local or rows
    pool.sort(key=lambda row: (0 if row.get("lastcheckok") else 1, -(row.get("votes") or 0)))
    return pool


def icecast_stream(homepage, query):
    host = urllib.parse.urlparse(homepage or "").hostname or ""
    if not host:
        return ""
    try:
        data = radio_json("http://%s:8000/status-json.xsl" % host, timeout=6)
    except (OSError, ValueError, TypeError):
        return ""
    sources = ((data.get("icestats") or {}).get("source") or [])
    if isinstance(sources, dict):
        sources = [sources]
    best = ""
    score = 0
    for source in sources:
        listen = str(source.get("listenurl") or "")
        mount = urllib.parse.urlparse(listen).path.strip("/")
        current = max(
            radio_score(query, source.get("server_name") or "", mount),
            radio_score(query, source.get("server_name") or "", ""),
        )
        if current > score and stream_alive(listen):
            best, score = listen, current
    return best


def resolve_radio(person_id, query):
    """Сначала каталог Яндекс Радио, затем открытый каталог станций. Поиск треков сюда не входит."""
    token = person_token(person_id)
    if token:
        try:
            station = radio_best(query, yandex_radio_stations(token))
            if station:
                url = playable_stream(yandex_radio_stream(token, station))
                if url:
                    return station.get("name") or query, url
        except Exception as exc:
            log("radio yandex %s" % type(exc).__name__)
    for row in radio_browser_rows(query):
        if radio_score(query, row.get("name") or "", "") < 2:
            continue
        url = playable_stream(row.get("url_resolved") or row.get("url") or "")
        if not url:
            url = icecast_stream(row.get("homepage") or "", query)
        if url:
            title = (row.get("name") or query).strip()
            return title, url
    return "", ""


def radio_loop(gen):
    while True:
        with play_lock:
            if player["gen"] != gen:
                return
            url = player.get("url") or ""
            stopped = player["stopped"]
        if stopped or not url:
            return
        proc = start_stream(url)
        with play_lock:
            if player["gen"] != gen:
                proc.stop()
                return
            player["proc"] = proc
            player["paused"] = False
            player["stopped"] = False
            if player.get("ducked"):
                proc.pause()
        proc.wait()
        with play_lock:
            if player["proc"] is proc:
                player["proc"] = None
            if player["gen"] != gen or player["stopped"]:
                return
            manual = player["manual"]
            player["manual"] = False
        if manual:
            continue
        log("radio resume")
        time.sleep(1)


def begin_radio(person_id, title, url):
    with play_lock:
        if getattr(request_context, "epoch", request_epoch) != request_epoch:
            log("player port=%s cancelled=stale" % PORT)
            return False, ""
        log("player port=%s begin=radio" % PORT)
        player["gen"] += 1
        gen = player["gen"]
        kill_player()
        player["tracks"] = []
        player["pending"] = []
        player["index"] = 0
        player["person"] = person_id
        player["title"] = title
        player["kind"] = "radio"
        player["station"] = ""
        player["batch_id"] = ""
        player["follow"] = ""
        player["url"] = url
        player["paused"] = False
        player["stopped"] = False
        player["manual"] = False
        player["now_title"] = title
        player["now_artist"] = ""
        player["now_id"] = ""
        player["now_mark"] = ""
        player["lyrics"] = ""
        thread = threading.Thread(target=radio_loop, args=(gen,), daemon=True)
        player["thread"] = thread
    set_active(person_id)
    thread.start()
    return True, title


def open_radio(person_id, query):
    if not query:
        return False, "", "radio_name"
    title, url = resolve_radio(person_id, query)
    if not url:
        log("radio miss %s" % query[:40])
        return False, "", "radio_missing"
    log("radio %s" % title[:40])
    return begin_radio(person_id, title, url) + ("",)


def open_phrase(person_id, body, choices=None):
    if yse_route.intent(body) in ("deny", "question") or yse_route.OFF.match(yse_route.command_verb(body)):
        return False, "", "уточните"
    # Для прямых объектов лента и перечень плейлистов не нужны.
    direct = yse_route.music_request(body)[0] in ("likes", "wave", "chart", "station", "track", "album", "artist", "radio")
    rows = [] if direct or phrase_text(body) == "мне нравится" else playlist_rows(person_id)
    if rows is None:
        return False, "", "плейлист не найден"
    mode, value, title = classify_phrase(body, rows)
    log("pick %s" % mode)
    if mode == "missing":
        return False, "", "playlist_missing"
    if mode in ("track", "album", "artist", "public_playlist"):
        return typed_search(person_id, mode, value, choices)
    if mode == "wave":
        ok, shown = begin_rotor(person_id, value or WAVE, title or "Моя волна")
        return ok, shown, "" if ok else "не нашёл"
    if mode == "rotor":
        ok, shown = begin_rotor(person_id, value, title or value)
        return ok, shown, "" if ok else "не нашёл"
    if mode == "likes":
        ok, shown = begin(person_id, "likes")
        return ok, shown, "" if ok else ("в списке пусто" if shown else "service")
    if mode == "playlist":
        ok, shown = begin(person_id, value)
        return ok, shown, "" if ok else "в списке пусто"
    if mode == "chart":
        return open_chart(person_id)
    if mode == "radio":
        return open_radio(person_id, value)
    if mode == "search":
        return open_search(person_id, value)
    return False, "", "не нашёл"


def end_duck_locked(resume):
    global duck_token
    if not player.get("ducked"):
        return False
    player["ducked"] = False
    duck_token += 1
    proc = player["proc"]
    alive = proc is not None and proc.poll() is None
    if resume and alive and not player["paused"]:
        if hasattr(proc, "resume"):
            proc.resume()
        else:
            os.killpg(proc.pid, signal.SIGCONT)
    return True


def duck_down():
    global duck_token
    with play_lock:
        proc = player["proc"]
        alive = proc is not None and proc.poll() is None
        if player["stopped"] or not alive:
            return False
        if player["paused"] and not player.get("ducked"):
            return False
        if not player.get("ducked"):
            if hasattr(proc, "pause"):
                proc.pause()
            else:
                os.killpg(proc.pid, signal.SIGSTOP)
            player["ducked"] = True
        duck_token += 1
        token = duck_token
    timer = threading.Timer(5.0, duck_finish, args=(token,))
    timer.daemon = True
    timer.start()
    log("duck")
    return True


def duck_finish(token):
    global duck_token
    with play_lock:
        if token != duck_token or not player.get("ducked"):
            return
        player["ducked"] = False
        duck_token += 1
        proc = player["proc"]
        alive = proc is not None and proc.poll() is None
        if alive and not player["paused"]:
            if hasattr(proc, "resume"):
                proc.resume()
            else:
                os.killpg(proc.pid, signal.SIGCONT)
    log("duck up")


def duck_hold(seconds=5.0):
    """Не включать музыку сразу: ещё seconds секунд после конца ответа."""
    global duck_token
    with play_lock:
        if not player.get("ducked"):
            return False
        duck_token += 1
        token = duck_token
    timer = threading.Timer(seconds, duck_finish, args=(token,))
    timer.daemon = True
    timer.start()
    log("duck hold %.0f" % seconds)
    return True


def duck_cancel(resume):
    with play_lock:
        return end_duck_locked(resume)


def notify_local_stop(client):
    # commandd отправляет только ctrl. Макс сам уведомляет обе службы.
    if os.environ.get("YSE_PLAY") == "http" or client == "127.0.0.1" or client != speaker_ip():
        return
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/v1/stop" % (PORT + 2), data=b"stop", timeout=0.6) as resp:
            resp.read(256)
    except OSError:
        log("talk stop unavailable port=%s" % (PORT + 2))


def ctrl(cmd):
    global request_epoch
    if cmd == "toggle":
        with play_lock:
            paused = bool(player["paused"])
        cmd = "resume" if paused else "pause"
    with play_lock:
        generation = player["gen"]
        if cmd != "stop" and player["stopped"]:
            log("player port=%s ctrl=%s ignored=stopped" % (PORT, cmd))
            return False
        if player["paused"] and cmd in ("next", "prev", "restart"):
            log("player port=%s ctrl=%s ignored=paused" % (PORT, cmd))
            return False
        if cmd != "stop" and (player["proc"] is None or player["proc"].poll() is not None):
            log("player port=%s ctrl=%s ignored=idle" % (PORT, cmd))
            return False
        quiet = player["quiet"]
        player["quiet"] = False
        station = player["station"]
        now_id = player["now_id"]
        batch = player["batch_id"]
        person = player["person"]
        started = player["started"] or 0
    seconds = max(0.0, time.time() - started) if started else 0.0
    if cmd == "next" and station and now_id and not quiet:
        wave_event(person, "skip", now_id, batch, seconds)
    with play_lock:
        if cmd != "stop" and (player["gen"] != generation or player["stopped"] or
                              (player["paused"] and cmd in ("next", "prev", "restart"))):
            return False
        proc = player["proc"]
        alive = proc is not None and proc.poll() is None
        log("player port=%s ctrl=%s alive=%d paused=%d" % (PORT, cmd, alive, player["paused"]))
        if cmd == "pause" and alive:
            end_duck_locked(False)
            if not player["paused"]:
                if hasattr(proc, "pause"):
                    proc.pause()
                else:
                    os.killpg(proc.pid, signal.SIGSTOP)
                player["paused"] = True
            return True
        if cmd in ("play", "resume") and alive and player["paused"]:
            end_duck_locked(False)
            if hasattr(proc, "resume"):
                proc.resume()
            else:
                os.killpg(proc.pid, signal.SIGCONT)
            player["paused"] = False
            player["stopped"] = False
            return True
        if cmd == "stop":
            request_epoch += 1
            end_duck_locked(False)
            player["gen"] += 1
            kill_player()
            player.update(stopped=True, follow="", manual=False, tracks=[], pending=[], index=0,
                          station="", batch_id="", now_id="", now_mark="", now_title="", now_artist="",
                          lyrics="", title="", kind="", started=0.0, url="")
            return True
        if cmd == "restart" and alive:
            player["manual"] = True
            player["paused"] = False
            player["stopped"] = False
            kill_player()
            return True
        if cmd == "next" and alive and (player["tracks"] or player["pending"]):
            end_duck_locked(False)
            player["manual"] = True
            player["index"] = min(player["index"] + 1, len(player["tracks"]))
            player["paused"] = False
            player["stopped"] = False
            kill_player()
            return True
        if cmd == "prev" and alive and player["tracks"]:
            end_duck_locked(False)
            player["manual"] = True
            player["index"] = max(player["index"] - 1, 0)
            player["paused"] = False
            player["stopped"] = False
            kill_player()
            return True
    return False


def mark(cmd, owner=None):
    if cmd not in ("like", "dislike"):
        return False
    with play_lock:
        listener = player["person"]
        person = owner or listener
        generation = player["gen"]
        track_id = player["now_mark"] or player["now_id"]
        plain = player["now_id"]
        station = player["station"]
        batch = player["batch_id"]
        started = player["started"] or 0
    if not person or not track_id:
        return False
    key = (person, track_id, cmd)
    with mark_lock:
        if last_mark["key"] == key and time.monotonic() - last_mark["at"] < 2:
            return True
    duck_cancel(cmd == "like" or person != listener)
    seconds = max(0.0, time.time() - started) if started else 0.0
    try:
        client = client_for(person)
        if client is None:
            return False
        if cmd == "like":
            client.users_likes_tracks_add(track_id)
            try:
                client.users_dislikes_tracks_remove(track_id)
            except Exception:
                pass
        else:
            client.users_dislikes_tracks_add(track_id)
            try:
                client.users_likes_tracks_remove(track_id)
            except Exception:
                pass
    except Exception as exc:
        log("mark %s" % type(exc).__name__)
        return False
    with mark_lock:
        last_mark.update(key=key, at=time.monotonic())
    # Оценка другого слушателя не меняет волну и очередь владельца воспроизведения.
    if person != listener:
        return True
    if station and plain:
        wave_event(person, cmd, plain, batch, seconds)
    if cmd == "dislike":
        with play_lock:
            if player["gen"] != generation or player["now_id"] != plain:
                return True
            player["quiet"] = True
        ctrl("next")
    return True


def now_state():
    with play_lock:
        proc = player["proc"]
        alive = proc is not None and proc.poll() is None
        if alive and player["paused"]:
            state = "pause"
        elif alive:
            state = "play"
        else:
            state = "stop"
        return {
            "state": state,
            "playlist": player["title"] or "",
            "title": player["now_title"] or "",
            "artist": player["now_artist"] or "",
            "kind": player["kind"] or "",
            "lyrics": player["lyrics"] or "",
            "lyrics_none": bool(player.get("lyrics_none")),
            "ducked": bool(player.get("ducked")) or (state == "play" and linux_mix.active()),
        }


def switch_person(person_id):
    with play_lock:
        same = player["person"] == person_id
        proc = player["proc"]
        alive = proc is not None and proc.poll() is None
        if same and alive and player["paused"]:
            if hasattr(proc, "resume"):
                proc.resume()
            else:
                os.killpg(proc.pid, signal.SIGCONT)
            player["paused"] = False
            player["stopped"] = False
            set_active(person_id)
            return
        if alive and not player["paused"]:
            if hasattr(proc, "pause"):
                proc.pause()
            else:
                os.killpg(proc.pid, signal.SIGSTOP)
            player["paused"] = True
    set_active(person_id)


def login_wait(login_id, device_code, interval, deadline):
    from yandex_music import Client

    while time.time() < deadline:
        try:
            token = Client().poll_device_token(device_code)
        except Exception as exc:
            text = str(exc)
            if "authorization_pending" in text:
                token = None
            else:
                with pending_lock:
                    item = pending.get(login_id)
                    if item is not None:
                        item["error"] = "вход не завершился"
                log("login fail")
                return
        if token is not None:
            access = getattr(token, "access_token", "") or ""
            login = ""
            uid = ""
            try:
                ready = Client(access).init()
                if ready.me is not None and ready.me.account is not None:
                    login = ready.me.account.login or ""
                    uid = str(ready.me.account.uid)
            except Exception:
                log("account fail")
            with pending_lock:
                item = pending.get(login_id)
                if item is not None:
                    item["token"] = access
                    item["login"] = login
                    item["uid"] = uid
            return
        time.sleep(max(interval, 2))
    with pending_lock:
        item = pending.get(login_id)
        if item is not None and not item.get("token"):
            item["error"] = "время вышло"


def start_login(name):
    from yandex_music import Client

    code = Client().request_device_code(device_name="Колонка")
    login_id = os.urandom(4).hex()
    interval = int(getattr(code, "interval", 5) or 5)
    expires = int(getattr(code, "expires_in", 300) or 300)
    with pending_lock:
        pending[login_id] = {
            "token": "",
            "login": "",
            "uid": "",
            "name": " ".join((name or "").split())[:40],
            "error": "",
            "user_code": code.user_code,
            "verification_url": code.verification_url,
        }
    threading.Thread(
        target=login_wait,
        args=(login_id, code.device_code, interval, time.time() + expires),
        daemon=True,
    ).start()
    return {
        "id": login_id,
        "user_code": code.user_code,
        "verification_url": code.verification_url,
    }


def take_login(login_id):
    with pending_lock:
        item = pending.get(login_id)
        if item is None:
            return {"ready": "no", "error": "нет такого входа"}
        if item.get("error") and not item.get("token"):
            return {"ready": "no", "error": item["error"]}
        if not item.get("token"):
            return {
                "ready": "no",
                "user_code": item.get("user_code", ""),
                "verification_url": item.get("verification_url", ""),
            }
        body = {
            "ready": "yes",
            "token": item["token"],
            "login": item.get("login", ""),
            "uid": item.get("uid", ""),
        }
        account = {
            "id": login_id,
            "uid": item.get("uid"),
            "name": item.get("name") or "",
            "login": item.get("login") or "",
            "token": item["token"],
        }
        try:
            owner = save_profile(account, login=True)
        except (ValueError, sqlite3.IntegrityError):
            item.update(token="", error="Проверьте имя: один голос соответствует одному аккаунту Яндекса.")
            return {"ready": "no", "error": item["error"]}
        item["token"] = ""
        body["id"] = owner
        if os.environ.get("YSE_PLAY") == "http":
            body.pop("token", None)
        return body


def read_body(handler):
    length = int(handler.headers.get("Content-Length", "0") or 0)
    if length < 0 or length > 4000:
        return ""
    return handler.rfile.read(length).decode("utf-8", "replace") if length else ""


def send(handler, code, payload):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def take_alarm_file(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length < 1000 or length > 8 * 1024 * 1024:
            send(self, 200, {"ok": False, "error": "Файл больше 8 МБ или пустой"})
            return
        data = self.rfile.read(length)
        try:
            bake_alarm(data, "Своя мелодия")
        except Exception as exc:
            log("alarm file %s" % type(exc).__name__)
            text = str(exc) if isinstance(exc, RuntimeError) else "Не разобрала этот звук"
            send(self, 200, {"ok": False, "error": text})
            return
        send(self, 200, {"ok": True, "label": "Своя мелодия"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/v1/alarm-file":
            self.take_alarm_file()
            return
        body = read_body(self).strip()
        try:
            if path == "/v1/alarm-search":
                try:
                    tracks = alarm_search(body)
                except Exception as exc:
                    log("alarm search %s" % type(exc).__name__)
                    send(self, 200, {"tracks": [], "error": "Поиск не ответил"})
                    return
                if tracks is None:
                    send(self, 200, {"tracks": [], "error": "Сначала войдите в Яндекс Музыку"})
                    return
                send(self, 200, {"tracks": tracks})
                return
            if path == "/v1/alarm-track":
                try:
                    label = alarm_apply_track(body)
                except Exception as exc:
                    log("alarm track %s" % type(exc).__name__)
                    text = str(exc) if isinstance(exc, RuntimeError) else "Не смогла поставить этот трек"
                    send(self, 200, {"ok": False, "error": text})
                    return
                send(self, 200, {"ok": True, "label": label})
                return
            if path == "/v1/alarm-builtin":
                clear_alarm_tone()
                send(self, 200, {"ok": True, "label": "Встроенная"})
                return
            if path == "/v1/login/start":
                send(self, 200, start_login(body))
                return
            if path == "/v1/who-id":
                owner = profile_id(body)
                if not owner:
                    send(self, 400, {"error": "id"})
                    return
                switch_person(owner)
                send(self, 200, {"ok": True, "id": owner})
                return
            if path == "/v1/who":
                person_id = person_by_name(body)
                if not person_id:
                    send(self, 404, {"error": "нет такого человека"})
                    return
                switch_person(person_id)
                send(self, 200, {"ok": True, "id": person_id})
                return
            if path in ("/v1/voice", "/v1/voice-mark", "/v1/voice-artist"):
                if self.client_address[0] != "127.0.0.1":
                    send(self, 403, {"error": "local"})
                    return
                try:
                    request = json.loads(body)
                    body, voice = request["text"], request["voice"]
                    if not isinstance(body, str) or not isinstance(voice, str):
                        raise ValueError()
                    if path == "/v1/voice" and yse_route.intent(body) != "media":
                        raise ValueError()
                    if path == "/v1/voice-mark" and body not in ("like", "dislike"):
                        raise ValueError()
                except (KeyError, ValueError, TypeError):
                    send(self, 400, {"error": "voice"})
                    return
            if path == "/v1/voice-mark":
                accounts = music_accounts()
                owner = person_by_name(voice, accounts) if voice else ""
                if not owner and not voice and len(accounts) == 1:
                    owner = next(iter(accounts))
                if not owner:
                    send(self, 404, {"error": "profile_missing" if voice else "unidentified"})
                    return
                send(self, 200, {"ok": mark(body, owner), "profile": "voice" if voice else "single"})
                return
            if path in ("/v1/playlist", "/v1/artist", "/v1/play", "/v1/voice", "/v1/voice-artist"):
                global request_epoch
                with play_lock:
                    request_epoch += 1
                    request_context.epoch = request_epoch
                    request_context.ambient = path in ("/v1/playlist", "/v1/voice") and yse_route.ambient(body)
                log("player port=%s request=%s source=%s" % (PORT, path, self.client_address[0]))
            if path in ("/v1/playlist", "/v1/artist", "/v1/voice", "/v1/voice-artist"):
                profile = "active"
                choices = []
                try:
                    if path in ("/v1/voice", "/v1/voice-artist"):
                        person_id, body, profile = voice_target(body, voice)
                    else:
                        person_id = active_id()
                    if not person_id:
                        error = profile if profile in ("profile_missing", "voice_required") else "плейлист не найден"
                        send(self, 404, {"error": error})
                        return
                    if path in ("/v1/artist", "/v1/voice-artist"):
                        ok, title, error = exact_artist(person_id, body)
                    else:
                        ok, title, error = open_phrase(person_id, body, choices if path == "/v1/voice" else None)
                except Exception as exc:
                    log("play %s" % type(exc).__name__)
                    ok, title, error = False, "", "service"
                if not ok:
                    payload = {"error": error or "не нашёл", "profile": profile}
                    if choices:
                        payload["choices"] = choices
                    send(self, 404, payload)
                    return
                send(self, 200, {"ok": True, "title": title, "error": "", "profile": profile})
                return
            if path == "/v1/play":
                parts = body.split()
                if len(parts) != 2 or not ID_RE.match(parts[0]):
                    send(self, 400, {"error": "play"})
                    return
                if parts[1] not in ("wave", "likes") and not parts[1].isdigit():
                    send(self, 400, {"error": "play"})
                    return
                owner = profile_id(parts[0])
                if not owner:
                    send(self, 404, {"error": "нет такого человека"})
                    return
                ok, title = begin(owner, parts[1])
                send(self, 200 if ok else 500, {"ok": ok, "title": title, "error": "" if ok else "в списке пусто"})
                return
            if path == "/v1/duck":
                if os.environ.get("YSE_PLAY") != "http":
                    action, _, sid = body.partition(":")
                    local = self.client_address[0] == "127.0.0.1"
                    if not (body in ("down", "up", "hold") or (local and (
                            body == "wake" or (action in ("begin", "keep", "follow", "end")
                                              and re.fullmatch("[0-9a-f]{16}", sid))))):
                        send(self, 400, {"error": "duck"})
                        return
                    ok = linux_mix.command(action, sid)
                    send(self, 200, {"ok": ok, "playing": now_state()["state"] == "play"})
                    return
                if body == "down":
                    send(self, 200, {"ok": duck_down()})
                    return
                if body == "up":
                    send(self, 200, {"ok": duck_cancel(True)})
                    return
                if body == "hold":
                    send(self, 200, {"ok": duck_hold()})
                    return
                send(self, 400, {"error": "duck"})
                return
            if path == "/v1/ctrl":
                if body not in ("pause", "play", "next", "prev", "stop", "restart", "toggle"):
                    send(self, 400, {"error": "ctrl"})
                    return
                log("player port=%s request=ctrl cmd=%s source=%s" % (PORT, body, self.client_address[0]))
                if body == "stop":
                    notify_local_stop(self.client_address[0])
                send(self, 200, {"ok": ctrl(body)})
                return
            if path == "/v1/mark":
                if body not in ("like", "dislike"):
                    send(self, 400, {"error": "mark"})
                    return
                send(self, 200, {"ok": mark(body)})
                return
        except Exception as exc:
            log("post fail %s" % type(exc).__name__)
            send(self, 500, {"error": "music"})
            return
        send(self, 404, {"error": "not-found"})

    def do_GET(self):
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/v1/login/poll":
                login_id = parse_qs(parsed.query).get("id", [""])[0]
                if not ID_RE.match(login_id):
                    send(self, 400, {"error": "id"})
                    return
                send(self, 200, take_login(login_id))
                return
            if parsed.path == "/v1/playlists":
                person_id = profile_id(parse_qs(parsed.query).get("id", [""])[0])
                rows = playlist_rows(person_id) if person_id else None
                if rows is None:
                    send(self, 404, {"error": "нет музыки"})
                    return
                send(self, 200, {"playlists": rows})
                return
            if parsed.path == "/v1/now":
                send(self, 200, now_state())
                return
            if parsed.path == "/v1/people":
                send(self, 200, people_view())
                return
        except Exception as exc:
            log("get fail %s" % type(exc).__name__)
            send(self, 500, {"error": "music"})
            return
        send(self, 404, {"error": "not-found"})


def main():
    threading.Thread(target=account_loop, daemon=True).start()
    log("music listening %s" % PORT)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
