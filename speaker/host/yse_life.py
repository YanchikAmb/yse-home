# Радионяня, ночной режим, напоминания и признак «колонка на связи».
# Железо и Home Assistant дергает yse_talk: здесь только решения и петля.
import array
import datetime
import json
import os
import queue
import re
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid

NIGHT_FILE = "/storage/yse/night.json"
REMIND_FILE = "/storage/yse/reminders.json"
REMIND_LOCK = "/storage/yse/reminders.lock"
CLAIM_DIR = "/storage/yse/run"
RING_MAGIC = 0x524E4759

_PULSE = {"heard": "", "heard_at": 0.0, "answer": "", "answer_at": 0.0}
_DEVICE = {}
_OUTPUT = {}
_MATRIX_FAULT = {}
_MATRIX_PROBE = threading.Lock()
_NIGHT = {"at": 0.0, "on": False, "voice_pct": 40}
_APPLY = threading.RLock()
_MON = {
    "play": False, "src": False, "gen": 0, "src_gen": 0, "listen": 0, "who": "",
    "q": queue.Queue(maxsize=8), "color": "",
}
_SEEN = {}
_WROTE = {}
_BOOT = time.time()
_STARTED = False
_HA_ERR = ""

_SKIP = {
    "напомни", "напомните", "мне", "себе", "здесь", "тут", "в", "во", "на", "к", "у", "для",
    "завтра", "послезавтра", "утром", "утра", "вечером", "вечера", "днем", "дня", "ночью", "ночи",
    "комнате", "комнату", "колонке", "колонку", "колонка", "пожалуйста",
}
_ABS = re.compile(
    r"(?:^|\s)(?:на|в|к)\s+\d{1,2}(?:\s*[:.]\s*|\s+(?:час\w*\s+)?)?(?:\d{1,2})?\s*(?:минут\w*)?\s*(?:утра|вечера|дня|ночи)?"
)
_REL = re.compile(r"(?:^|\s)через\s+(?:\d+\s*)?(?:час\w*)?(?:\s*\d+\s*)?(?:мин\w*)?")


def talk():
    import yse_talk
    return yse_talk


def moscow_now():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3)))


def stamp(unix):
    if not unix:
        return ""
    return datetime.datetime.fromtimestamp(unix, datetime.timezone(datetime.timedelta(hours=3))).strftime("%Y-%m-%d %H:%M")


def note_heard(phrase):
    text = " ".join(str(phrase or "").split())
    if not text:
        return
    _PULSE["heard"] = text[:200]
    _PULSE["heard_at"] = time.time()


def note_wake():
    if os.environ.get("YSE_PLAY") == "http" and not _MATRIX_PROBE.locked():
        threading.Thread(target=_sample_matrix, daemon=True).start()


def note_answer(phrase):
    text = " ".join(str(phrase or "").split())
    if not text:
        return
    _PULSE["answer"] = text[:200]
    _PULSE["answer_at"] = time.time()


def note_output(ok):
    global _OUTPUT
    _OUTPUT = {"stream_ok": bool(ok), "stream_at": time.time()}


def _record_matrix(status):
    global _MATRIX_FAULT
    if not isinstance(status, dict):
        return False
    text = str(status.get("matrix") or "")
    if re.search(r"\b(?:errno\s*[:=]?\s*13\b|EACCES\b|permission denied)", text, re.I):
        error = "matrix_access_denied"
    elif re.search(r"exception|errno\s*\d+|ошиб", text, re.I):
        error = "matrix_output_error"
    else:
        # Название сцены и стиль часов не подтверждают успешную запись кадра.
        return False
    _MATRIX_FAULT = {"last_matrix_error": error, "last_matrix_error_at": time.time()}
    return True


def _sample_matrix():
    # Строка ошибки сменяется названием сцены за доли секунды. Никаких команд панели.
    if not _MATRIX_PROBE.acquire(blocking=False):
        return
    try:
        if time.time() - _MATRIX_FAULT.get("last_matrix_error_at", 0) < 60:
            return
        for i in range(8):
            if i:
                time.sleep(0.17)
            status = talk().column_json("GET", "/api/status", timeout=0.6)
            if not status or _record_matrix(status):
                return
    finally:
        _MATRIX_PROBE.release()


def _device_report(status, cfg, previous):
    # Никогда не публикуем ответы панели целиком: в них есть ключи и содержимое экрана.
    warnings = []
    result = {"checked_at": time.time(), "reachable": False, "warnings": warnings}
    if not isinstance(status, dict) or not status:
        warnings.append("status_unreachable")
        return result
    result["reachable"] = True
    if not isinstance(cfg, dict) or not cfg:
        warnings.append("settings_unavailable")
        cfg = {}
    wake = str(cfg.get("wake_sound", ""))
    if wake in ("0", "1"):
        result["wake_sound"] = wake == "1"
    code = status.get("earCode")
    if str(code) != "0":
        warnings.append("mic_unknown" if code is None else "mic_error")
    feed = re.search(r"\bfeed=(\d+)\b", str(status.get("stockTrace", "")))
    if status.get("localWakeMode") is False:
        if feed:
            result["feed"] = int(feed[1])
            same = previous.get("feed") == result["feed"]
            result["stalled_polls"] = previous.get("stalled_polls", 0) + 1 if same else 0
            if result["stalled_polls"] >= 2:
                warnings.append("mic_feed_stalled")
        else:
            warnings.append("mic_feed_unknown")
    ring = str(status.get("ring") or "")
    if str(cfg.get("ring")) == "1":
        if not ring or re.search(r"exception|error|fail|ошиб", ring, re.I):
            warnings.append("ring_error" if ring else "ring_unknown")
            result["ring"] = "fb5_open_failed" if "fb5" in ring and "FileNotFoundException" in ring else "unknown"
        else:
            result["ring"] = "reported"
    style = str(cfg.get("clock_style") or "")
    if re.fullmatch(r"[a-z0-9_-]{1,24}", style):
        result["clock_style"] = style
    screen = str(status.get("screen") or "")
    matrix = str(status.get("matrix") or "")
    # Web.screenNote описывает путь регулировки яркости, а не владельца матрицы.
    result["system_brightness"] = "система" in screen.lower()
    if not screen or not matrix:
        warnings.append("screen_unknown")
    elif style and style != "station":
        if matrix.startswith("часы ") and matrix.split()[1:] != [style]:
            warnings.append("clock_mismatch")
    # Счётчики относятся к голосовому потоку, а не к локальному сигналу пробуждения.
    frames, played = status.get("voiceFrames"), status.get("voicePlayed")
    if type(frames) is int and type(played) is int and frames > 0:
        result.update(voice_frames=frames, voice_played=played)
        if played < frames and previous.get("voice_frames") == frames and previous.get("voice_played") == played:
            warnings.append("voice_playback_stalled")
    return result


def _poll_device():
    global _DEVICE
    if os.environ.get("YSE_PLAY") == "http":
        t = talk()
        status = t.column_json("GET", "/api/status", timeout=2)
        _record_matrix(status)
        cfg = t.column_json("GET", "/api/settings", timeout=2) if status else None
        _DEVICE = _device_report(status, cfg, _DEVICE)


def health():
    row = me()
    device = dict(_DEVICE, **_OUTPUT)
    warnings = list(device.get("warnings", []))
    if device.get("stream_ok") is False:
        warnings.append("voice_stream_failed")
    if os.environ.get("YSE_PLAY") == "http":
        device.update(_MATRIX_FAULT)
        if "last_matrix_error_at" in device and time.time() - device["last_matrix_error_at"] < 600:
            warnings.append(device["last_matrix_error"])
        if not _DEVICE:
            warnings.append("pending")
        elif time.time() - device["checked_at"] > 120:
            warnings.append("status_stale")
            device["reachable"] = None
    device["warnings"] = warnings
    return {
        "name": row["name"], "area": row["area"], "id": row["id"], "base": row["base"],
        "device": device, "busy": bool(talk().turn["busy"] or intercom.current()),
        "heard": _PULSE["heard"], "heard_at": _PULSE["heard_at"],
        "answer": _PULSE["answer"], "answer_at": _PULSE["answer_at"],
    }


def _night_file():
    return os.path.join(os.path.dirname(NIGHT_FILE), "night-%s.json" % talk().BASE)


def _policy():
    return {"start": "23:00", "end": "07:00", "voice_pct": 40, "dim_pct": 40,
            "wake_sound": "keep" if os.environ.get("YSE_PLAY") == "http" else "off"}


def _validate(cfg):
    for key in ("start", "end"):
        if not isinstance(cfg[key], str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", cfg[key]):
            raise ValueError("Ожидается время ЧЧ:ММ.")
    if cfg["start"] == cfg["end"]:
        raise ValueError("Начало и конец ночного режима должны отличаться.")
    for key in ("voice_pct", "dim_pct"):
        if type(cfg[key]) is not int or not 1 <= cfg[key] <= 100:
            raise ValueError("Нужен целый процент от 1 до 100.")
    if cfg["wake_sound"] not in ("keep", "off"):
        raise ValueError("Для сигнала укажите keep или off.")


def load_cfg():
    path = _night_file()
    try:
        with open(path if os.path.isfile(path) else NIGHT_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        cfg = _policy()
        if isinstance(data, dict):
            cfg.update({k: data[k] for k in (*cfg, "force", "until") if k in data})
        _validate(cfg)
        return cfg
    except (OSError, ValueError):
        return _policy()


def night_wanted(cfg=None, now=None):
    cfg = cfg or load_cfg()
    now = now or moscow_now()
    try:
        until = float(cfg.get("until") or 0)
    except (TypeError, ValueError):
        until = 0
    if cfg.get("force") in ("on", "off") and now.timestamp() < until:
        return cfg["force"] == "on"
    start, end, current = cfg["start"], cfg["end"], now.strftime("%H:%M")
    if start < end:
        return start <= current < end
    return current >= start or current < end


def night_view():
    cfg = load_cfg()
    return dict({key: cfg[key] for key in _policy()}, on=night_wanted(cfg))


def night_on_cached():
    now = time.time()
    if now - _NIGHT["at"] < 2:
        return _NIGHT["on"]
    cfg = load_cfg()
    _NIGHT.update(on=night_wanted(cfg), voice_pct=cfg["voice_pct"])
    _NIGHT["at"] = now
    return _NIGHT["on"]


def quiet(chunk):
    """Ночью голос тише. Музыку и радионяню это не трогает: они идут мимо play_raw."""
    if not chunk or not night_on_cached():
        return chunk
    size = len(chunk) - len(chunk) % 2
    if size < 2:
        return chunk
    buf = array.array("h")
    buf.frombytes(chunk[:size])
    pct = _NIGHT["voice_pct"]
    for i in range(len(buf)):
        buf[i] = buf[i] * pct // 100
    return buf.tobytes() + chunk[size:]


def _next_at(now, clock):
    hour, minute = map(int, clock.split(":"))
    at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if at <= now:
        at += datetime.timedelta(days=1)
    return at


def configure_night(changes):
    if not changes or set(changes) - set(_policy()) - {"on"}:
        raise ValueError("Проверьте настройки ночного режима.")
    with _APPLY:
        cfg = load_cfg()
        cfg.update({k: v for k, v in changes.items() if k != "on"})
        _validate(cfg)
        text = "Настройки ночного режима сохранены."
        if "on" in changes:
            on = changes["on"]
            if type(on) is not bool:
                raise ValueError("Для on нужно true или false.")
            until = _next_at(moscow_now(), cfg["end" if on else "start"])
            cfg.update(force="on" if on else "off", until=until.timestamp())
            text = "Ночной режим включён." if on else "Ночной режим выключен."
        elif "start" in changes or "end" in changes:
            cfg.update(force="", until=0)
        try:
            _write_json(_night_file(), cfg)
        except OSError as exc:
            raise ValueError("Не смогла записать ночной режим.") from exc
        _NIGHT["at"] = 0
        if not night_tick(wait=True):
            raise ValueError("Настройки сохранены, но колонка пока не подтвердила их.")
        return text


def set_night(on):
    try:
        return configure_night({"on": on})
    except ValueError as exc:
        return str(exc)


def _save_levels():
    return os.path.join(os.path.dirname(NIGHT_FILE), "night-save-%s.json" % talk().BASE)


def _lin_read(name):
    if not re.fullmatch(r"[a-z.]+", name):
        return ""
    raw = talk().speaker_text("cat %s/settings/%s" % (talk().ROOT, name))
    return (raw.splitlines() or [""])[0].strip()


def _lin_write(name, value):
    if not re.fullmatch(r"[a-z.]+", name) or not re.fullmatch(r"[0-9A-Fa-f]{1,6}", value):
        return False
    root = talk().ROOT
    cmd = "printf '%s\\n' '{v}' > {root}/settings/{name}".format(v=value, root=root, name=name)
    talk().speaker_text(cmd)
    return True


def _levels(keys, http):
    raw = talk().column_json("GET", "/api/settings") if http else {k: _lin_read(k) for k in keys}
    if not isinstance(raw, dict):
        return {}
    values = {k: str(raw.get(k, "")).strip() for k in keys}
    for k, v in values.items():
        if not re.fullmatch(r"[0-9]{1,3}", v) or int(v) > (1 if k.startswith("wake") else 255):
            return {}
    return values


def _apply_levels(target, http):
    current = _levels(target, http)
    if not current:
        return False
    delta = {k: v for k, v in target.items() if current[k] != v}
    if not delta:
        return True
    if http:
        if talk().column_json("POST", "/api/settings", delta) is None:
            return False
    elif not all(_lin_write(k, v) for k, v in delta.items()):
        return False
    return _levels(target, http) == target


def night_tick(wait=False):
    if wait:
        got = _APPLY.acquire(timeout=8)
    else:
        got = _APPLY.acquire(blocking=False)
    if not got:
        return not wait
    try:
        cfg = load_cfg()
        want = night_wanted(cfg)
        path = _save_levels()
        http = os.environ.get("YSE_PLAY") == "http"
        keys = ("wake_sound", "ring_bright", "screen_bright") if http else ("wake.sound", "ring.bright")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                saved = json.load(fh)
            if not isinstance(saved, dict) or any(not re.fullmatch(r"[0-9]{1,3}", str(saved.get(k, "")))
                                                   or int(saved[k]) > (1 if k == keys[0] else 255) for k in keys):
                return False
        elif not want:
            return True
        else:
            saved = _levels(keys, http)
            if not saved:
                return False
            # Записать дневные значения до первого изменения, включая частичный сбой.
            _write_json(path, saved)
        target = {k: str(saved[k]) for k in keys}
        if want:
            if cfg["wake_sound"] == "off":
                target[keys[0]] = "0"
            for key in keys[1:]:
                day = int(saved[key])
                floor = 20 if key == "screen_bright" else 28
                target[key] = str(min(day, max(floor, day * cfg["dim_pct"] // 100)))
            if saved.get("_applied") == target:
                return True
        if "_applied" in saved:
            del saved["_applied"]
            _write_json(path, saved)
        if not _apply_levels(target, http):
            return False
        if want:
            _write_json(path, dict(saved, _applied=target))
        else:
            os.remove(path)
        talk().log("night %s" % ("on" if want else "off"))
        return True
    except (OSError, ValueError):
        return False
    finally:
        _APPLY.release()


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def speakers():
    t = talk()
    rows = []
    try:
        names = sorted(os.listdir("/storage/yse"))
    except OSError:
        return rows
    for name in names:
        if not name.endswith(".env"):
            continue
        vals = {}
        try:
            with open(os.path.join("/storage/yse", name), encoding="utf-8") as fh:
                for line in fh:
                    if "=" not in line or line.startswith("#"):
                        continue
                    key, value = line.split("=", 1)
                    vals[key.strip()] = value.strip().strip('"')
            base = int(vals.get("YSE_BASE", ""))
        except (OSError, ValueError):
            continue
        if not vals.get("YSE_SPEAKER"):
            continue
        rows.append({
            "id": name[:-4],
            "name": vals.get("YSE_NAME") or name[:-4],
            "area": vals.get("YSE_AREA") or "",
            "port": base + 3,
            "base": base,
            "play": vals.get("YSE_PLAY") or "",
            "self": base == t.BASE,
        })
    return rows


def me():
    for row in speakers():
        if row["self"]:
            return row
    t = talk()
    return {
        "id": "yse", "name": t.SELF_NAME, "area": os.environ.get("YSE_AREA") or "",
        "port": t.PORT, "base": t.BASE, "play": os.environ.get("YSE_PLAY") or "", "self": True,
    }


def _stem(word, key):
    if len(key) < 3:
        return word == key and len(key) >= 2
    if len(word) < 3 or abs(len(word) - len(key)) > 1:
        return False
    same = 0
    for a, b in zip(word, key):
        if a != b:
            break
        same += 1
    return same >= 3 and same >= min(len(key) - 1, 4)


def _keys(row):
    parts = []
    for text in (row.get("name") or "", row.get("area") or ""):
        for word in text.replace("ё", "е").lower().split():
            if word not in parts:
                parts.append(word)
    return parts


def _match(words, rows):
    groups = []
    unknown = []
    for word in words:
        if word in _SKIP or word.isdigit():
            continue
        found = [row for row in rows if any(_stem(word, key) for key in _keys(row))]
        if found:
            groups.append(found)
        else:
            unknown.append(word)
    if not groups:
        return [], unknown
    ids = {row["id"] for row in groups[0]}
    for group in groups[1:]:
        ids &= {row["id"] for row in group}
    picked = [row for row in groups[0] if row["id"] in ids]
    return picked, unknown


def _list_names(rows):
    names = [row["name"] for row in rows]
    if len(names) == 2:
        return "%s и %s" % (names[0], names[1])
    return ", ".join(names[:-1]) + " и " + names[-1]


def remind_plan(phrase, rows, now, alarm_when, spoken, words_to_digits):
    """None — это не напоминание. Строка — что сказать. Словарь — кому и когда."""
    raw = spoken(phrase)
    if not re.match(r"^напомни(?:те)?(?:\s|$)", raw):
        return None
    at = alarm_when(phrase, now)
    if at is None:
        return "Скажите время: напомни Ване в восемь утра купить молоко."
    digits = words_to_digits(raw.replace("полчаса", "30 минут").replace("полтора часа", "90 минут"))
    found = [item for item in (_REL.search(digits), _ABS.search(digits)) if item]
    found.sort(key=lambda item: item.start())
    if not found:
        return "Скажите время: напомни Ване в восемь утра купить молоко."
    span = found[0]
    prefix = digits[:span.start()].split()
    tail = re.sub(r"^(что|чтобы)\s+", "", digits[span.end():].strip())
    if prefix and prefix[0] in ("напомни", "напомните"):
        prefix = prefix[1:]
    want_self = any(word in ("мне", "себе", "здесь", "тут") for word in prefix)
    picked, unknown = _match(prefix, rows)
    if len(picked) > 1:
        return "Их несколько: %s. Скажите точнее." % _list_names(picked)
    if not picked and unknown and not want_self:
        return "Не нашла колонку."
    text = " ".join(part for part in ([word for word in unknown] + tail.split()) if part).strip()
    if not text:
        return "Скажите, о чём напомнить."
    row = picked[0] if picked else next((item for item in rows if item.get("self")), None)
    if row is None:
        return "Не нашла колонку."
    return {"at": at, "text": text[:240], "row": row}


def _remind_load():
    try:
        with open(REMIND_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _remind_save(rows):
    os.makedirs(os.path.dirname(REMIND_FILE), exist_ok=True)
    tmp = REMIND_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False)
    os.replace(tmp, REMIND_FILE)


def _with_lock(fn):
    os.makedirs(os.path.dirname(REMIND_LOCK), exist_ok=True)
    fh = open(REMIND_LOCK, "a", encoding="utf-8")
    try:
        if os.name != "nt":
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        return fn()
    finally:
        fh.close()


def _claim(row_id):
    try:
        os.makedirs(CLAIM_DIR, exist_ok=True)
        fd = os.open(os.path.join(CLAIM_DIR, "remind-%s" % row_id), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
        return True
    except FileExistsError:
        return False
    except OSError:
        return True


def _alive(port):
    t = talk()
    if port == t.PORT:
        return True
    try:
        urllib.request.urlopen("http://127.0.0.1:%d/v1/voices" % port, timeout=2).read()
        return True
    except (OSError, urllib.error.URLError):
        return False


def _accept(plan):
    row = plan["row"]
    if not _alive(row["port"]):
        return "%s не отвечает." % row["name"]
    own = me()
    item = {
        "id": uuid.uuid4().hex[:12],
        "at": plan["at"].timestamp(),
        "text": plan["text"],
        "target": row["port"],
        "name": row["name"],
        "origin": own["port"],
        "origin_name": own["name"],
        "done": False,
    }

    def work():
        rows = [old for old in _remind_load() if not old.get("done") or old.get("at", 0) > time.time() - 86400]
        rows.append(item)
        _remind_save(rows[-40:])

    try:
        _with_lock(work)
    except OSError:
        return "Не смогла записать напоминание."
    when = talk().clock_words(plan["at"].hour, plan["at"].minute)
    if row.get("self"):
        return "Напомню в %s." % when
    return "Напомню, колонка %s, в %s." % (row["name"], when)


def _deliver(row):
    t = talk()
    text = "Напоминание. %s" % row.get("text", "")
    port = int(row.get("target") or 0)
    ok = False
    if port == t.PORT:
        ok = bool(t.message_say(text, ""))
    elif port:
        try:
            ans = _post_json(port, "/v1/say", {"text": text, "from": ""}, timeout=50)
            ok = bool(ans.get("ok"))
        except (OSError, urllib.error.URLError, ValueError):
            ok = False
    t.log("remind %s %s" % (row.get("name") or "-", "ok" if ok else "fail"))
    if ok:
        return
    origin = int(row.get("origin") or 0)
    if not origin or origin == port:
        return
    fail = "%s не услышал напоминание." % (row.get("name") or "Колонка")
    if origin == t.PORT:
        t.message_say(fail, "")
        return
    try:
        _post_json(origin, "/v1/say", {"text": fail, "from": ""}, timeout=40)
    except (OSError, urllib.error.URLError, ValueError):
        t.log("remind fail silent")


def remind_tick():
    now = time.time()

    def work():
        rows = _remind_load()
        due = []
        changed = False
        for row in rows:
            if not isinstance(row, dict) or row.get("done") or float(row.get("at") or 0) > now:
                continue
            if not _claim(str(row.get("id") or "")):
                row["done"] = True
                changed = True
                continue
            row["done"] = True
            changed = True
            due.append(row)
        if changed:
            kept = [row for row in rows if not row.get("done") or float(row.get("at") or 0) > now - 86400]
            _remind_save(kept[-40:])
        return due

    try:
        due = _with_lock(work)
    except OSError:
        return
    for row in due:
        try:
            _deliver(row)
        except Exception as exc:
            talk().log("remind %s" % type(exc).__name__)


def _post_json(port, path, payload, timeout=4):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:%d%s" % (port, path), data=data, method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace") or "{}")


def _cat_ring():
    t = talk()
    t.speaker_ip()
    try:
        proc = subprocess.run(
            t.SPEAKER + ["cat /data/opt/yandex-station/clean.ring"],
            capture_output=True, timeout=4,
        )
    except (OSError, subprocess.TimeoutExpired):
        return b""
    return proc.stdout or b""


def _ring_new(data, last):
    if len(data) < 16:
        return last, b""
    magic, cap, pos, _pad = struct.unpack_from("<IIII", data, 0)
    if magic != RING_MAGIC or cap < 16000 or cap & (cap - 1) or 16 + cap * 2 > len(data):
        return last, b""
    if last is None:
        return pos, b""
    count = (pos - last) & (cap - 1)
    if count == 0 or count > 16000:
        return pos, b""
    out = bytearray()
    for i in range(count):
        at = (last + i) & (cap - 1)
        off = 16 + at * 2
        out += data[off:off + 2]
    return pos, bytes(out)


def _upsample(mono):
    out = bytearray()
    for i in range(0, len(mono) - 1, 2):
        sample = mono[i:i + 2]
        out += (sample + sample) * 3
    return bytes(out)


class Intercom:
    """Один звонок на колонку. В эфир идёт только очередная фраза после сигнала."""
    def __init__(self):
        self.lock = threading.RLock()
        self.session = None
        self.timer = None

    def current(self):
        with self.lock:
            return self.session

    def move(self, old, phase, peer=None, sid=None):
        # Новый объект на каждый переход: опоздавший таймер/ответ не закрывает следующий ход.
        with self.lock:
            if self.session is not old:
                return None
            if self.timer:
                self.timer.cancel()
            if not phase:
                self.session = None
                return True
            self.session = state = (phase, peer if old is None else old[1], sid if old is None else old[2])
            self.timer = threading.Timer(35, self.expire, (state,))
            self.timer.daemon = True
            self.timer.start()
            return state

    def send(self, state, event, pcm=b""):
        _, peer, sid = state
        req = urllib.request.Request("http://127.0.0.1:%d/v1/intercom" % peer, data=pcm,
                                     headers={"X-Call": sid, "X-Event": event, "X-Port": str(talk().PORT),
                                              "Content-Type": "application/octet-stream"})
        try:
            with urllib.request.urlopen(req, timeout=4) as response:
                return json.load(response).get("ok") is True
        except (OSError, ValueError, urllib.error.URLError):
            return False

    def end(self, state, notify=True):
        if not state or not self.move(state, ""):
            return False
        if notify:
            self.send(state, "end")
        return True

    def expire(self, state):
        if self.end(state) and state[0] == "outgoing":
            talk().message_say("На звонок не ответили.", "")

    def command(self, phrase, role, direct):
        t = talk()
        text = t.yse_route.norm(phrase)
        state = self.current()
        if direct and state and (t.is_stop(text) or text in ("отклони звонок", "заверши звонок", "сбрось звонок")):
            self.end(state)
            return "Звонок завершён."
        if text in ("прими звонок", "ответь на звонок", "принять звонок"):
            if not direct or not state or state[0] != "incoming":
                return "Для ответа позовите колонку во время входящего звонка."
            wait = self.move(state, "wait")
            if not wait or not self.send(wait, "accept"):
                self.end(wait)
                return "Соединение прервалось."
            return "На связи. Отвечайте после сигнала. Для завершения скажите отбой."
        if role != "call":
            return None
        if not direct:
            return "Для звонка позовите колонку и назовите комнату."
        words = [w for w in t.yse_route.request_words(text)[1:] if w not in t.MESSAGE_FILL + ("с", "пожалуйста")]
        hits = [p for p in t.peers() if words and any(
            len(parts) == len(words) and all(t.yse_route.same(a, b) for a, b in zip(parts, words))
            for parts in (t.yse_route.tokens(p["area"]), t.yse_route.tokens(p["name"])))]
        if len(hits) != 1:
            return "Назовите одну комнату с другой колонкой."
        peer = hits[0]
        if _monitoring() or t.FOLLOW_SECONDS <= 0 or not t.STT_URL["gigaam"].startswith("http://127.0.0.1:"):
            return "Сейчас звонок недоступен."
        out = self.move(None, "outgoing", peer["port"], uuid.uuid4().hex)
        if not out:
            return "Звонок уже идёт."
        if not self.send(out, "invite"):
            self.end(out)
            return "Колонка занята или недоступна."
        return "Вызываю: %s." % peer["name"]

    def receive(self, event, port, sid, pcm):
        t = talk()
        state = self.current()
        if event == "invite":
            peer = next((p for p in t.peers() if p["port"] == port), None)
            if (not peer or state or _monitoring() or t.FOLLOW_SECONDS <= 0 or t.turn["busy"]
                    or not t.STT_URL["gigaam"].startswith("http://127.0.0.1:")
                    or not re.fullmatch(r"[a-f0-9]{32}", sid)):
                return False
            next_state = self.move(None, "ring", port, sid)
            prompt = "Звонит %s. Позовите колонку и скажите: прими звонок или отклони звонок." % peer["name"]
        elif not state or state[1:] != (port, sid):
            return False
        elif event == "end":
            if self.end(state, notify=False) and state[0] == "outgoing":
                threading.Thread(target=t.message_say, args=("На звонок не ответили.", ""), daemon=True).start()
            return True
        elif event == "accept" and state[0] == "outgoing":
            next_state = self.move(state, "play")
            prompt = "На связи. Говорите по очереди после сигнала. Для завершения скажите отбой."
        elif event == "voice" and state[0] == "wait" and pcm:
            next_state = self.move(state, "play")
            prompt = ""
        else:
            return False
        if not next_state:
            return False
        threading.Thread(target=self.announce, args=(next_state, prompt, pcm), daemon=True).start()
        return True

    def announce(self, state, prompt, pcm):
        t = talk()
        try:
            with t.talk_lock:
                if self.current() is not state:
                    return
                with t.turn_lock:
                    t.turn.update(busy=True, cut=False)
                try:
                    ok = (t.speak(prompt, t.person_token() or t.DEMO_TOKEN) if prompt
                          else t.play_raw([_upsample(pcm)], 2) == 0)
                    if ok and state[0] == "ring":
                        self.move(state, "incoming")
                        return
                    if ok and self.current() is state and t.play_raw([t.message_chime()], 2) == 0:
                        state = self.move(state, "ready")
                        if state and t.open_follow():
                            return
                finally:
                    with t.turn_lock:
                        t.turn["busy"] = False
        except Exception as exc:
            t.log("call playback %s" % type(exc).__name__)
        self.end(state)

    def listen(self, sock, head, follow):
        """До общего ASR: звук звонка не пишем в клипы и не отправляем в облако."""
        state = self.current()
        if not state or state[0] in ("ring", "incoming", "outgoing"):
            return False
        t = talk()
        if not follow or state[0] != "ready":
            t.finish_listen(sock)
            if not follow:
                self.end(state)
            return True
        capture = self.move(state, "capture")
        if not capture:
            t.finish_listen(sock)
            return True
        try:
            spoke, pcm = t.listen_local(sock, head)
            t.finish_listen(sock)
            if spoke and not t.phrase_cancelled() and self.current() is capture:
                pcm = t.normalize_pcm(pcm)
                words = t.yse_route.norm(t.stt_http("gigaam", pcm))
                if words and not t.is_stop(words) and words not in ("заверши звонок", "от бой"):
                    wait = self.move(capture, "wait")
                    if wait and not self.send(wait, "voice", pcm):
                        self.end(wait)
                    return True
        except Exception as exc:
            t.log("call capture %s" % type(exc).__name__)
        self.end(capture)
        return True


intercom = Intercom()


def _mark(on):
    t = talk()
    if os.environ.get("YSE_PLAY") == "http":
        t.column_json("POST", "/api/scene", {"scene": "listen" if on else ""})
        return
    root = t.ROOT
    if on:
        prev = _lin_read("ring.color")
        _MON["color"] = prev if re.fullmatch(r"[0-9A-Fa-f]{6}", prev or "") else "3AA0FF"
        _lin_write("ring.color", "FF8800")
        t.speaker_text("touch %s/monitor.on" % root)
        return
    t.speaker_text("rm -f %s/monitor.on" % root)
    if _MON.get("color"):
        _lin_write("ring.color", _MON["color"])
        _MON["color"] = ""


def source_begin(listen):
    try:
        listen = int(listen)
    except (TypeError, ValueError):
        return {"ok": False, "error": "port"}
    ports = {row["port"] for row in speakers()}
    if listen not in ports:
        return {"ok": False, "error": "port"}
    if me().get("play") == "http":
        return {"ok": False, "error": "mic"}
    data = _cat_ring()
    if len(data) < 16:
        return {"ok": False, "error": "mic"}
    magic = struct.unpack_from("<I", data, 0)[0]
    if magic != RING_MAGIC:
        return {"ok": False, "error": "mic"}
    _MON["src_gen"] += 1
    gen = _MON["src_gen"]
    _MON["src"] = True
    _MON["listen"] = listen
    _mark(True)
    threading.Thread(target=_source_loop, args=(gen, data), daemon=True).start()
    talk().log("monitor source")
    return {"ok": True}


def source_stop():
    _MON["src"] = False
    _mark(False)
    return {"ok": True}


def _source_loop(gen, first):
    last, _pcm = _ring_new(first, None)
    fails = 0
    while _MON["src"] and _MON["src_gen"] == gen:
        data = _cat_ring()
        if len(data) < 16:
            fails += 1
        else:
            last, pcm = _ring_new(data, last)
            if pcm:
                fails = 0
                try:
                    req = urllib.request.Request(
                        "http://127.0.0.1:%d/v1/monitor/pcm" % _MON["listen"],
                        data=_upsample(pcm), method="POST",
                        headers={"Content-Type": "application/octet-stream"})
                    urllib.request.urlopen(req, timeout=3).read()
                except (OSError, urllib.error.URLError):
                    fails += 1
            else:
                fails = 0
        if fails > 8:
            listen = _MON["listen"]
            _MON["src"] = False
            _mark(False)
            if listen:
                try:
                    _post_json(listen, "/v1/monitor/off", {}, timeout=2)
                except (OSError, urllib.error.URLError, ValueError):
                    pass
            break
        time.sleep(0.2)
    if _MON["src_gen"] == gen:
        _MON["src"] = False
        _mark(False)


def feed(pcm):
    if not _MON["play"] or not pcm:
        return
    try:
        _MON["q"].put_nowait(pcm)
    except queue.Full:
        try:
            _MON["q"].get_nowait()
        except queue.Empty:
            pass
        try:
            _MON["q"].put_nowait(pcm)
        except queue.Full:
            pass


def _start_play(name):
    _MON["gen"] += 1
    gen = _MON["gen"]
    _MON["play"] = True
    _MON["who"] = name
    while True:
        try:
            _MON["q"].get_nowait()
        except queue.Empty:
            break
    threading.Thread(target=_play_loop, args=(gen,), daemon=True).start()


def stop_local():
    _MON["play"] = False
    try:
        _MON["q"].put_nowait(b"")
    except queue.Full:
        pass
    return "Хорошо."


def _play_loop(gen):
    t = talk()
    t.music_post("/v1/duck", "down")
    play = subprocess.Popen(t.player_argv(2), stdin=subprocess.PIPE)
    last_audio = time.time()
    last_duck = time.time()
    try:
        while _MON["play"] and _MON["gen"] == gen:
            try:
                chunk = _MON["q"].get(timeout=0.4)
            except queue.Empty:
                if time.time() - last_audio > 8:
                    break
                if time.time() - last_duck > 3:
                    t.music_post("/v1/duck", "down")
                    last_duck = time.time()
                continue
            if not chunk:
                break
            if t.turn.get("busy"):
                last_audio = time.time()
                continue
            try:
                play.stdin.write(chunk)
                play.stdin.flush()
            except (BrokenPipeError, OSError):
                break
            last_audio = time.time()
            if time.time() - last_duck > 3:
                t.music_post("/v1/duck", "down")
                last_duck = time.time()
    finally:
        try:
            play.stdin.close()
        except OSError:
            pass
        if play.poll() is None:
            play.kill()
            try:
                play.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
        if _MON["gen"] == gen:
            _MON["play"] = False
            if not t.turn.get("busy"):
                t.music_post("/v1/duck", "up")


def _monitoring():
    return _MON["play"] or _MON["src"]


def begin(who):
    words = talk().spoken(who).split()
    words = [word for word in words if word not in ("в", "во", "на", "у", "комнате", "комнату", "колонке", "колонку")]
    if any(word.startswith(stem) for word in words for stem in ("музык", "песн", "трек", "плейлист", "волн")):
        return None
    rows = [row for row in speakers() if not row["self"]]
    picked, _unknown = _match(words, rows)
    if not picked:
        return "Не нашла такую колонку."
    if len(picked) > 1:
        return "Их несколько: %s. Скажите точнее." % _list_names(picked)
    row = picked[0]
    if row.get("play") == "http":
        return "Микрофон %s так не передаётся." % row["name"]
    try:
        ans = _post_json(row["port"], "/v1/monitor/source", {"listen": talk().PORT}, timeout=6)
    except (OSError, urllib.error.URLError, ValueError):
        return "%s не отвечает." % row["name"]
    if not ans.get("ok"):
        return "Не вижу микрофон у %s." % row["name"]
    _start_play(row["name"])
    talk().log("monitor play %s" % row["name"])
    return "Слушаю колонку %s." % row["name"]


def end():
    listen = _MON["listen"] if _MON["src"] else 0
    was_src = _MON["src"]
    stop_local()
    source_stop()
    for row in speakers():
        if row["self"]:
            continue
        try:
            _post_json(row["port"], "/v1/monitor/source", {"on": False}, timeout=2)
        except (OSError, urllib.error.URLError, ValueError):
            pass
    if was_src and listen and listen != talk().PORT:
        try:
            _post_json(listen, "/v1/monitor/off", {}, timeout=2)
        except (OSError, urllib.error.URLError, ValueError):
            pass
    return "Хорошо."


def _please(text):
    return re.sub(r"\s+пожалуйста$", "", text)


def command(phrase):
    t = talk()
    said = _please(t.spoken(phrase))
    if _monitoring() and t.is_stop(phrase):
        return end()
    if re.fullmatch(r"(?:хватит слушать|не слушай(?:те)?|выключи радионяню|отключи радионяню|выключи няню)", said):
        return end() if _monitoring() else "Я не слушаю."
    heard = re.match(r"^(?:послушай(?:те)?|включи радионяню|радионяня)(?:\s+(.+))?$", said)
    if heard:
        who = heard.group(1) or ""
        if not who.strip():
            return "Скажите комнату: послушай Машу или Ваню."
        answer = begin(who)
        return answer if answer is not None else None
    sound = re.fullmatch(r"(включи|выключи|отключи) (?:звук|сигнал) пробуждения (?:ночью|в ночном режиме)", said)
    if sound:
        try:
            return configure_night({"wake_sound": "keep" if sound[1] == "включи" else "off"})
        except ValueError as exc:
            return str(exc)
    if said in ("ночной режим", "спокойной ночи", "доброй ночи", "спокойной ночки") or re.fullmatch(
            r"(?:включи|включить|активируй)\s+ночной режим", said):
        return set_night(True)
    if re.fullmatch(r"(?:выключи|отключи|выключить)\s+ночной режим", said):
        return set_night(False)
    if said in ("доброе утро", "с добрым утром") and night_wanted():
        return set_night(False)
    plan = remind_plan(phrase, speakers(), moscow_now(), t.alarm_when, t.spoken, t.words_to_digits)
    if plan is None:
        return None
    if isinstance(plan, str):
        return plan
    return _accept(plan)


def _entity(row, kind):
    safe = re.sub(r"[^a-z0-9_]", "_", str(row.get("id") or "yse").lower())
    return "binary_sensor.yse_%s_%s" % (safe, kind)


def _ha(method, path, payload=None):
    global _HA_ERR
    t = talk()
    token = t.ha_bearer()
    url = t.ha_url()
    if not token or not url:
        return None
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url + path, data=data, method=method, headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read().decode("utf-8", "replace")
        _HA_ERR = ""
        return json.loads(raw or "{}")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        if _HA_ERR != str(exc.code):
            _HA_ERR = str(exc.code)
            t.log("ha %s" % exc.code)
        return None
    except (OSError, ValueError, urllib.error.URLError):
        if _HA_ERR != "down":
            _HA_ERR = "down"
            t.log("ha down")
        return None


def _put_state(entity, state, attrs):
    doc = _ha("POST", "/api/states/" + entity, {"state": state, "attributes": attrs})
    if isinstance(doc, dict):
        _WROTE[entity] = (state, time.time())
    return doc


def _changed(doc):
    text = str((doc or {}).get("last_changed") or "")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0


def _watcher():
    own = me()
    for row in speakers():
        if row["base"] >= own["base"] or row["self"]:
            continue
        try:
            urllib.request.urlopen("http://127.0.0.1:%d/v1/health" % row["port"], timeout=2).read()
            return False
        except (OSError, urllib.error.URLError):
            continue
    return True


def _post_online(row, up, info):
    device = (info or {}).get("device") or {}
    attrs = {
        "friendly_name": "%s на связи" % row["name"],
        "device_class": "connectivity",
        "icon": "mdi:speaker-wireless",
        "area": row.get("area") or "",
        "device": device,
        "last_heard": (info or {}).get("heard") or "",
        "last_answer": (info or {}).get("answer") or "",
        "last_heard_at": stamp((info or {}).get("heard_at") or 0),
        "last_answer_at": stamp((info or {}).get("answer_at") or 0),
    }
    _put_state(_entity(row, "online"), "on" if up else "off", attrs)


def _notify(row, back):
    nid = "yse-%s" % re.sub(r"[^a-z0-9_]", "_", str(row.get("id") or "yse").lower())
    if back:
        _ha("POST", "/api/services/persistent_notification/dismiss", {"notification_id": nid})
        return
    _ha("POST", "/api/services/persistent_notification/create", {
        "notification_id": nid,
        "title": "Колонка",
        "message": "%s не отвечает." % row["name"],
    })


def _reconcile_night(row):
    entity = _entity(row, "night")
    want = "on" if night_wanted() else "off"
    attrs = {"friendly_name": "Ночной режим, %s" % row["name"], "icon": "mdi:weather-night"}
    doc = _ha("GET", "/api/states/" + entity)
    wrote = _WROTE.get(entity)
    remote = doc.get("state") if isinstance(doc, dict) else ""
    if wrote and remote in ("on", "off") and remote != want and _changed(doc) > wrote[1] + 3:
        set_night(remote == "on")
        return
    _put_state(entity, want, attrs)


def _reconcile_monitor(row):
    entity = _entity(row, "monitor")
    want = "on" if _monitoring() else "off"
    attrs = {"friendly_name": "Радионяня, %s" % row["name"], "icon": "mdi:baby-carriage"}
    if want == "on":
        attrs["who"] = _MON.get("who") or ""
    doc = _ha("GET", "/api/states/" + entity)
    wrote = _WROTE.get(entity)
    remote = doc.get("state") if isinstance(doc, dict) else ""
    if wrote and remote == "off" and want == "on" and _changed(doc) > wrote[1] + 3:
        end()
        want = "off"
    _put_state(entity, want, attrs)


def health_tick():
    row = me()
    _poll_device()
    own = health()
    _post_online(row, own["device"].get("reachable", True), own)
    _reconcile_night(row)
    _reconcile_monitor(row)
    if not _watcher():
        return
    grace = time.time() - _BOOT < 45
    for peer in speakers():
        if peer["self"]:
            continue
        info = None
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/v1/health" % peer["port"], timeout=2) as resp:
                info = json.loads(resp.read().decode("utf-8", "replace") or "{}")
            up = isinstance(info, dict) and info.get("device", {}).get("reachable", True)
        except (OSError, urllib.error.URLError, ValueError):
            up = False
        if not up and grace:
            continue
        prev = _SEEN.get(peer["id"])
        _post_online(peer, up, info if isinstance(info, dict) else None)
        if up and prev is False:
            _notify(peer, True)
        if not up and prev is not False:
            _notify(peer, False)
            talk().log("health off %s" % peer["name"])
        _SEEN[peer["id"]] = up


def loop():
    n = 0
    while True:
        try:
            night_tick()
            remind_tick()
            if n % 6 == 0:
                health_tick()
            n += 1
        except Exception as exc:
            try:
                talk().log("life %s" % type(exc).__name__)
            except Exception:
                pass
        time.sleep(5)


def start():
    global _STARTED
    if _STARTED:
        return
    _STARTED = True
    threading.Thread(target=loop, daemon=True).start()
