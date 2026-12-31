#!/usr/bin/env python3
# Прокладка к чату «Режим ИИ» в поиске Google (google.com/search?udm=50).
# Для колонки это обычный адрес нейросети: POST /v1/chat/completions.
# Браузер — Chromium с постоянным профилем. В Google входят один раз через VNC.

import html
import json
import os
import queue
import re
import socket
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("YSE_GOOGLE_AI_PORT", "18955"))
PROFILE = os.environ.get("YSE_GOOGLE_AI_PROFILE", "/storage/yse/google-ai/profile")
SHOT = os.environ.get("YSE_GOOGLE_AI_SHOT", "/storage/yse/google-ai/last.png")
DISPLAY = os.environ.get("DISPLAY", ":99")
VNC_PORT = int(os.environ.get("YSE_GOOGLE_AI_VNC", "5900"))
WAIT_S = float(os.environ.get("YSE_GOOGLE_AI_WAIT", "26"))
FOLLOW_S = float(os.environ.get("YSE_GOOGLE_AI_FOLLOW", "5"))
PAGES = max(1, int(os.environ.get("YSE_GOOGLE_AI_PAGES", "4")))
jobs = queue.Queue()
state = {"ready": False, "signed_in": False, "problem": "браузер ещё запускается", "vnc": ""}
state_lock = threading.Lock()


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def lan_ip():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 1))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def xvfb_alive():
    """Сокет в /tmp остаётся после остановки Xvfb, и новый браузер тогда стартует вслепую."""
    want = DISPLAY.encode()
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            cmd = open("/proc/%s/cmdline" % name, "rb").read().replace(b"\x00", b" ")
        except OSError:
            continue
        if cmd.startswith(b"Xvfb ") and want in cmd.split():
            return True
    return False


def drop_stale_lock():
    """Файл блокировки дисплея переживает контейнер, а номер процесса в нём уже занят другим."""
    path = "/tmp/.X%s-lock" % DISPLAY.lstrip(":")
    if not os.path.exists(path):
        return
    try:
        pid = int(open(path, encoding="utf-8").read().strip())
        cmd = open("/proc/%d/cmdline" % pid, "rb").read()
    except (OSError, ValueError):
        cmd = b""
    if cmd.startswith(b"Xvfb"):
        return
    try:
        os.remove(path)
    except OSError:
        pass


def ensure_display():
    """Xvfb и VNC, чтобы в Google можно было войти с другого компьютера в сети."""
    os.environ["DISPLAY"] = DISPLAY
    sock = "/tmp/.X11-unix/X" + DISPLAY.lstrip(":")
    if not xvfb_alive():
        drop_stale_lock()
        if os.path.exists(sock):
            try:
                os.remove(sock)
            except OSError:
                pass
        err = open("/tmp/yse-xvfb.err", "ab")
        subprocess.Popen(
            ["Xvfb", DISPLAY, "-screen", "0", "1280x900x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=err, start_new_session=True)
        err.close()
        for _ in range(30):
            if os.path.exists(sock):
                break
            time.sleep(0.1)
        if not os.path.exists(sock):
            try:
                log("xvfb down %s" % open("/tmp/yse-xvfb.err", encoding="utf-8", errors="replace").read()[-200:])
            except OSError:
                log("xvfb down")
    ip = lan_ip()
    with state_lock:
        state["vnc"] = "%s:%d" % (ip, VNC_PORT)
    if subprocess.run(["ss", "-ltn"], capture_output=True, text=True).stdout.find(":%d" % VNC_PORT) < 0:
        subprocess.Popen(
            ["x11vnc", "-display", DISPLAY, "-forever", "-shared", "-nopw",
             "-listen", ip, "-rfbport", str(VNC_PORT), "-noxdamage", "-bg",
             "-o", "/storage/yse/google-ai/vnc.log"])
        log("vnc %s:%d" % (ip, VNC_PORT))


CHROME = {
    "режим ии", "все", "картинки", "видео", "новости", "ещё", "еще",
    "войти", "поиск", "поиск в google",
    "показать все", "показать ещё", "показать еще",
    "перейти к предыдущему запросу", "перейти к следующему запросу",
    "хороший ответ", "плохой ответ", "поделиться", "скопировать", "источники",
    "настройки", "чат",
}


_BUTTON = re.compile(r"перейти к (?:предыдущему|следующему) запросу", re.I)
_SCRIPT = re.compile(
    r"<\s*/?(?:script|style|noscript)\b|\bfunction\s*[\w$]*\s*\([^)]*\)\s*\{|"
    r"\b(?:window|document|self)\s*[.\[]|(?:this\s*[.,]?\s*self|i[_\s-]*toggles|jsowner|jsaction|jscontroller)\b|"
    r"\b(?:getAttribute|querySelector|getElementById|addEventListener)\s*\(|=>\s*\{", re.I)
_UI = re.compile(
    r"общее\s*\d+\s*файл|преобразование речи в текст|добавьте файлы,?\s*инструменты|"
    r"микрофон\s*остановить|отправить\s*отправить|какой ответ лучше\?|ваш отзыв поможет|"
    r"ответ а\s*ответ б|ответ [аб] лучше|благодарим за отзыв|что-то пошло не так|"
    r"ответь по-русски, коротко|двумя предложениями, без списков|учти разговор\.|"
    r"стиль, не пересказывай|(?:^|\n)(?:человек|колонка|вопрос)[:：]|"
    r"исходный запрос[:：]|задайте (?:ещё |еще )?вопрос(?:\s|$)|"
    r"(?:^|(?<=[.!?…])\s+)(?:если (?:вам |тебе )?(?:интересно|хочется|нужно|хотите)|"
    r"могу (?:ещ[её] |также )?(?:рассказать|подсказать|показать)|хотите (?:узнать|посмотреть)|"
    r"похожие запросы|другие вопросы|источники\s*:)", re.I)


def answer_body(text):
    """Проверяется весь снимок до выдачи первого фрагмента, не отдельные токены SSE."""
    text = html.unescape(text or "").replace("\u200b", "").replace("\u2060", "")
    if _SCRIPT.search(text):
        return ""
    return _UI.split(text, maxsplit=1)[0].strip()


def without_buttons(line):
    return " ".join(_BUTTON.sub(" ", line or "").split())


def chrome_line(line):
    """Кнопки страницы Google, а не текст ответа. «Перейти к предыдущему запросу» — как раз такая."""
    low = " ".join(without_buttons(line).lower().replace("ё", "е").split()).strip(" .…:\"'«»")
    if not low:
        return True
    if low in CHROME or low in ("колонка", "вопрос", "ответ") or low.startswith("задайте вопрос") or low.startswith("перейти к "):
        return True
    if "исходный запрос" in low or "ответ в режиме ии" in low or low.startswith("режим ии"):
        return True
    return False


def folded(text):
    return " ".join((text or "").lower().replace("ё", "е").split())


def drop_seen(text, before, earlier=(), question=""):
    """Строка, которая уже была на странице, — это прошлая вкладка, не новый ответ."""
    old = folded(before)
    asked = folded(question)
    prior = {folded(item) for item in earlier if item}
    kept = []
    for raw in (text or "").splitlines():
        line = " ".join(raw.split())
        if not line:
            continue
        low = folded(line)
        # Перенос строки внутри нового ответа может выделить сам вопрос.
        if old and low in old and not (kept and low == asked):
            continue
        if low in prior or any(len(low) > 12 and low in item for item in prior):
            continue
        if "по-русски" in low and ("коротко" in low or "предложен" in low) and len(low.split()) <= 8:
            continue
        if "что-то пошло не так" in low:
            continue
        kept.append(line)
    return "\n".join(kept)


def stale_answer(said, before):
    """Старый ответ с той же вкладки, не новая реплика Google."""
    a = folded(said)
    b = folded(before)
    if not a or not b:
        return False
    if a in b:
        return True
    return len(a) > 32 and a[:32] in b


def reply_only(raw, query):
    """Убирает шапку страницы и облачко с нашим вопросом. Остаётся текст ответа."""
    needle = " ".join((query or "").split())[:48]
    lines = []
    for raw_line in (raw or "").splitlines():
        line = without_buttons(raw_line)
        if not line or chrome_line(line):
            continue
        if needle and needle[:24] in line:
            continue
        if "не пересказывай" in line or "двумя предложениями, без списков" in line:
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def substance(text, question):
    """Текст ответа без кнопки, подписи «Колонка/Вопрос» и повтора самой фразы."""
    low = " ".join(without_buttons(text).lower().replace("ё", "е").split())
    asked = " ".join((question or "").lower().replace("ё", "е").split())
    for mark in ("колонка", "вопрос", "ответ", asked):
        if mark:
            low = low.replace(mark, " ")
    return " ".join(low.split())


def _bare_words(text):
    words = []
    for word in " ".join(without_buttons(text).lower().replace("ё", "е").split()).split():
        bare = word.strip("\"'«».,:;…—!?")
        if bare:
            words.append(bare)
    return words


def novel(text, prompt):
    """Слова ответа, которых не было в отправленном запросе."""
    if not prompt:
        return " ".join(_bare_words(text))
    src = set(_bare_words(prompt))
    return " ".join(word for word in _bare_words(text) if word not in src)


_SENTENCE_END = re.compile(r'(?<!\.)[.!?]+[»”")\]]*(?=\s|$)')
_ABBREVIATION = re.compile(
    r"\b(?:англ|рус|нем|фр|исп|лат|итал|греч|яп|кит|араб|др|род|ум|им|напр|см|ок|"
    r"проф|акад|ул|обл|пер|гг?|вв?|тыс|млн|млрд|руб|т|т\.\s*[деп])\.$", re.I)


def sentence_ends(text):
    """В потоке после «Дэвид (англ.» продолжение может прийти следующим снимком."""
    for end in _SENTENCE_END.finditer(text):
        prefix = text[:end.end()]
        if prefix.count("(") > prefix.count(")"):
            continue
        if end.group() == "." and (_ABBREVIATION.search(prefix) or re.search(r"\b[А-ЯЁA-Z]\.$", prefix)):
            continue
        yield end


def fresh_text(tail, prompt):
    """Убирает из страницы куски, которые мы сами только что туда отправили."""
    parts = []
    for raw in (tail or "").splitlines():
        line = " ".join(raw.split()).strip()
        if not parts and prompt:
            # Google иногда склеивает старый ответ и новый абзац в одну строку.
            while line:
                end = next(sentence_ends(line), None)
                if not end or folded(line[:end.end()]) not in folded(prompt) or novel(line[:end.end()], prompt):
                    break
                line = line[end.end():].lstrip()
        if not line or (not parts and prompt and not novel(line, prompt)):
            continue
        parts.append(line)
    while parts and prompt and not novel(parts[-1], prompt):
        parts.pop()
    return "\n".join(parts).strip()


def answer_after(raw, question, before="", prompt=""):
    """Начало ответа — за отдельной строкой запроса, а не за его повтором в ответе."""
    q = folded(question)
    if not q:
        return ""
    if before and raw.startswith(before + "\n"):
        raw = raw[len(before):]
    packed = folded(prompt)
    marks = {q, "вопрос: " + q, packed}
    lines = raw.splitlines()
    # В русской выдаче перед ответом стоит отдельный заголовок со всем запросом.
    # Он точнее видимой строки вопроса, особенно при повторе в той же вкладке.
    start = None
    for i, line in enumerate(lines):
        mark = folded(without_buttons(line))
        if mark and mark in marks and start is None:
            start = i + 1
        header = re.fullmatch(r'ответ в режиме ии, исходный запрос[:：]\s*["«“](.+)["»”]', mark)
        if header and header[1] in marks:
            start = i + 1
    if start is None:
        return ""
    tail = answer_body("\n".join(lines[start:]))
    tail = drop_seen(reply_only(tail, ""), before, question=q)
    return fresh_text(tail, prompt or question)


def complete_text(text):
    """Не более двух целых предложений в пределах лимита колонки."""
    cut = 0
    for n, end in enumerate(sentence_ends(text)):
        if n >= 2 or end.end() > 280 or end.group().startswith(".."):
            break
        cut = end.end()
    return text[:cut]


def stream_delta(said, emitted):
    """Кусок до конца новой фразы. Незаконченное предложение не отдаём — колонка его не скажет."""
    if not said or (emitted and not said.startswith(emitted)):
        return ""
    return complete_text(said)[len(emitted or ""):]


def incomplete_line(line):
    """Строка без конца предложения. Незакрытая скобка и сокращение — ещё не конец фразы."""
    if any(True for _ in sentence_ends(line)):
        return False
    if line.count("(") > line.count(")"):
        return False
    if _ABBREVIATION.search(line):
        return False
    return True


def spoken(text):
    """Текст для колонки: абзацы ответа, без меню-списка в конце и без ссылок."""
    # Google рвёт фразу маркерами выделения вокруг числа. Их нужно снять до разбора строк.
    text = re.sub(r"\s*\[(?:Начало|Конец) выделения\]\s*", " ", text or "", flags=re.I)
    text = answer_body(text)
    lines = []
    bullets = []
    hit_bullet = False
    raw_lines = []
    for raw in (text or "").splitlines():
        line = without_buttons(raw)
        if not line or chrome_line(line):
            continue
        low = line.lower().replace("ё", "е")
        if low.startswith("выполняю поиск"):
            line = re.sub(r"^выполняю поиск\s*", "", line, flags=re.I).strip()
            if not line:
                continue
        raw_lines.append(line)
    for index, line in enumerate(raw_lines):
        low = line.lower().replace("ё", "е")
        if re.match(r"^(краткая сводка|регион\s*/|хотите узнать)", low):
            break
        if line[:1] in "•-*·" or re.match(r"^\d+[.)]\s", line):
            hit_bullet = True
            bullets.append(re.sub(r"^[•\-*·]\s*|^\d+[.)]\s*", "", line))
            continue
        if hit_bullet:
            break
        nxt = raw_lines[index + 1] if index + 1 < len(raw_lines) else ""
        if incomplete_line(line) and nxt and not nxt[:1].islower() and not incomplete_line(nxt):
            continue
        if incomplete_line(line) and nxt and incomplete_line(nxt) and not nxt[:1].islower():
            continue
        lines.append(line)
        # За завершённым абзацем Google рисует карточки источников и варианты продолжения.
        paragraph = re.sub(r"\s*\[\d+\]$", "", " ".join(lines))
        if any(end.end() == len(paragraph) for end in sentence_ends(paragraph)):
            break
    body = " ".join(lines) if lines else " ".join(bullets[:3])
    body = re.sub(r"https?://\S+|www\.\S+", " ", body, flags=re.I)
    body = re.sub(r"\(\s*\d+[\d.,]*\s*миль[^)]*\)", " ", body)
    body = re.sub(r"\[\d+\]", " ", body)
    body = re.sub(r"\s*[·•]\s*\S+(?:\s+\S+){0,2}\s*$", " ", body)
    body = re.split(r"(?i)(?<=[.!?])\s+уточните|\s+(?:краткая сводка|регион\s*/)", body)[0]
    body = " ".join(body.split()).lstrip("\"'«»“” ")
    body = re.sub(r"\s+([,.;:!?])", r"\1", body)
    return complete_text(body)


def pack_query(messages, include_history=True, include_system=True):
    """Реплики текущего запроса. Характер кладётся только когда открывается новый чат."""
    system = ""
    turns = []
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if not isinstance(item.get("content"), str):
            continue
        content = " ".join(item["content"].split())
        if not content:
            continue
        if role == "system":
            if include_system:
                system = content[:3500]
            continue
        if role not in ("user", "assistant"):
            continue
        if role == "user":
            turns.append(("user", content[:400]))
        elif role == "assistant":
            turns.append(("assistant", content[:300]))
    if not turns or turns[-1][0] != "user":
        return "", "", []
    last = turns.pop()[1]
    if not include_history:
        packed = ("%s Вопрос: %s" % (system, last)) if system else last
        return packed, last, [last]
    history = []
    while len(turns) >= 2 and len(history) < 2:
        if turns[-2][0] != "user" or turns[-1][0] != "assistant":
            break
        history.insert(0, (turns[-2][1], turns[-1][1]))
        del turns[-2:]
    users = [user for user, _ in history] + [last]
    if history:
        bits = " ".join("Человек: %s Колонка: %s" % pair for pair in history)
        body = ("Ответь по-русски, коротко, двумя предложениями, без списков. "
                "Учти разговор. %s Вопрос: %s" % (bits, last))
    else:
        body = last
    packed = ("%s %s" % (system, body)).strip() if system else body
    return packed, last, users


class Chat:
    def __init__(self):
        self.play = None
        self.ctx = None
        self.page = None
        self.slots = []
        self.sent = []
        self.last_text = ""

    def start(self):
        from playwright.sync_api import sync_playwright
        os.makedirs(PROFILE, exist_ok=True)
        self.play = sync_playwright().start()
        self.ctx = self.play.chromium.launch_persistent_context(
            PROFILE,
            headless=False,
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            viewport={"width": 1280, "height": 900},
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
        )
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        aim = "https://www.google.com/search?hl=ru&gl=ru&udm=50"
        self.page.goto(aim, wait_until="domcontentloaded", timeout=30000)
        self.accept_cookies()
        self.slots = [self._slot(self.page, 0)]
        for n in range(1, PAGES):
            try:
                page = self.ctx.new_page()
                page.goto(aim, wait_until="domcontentloaded", timeout=30000)
                self.page = page
                self.accept_cookies()
                self.slots.append(self._slot(page, n))
            except Exception as exc:
                log("page %d %s" % (n, type(exc).__name__))
                break
        self.page = self.slots[0]["page"]
        self.refresh_state("")
        log("browser ready signed_in=%s pages=%d" % (state["signed_in"], len(self.slots)))

    def signed_in(self):
        try:
            names = {item["name"] for item in self.ctx.cookies("https://www.google.com")}
        except Exception:
            return False
        return "SAPISID" in names or "SID" in names

    def refresh_state(self, problem):
        with state_lock:
            state["ready"] = self.page is not None
            state["signed_in"] = self.signed_in()
            state["problem"] = problem

    def accept_cookies(self):
        for label in ("Принять все", "Accept all", "Я согласен"):
            try:
                btn = self.page.get_by_role("button", name=label)
                if btn.count():
                    btn.first.click(timeout=1500)
                    return
            except Exception:
                continue

    def problem(self):
        url = self.page.url or ""
        if "google.com/sorry" in url or "/sorry/" in url:
            return "captcha"
        if "accounts.google.com" in url:
            return "login"
        try:
            head = self.page.inner_text("body")[:1500].lower()
        except Exception:
            return ""
        if "необычн" in head and "трафик" in head:
            return "captcha"
        if "unusual traffic" in head:
            return "captcha"
        return ""

    def extract(self):
        try:
            return self.page.evaluate("""() => {
                const main = document.querySelector('[role="main"]')
                    || document.querySelector('main')
                    || document.querySelector('#rso')
                    || document.body;
                // innerText у отсоединённого cloneNode эквивалентен textContent:
                // он возвращает в том числе скрипты и скрытые панели.
                const skip = 'script,style,noscript,template,svg,nav,aside,footer,form,input,' +
                    'textarea,button,[hidden],[inert],[aria-hidden="true"],[contenteditable="true"],' +
                    '[role="navigation"],[role="dialog"],[role="listbox"],[role="textbox"],[role="toolbar"],' +
                    '[role="complementary"],[role="menu"],[role="option"],[role="tablist"]';
                const lines = [];
                const walk = node => {
                    if (node.nodeType === Node.TEXT_NODE) {
                        lines.push(node.nodeValue);
                        return;
                    }
                    if (node.nodeType !== Node.ELEMENT_NODE || node.matches(skip)) return;
                    const style = getComputedStyle(node);
                    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return;
                    if (node.matches('a[href]') && !node.closest('p,li') && (node.innerText || '').length < 80) return;
                    const block = node.tagName === 'BR' || /^(block|flex|grid|list-item|table-row)$/.test(style.display);
                    if (block) lines.push('\\n');
                    node.childNodes.forEach(walk);
                    if (block) lines.push('\\n');
                };
                walk(main);
                return lines.join('').replace(/[ \\t]+/g, ' ').replace(/\\s*\\n\\s*/g, '\\n').trim();
            }""") or ""
        except Exception:
            return ""

    def shot(self):
        try:
            self.page.screenshot(path=SHOT, full_page=False)
        except Exception as exc:
            log("shot %s" % type(exc).__name__)

    def wait_answer(self, question, before, prompt="", emit=None, limit=None):
        """Первую фразу отдаём сразу, как только на странице появилась точка. Дальше — пока текст не устоится."""
        deadline = time.time() + (WAIT_S if limit is None else float(limit))
        last = ""
        stable = 0
        emitted = ""
        t0 = time.time()
        while time.time() < deadline:
            found = self.problem()
            if found:
                self.shot()
                return found, emitted
            self.accept_cookies()
            raw = self.extract()
            if raw == before:
                time.sleep(0.1)
                continue
            text = answer_after(raw, question, before, prompt)
            if len(text) > 15:
                said = spoken(text)
                if not said or chrome_line(said) or stale_answer(said, before):
                    time.sleep(0.1)
                    continue
                piece = stream_delta(said, emitted) if emit else ""
                if piece:
                    if not emitted:
                        log("first %.1fs" % (time.time() - t0))
                    emitted += piece
                    emit(piece)
                    if len(list(sentence_ends(emitted))) >= 2:
                        return "", emitted
                if text == last:
                    stable += 1
                    if stable >= 2:
                        said = spoken(text)
                        rest = said[len(emitted):] if emitted and said.startswith(emitted) else (
                            "" if emitted else said)
                        if emit and rest:
                            if not emitted:
                                log("first %.1fs" % (time.time() - t0))
                            emit(rest)
                            emitted += rest
                        return "", said or emitted
                else:
                    last = text
                    stable = 0
            else:
                last = ""
                stable = 0
            time.sleep(0.1)
        self.shot()
        said = spoken(last) if last else emitted
        rest = said[len(emitted):] if emitted and said.startswith(emitted) else (
            "" if emitted else said)
        if emit and rest:
            emit(rest)
            emitted += rest
        return ("", emitted or said) if (emitted or said) else ("empty", "")

    def type_follow(self, text, slot=None, timeout=800):
        for finder in (
            lambda: self.page.get_by_placeholder("Задайте вопрос"),
            lambda: self.page.get_by_role("textbox", name="Задайте вопрос"),
            lambda: self.page.locator("textarea, div[contenteditable='true']"),
        ):
            try:
                box = finder().last
                box.click(timeout=timeout)
                box.fill(text, timeout=timeout)
                box.press("Enter")
                return True
            except Exception:
                continue
        return False

    def debug(self):
        self.shot()
        info = {"url": "", "title": "", "text": "", "problem": "no page"}
        if self.page is None:
            return info
        try:
            info["url"] = self.page.url
            info["title"] = self.page.title()
            info["text"] = (self.extract() or "")[:1500]
            info["problem"] = self.problem()
        except Exception as exc:
            info["problem"] = type(exc).__name__
        return info

    def search(self, question, emit=None):
        before = self.extract()
        quoted = urllib.parse.quote(question)
        log("search %s" % question[:80])
        if len(quoted) > 1800:
            self.page.goto("https://www.google.com/search?hl=ru&gl=ru&udm=50",
                           wait_until="domcontentloaded", timeout=30000)
            self.accept_cookies()
            if not self.type_follow(question, timeout=5000):
                return "empty", ""
        else:
            self.page.goto("https://www.google.com/search?hl=ru&gl=ru&udm=50&q=" + quoted,
                           wait_until="commit", timeout=30000)
            self.accept_cookies()
        return self.wait_answer(question, before, question, emit)

    def ask(self, messages, emit=None):
        packed, question, users = pack_query(messages)
        if not packed:
            msg = "Повторите вопрос."
            if emit:
                emit(msg)
            return msg
        if self.page is None:
            self.start()
        found, text = "", ""
        already = "udm=50" in (self.page.url or "")
        typed = False
        if already:
            typed = self.type_follow(question)
            if typed:
                log("follow %s" % question[:80])
                # Снимок после Enter: на странице ещё старый ответ, нового нет.
                time.sleep(0.2)
                before = self.extract()
                found, text = self.wait_answer(question, before, question, emit, FOLLOW_S)
        if not text and found not in ("captcha", "login"):
            if typed:
                log("follow empty, search")
            found, text = self.search(packed, emit)
        if found == "captcha":
            self.refresh_state("captcha")
            msg = "Google просит проверку. Откройте экран сервера, порт %d." % VNC_PORT
            if emit and not text:
                emit(msg)
            return msg
        if found == "login":
            self.refresh_state("login")
            msg = "Нужно войти в Google. Экран сервера открыт на порту %d." % VNC_PORT
            if emit and not text:
                emit(msg)
            return msg
        if not text:
            self.refresh_state(found or "empty")
            msg = "Google ничего не ответил."
            if emit:
                emit(msg)
            return msg
        self.sent = users
        self.last_text = text
        self.refresh_state("")
        said = spoken(text)
        log("answer %s" % said[:120])
        return said or "Google ничего не ответил."


    def _slot(self, page, n):
        return {
            "owner": None, "last_done": 0.0,
            "page": page, "n": n, "job": None, "question": "", "users": [],
            "before": "", "prompt": "", "packed": "", "deadline": 0.0, "mode": "",
            "last": "", "stable": 0, "emitted": "", "t0": 0.0, "typed": False,
            "searched": False, "previous": "",
        }

    def _bind(self, slot):
        self.page = slot["page"]

    def _free(self):
        for slot in self.slots:
            if slot["job"] is None:
                return slot
        return None

    def _for_speaker(self, speaker):
        if speaker:
            for slot in self.slots:
                if slot["owner"] == speaker:
                    return slot
        return min((s for s in self.slots if s["job"] is None),
                   key=lambda s: s["last_done"], default=None)

    def _emit(self, slot, piece):
        job = slot["job"]
        if piece and job is not None and job.get("stream"):
            job["chunks"].put(piece)

    def _close_job(self, slot, text):
        job = slot["job"]
        text = answer_body(text) or slot["emitted"] or "Google не вернул текст ответа."
        slot["last_done"] = time.time()
        slot["previous"] = slot["question"] if slot["last"] else ""
        job["out"] = text
        if job.get("stream"):
            if slot["emitted"] and text.startswith(slot["emitted"]):
                tail = text[len(slot["emitted"]):]
                if tail:
                    job["chunks"].put(tail)
            elif not slot["emitted"] and text:
                job["chunks"].put(text)
            job["chunks"].put(None)
        job["done"].set()
        log("answer p%d chars=%d" % (slot["n"], len(text)))
        slot["job"] = None
        slot["mode"] = ""
        slot["typed"] = False
        slot["searched"] = False

    def _begin_search(self, slot):
        self._bind(slot)
        prompt = slot["prompt"]
        quoted = urllib.parse.quote(prompt)
        log("search p%d" % slot["n"])
        slot["searched"] = True
        try:
            if len(quoted) > 1800:
                self.page.goto("https://www.google.com/search?hl=ru&gl=ru&udm=50",
                               wait_until="domcontentloaded", timeout=30000)
                self.accept_cookies()
                if not self.type_follow(prompt, slot, timeout=5000):
                    self._fail(slot, "empty")
                    return
                slot["typed"] = True
            else:
                self.page.goto("https://www.google.com/search?hl=ru&gl=ru&udm=50&q=" + quoted,
                               wait_until="commit", timeout=30000)
                slot["typed"] = False
        except Exception as exc:
            log("goto %s" % type(exc).__name__)
            self._fail(slot, "empty")
            return
        self.accept_cookies()
        slot["mode"] = "wait"
        slot["deadline"] = time.time() + WAIT_S
        slot["t0"] = time.time()
        slot["last"] = ""
        slot["stable"] = 0

    def submit(self, job):
        """False — все вкладки заняты, вопрос остаётся в очереди."""
        if not self.slots:
            job["out"] = "Нейросеть не отвечает."
            if job.get("stream"):
                job["chunks"].put(job["out"])
                job["chunks"].put(None)
            job["done"].set()
            return True
        if job.get("op") == "debug":
            if self._free() is None:
                return False
            job["out"] = self.debug()
            job["done"].set()
            return True
        speaker = job.get("speaker") or ""
        slot = self._for_speaker(speaker)
        if slot is None or slot["job"] is not None:
            return False
        packed, question, users = pack_query(job["messages"], include_history=bool(speaker))
        if not packed:
            job["out"] = "Повторите вопрос."
            if job.get("stream"):
                job["chunks"].put(job["out"])
                job["chunks"].put(None)
            job["done"].set()
            return True
        slot["job"] = job
        slot["question"] = question
        # Новый чат получает характер. Продолжение того же чата — только вопрос.
        slot["packed"] = packed
        slot["prompt"] = packed
        slot["users"] = users
        slot["emitted"] = ""
        slot["last"] = ""
        slot["stable"] = 0
        self._bind(slot)
        # Чат колонки не сбрасывается по паузе: тот же владелец продолжает ту же страницу.
        follow = bool(speaker and speaker == slot["owner"] and slot["last_done"])
        slot["before"] = self.extract() if slot["last_done"] else ""
        slot["owner"] = speaker
        if follow and "udm=50" in (self.page.url or "") and self.type_follow(question, slot):
            log("follow p%d %s" % (slot["n"], speaker))
            # На странице теперь только вопрос. Разбор ответа не должен вычитать характер.
            slot["prompt"] = question
            slot["mode"] = "settle"
            slot["deadline"] = time.time() + 0.2
            slot["typed"] = True
            slot["searched"] = False
            return True
        self._begin_search(slot)
        return True

    def pump(self):
        for slot in self.slots:
            if slot["job"] is not None and slot["mode"]:
                self._step(slot)

    def _step(self, slot):
        self._bind(slot)
        try:
            self.page.evaluate("1")
        except Exception:
            pass
        if slot["job"] is None:
            return
        if slot["job"].get("cancel"):
            self._fail(slot, "empty")
            return
        if slot["mode"] == "settle":
            if time.time() < slot["deadline"]:
                return
            slot["mode"] = "wait"
            slot["deadline"] = time.time() + FOLLOW_S
            slot["t0"] = time.time()
            slot["last"] = ""
            slot["stable"] = 0
        if slot["mode"] != "wait":
            return
        # Поток формируем только из видимого ответа. Сетевые блоки содержат также JS и интерфейс.
        if time.time() > slot["deadline"]:
            if slot["typed"] and not slot["searched"] and not slot["emitted"] and not slot["last"]:
                log("follow empty p%d, search" % slot["n"])
                slot["prompt"] = slot["packed"] or slot["prompt"]
                self._begin_search(slot)
                return
            said = spoken(slot["last"]) if slot["stable"] else slot["emitted"]
            if said:
                self.refresh_state("")
                self._close_job(slot, said)
            else:
                self._fail(slot, "empty")
            return
        found = self.problem()
        if found:
            self.shot()
            self._fail(slot, found)
            return
        self.accept_cookies()
        raw = self.extract()
        text = answer_after(raw, slot["question"], slot["before"], slot["prompt"])
        if not text or raw == slot["before"]:
            slot["last"] = ""
            slot["stable"] = 0
            return
        said = spoken(text)
        if not said or chrome_line(said) or stale_answer(said, slot["before"]):
            slot["last"] = ""
            slot["stable"] = 0
            return
        if text != slot["last"]:
            slot["last"] = text
            slot["stable"] = 0
            return
        if slot["emitted"] and not said.startswith(slot["emitted"]):
            at = said.find(slot["emitted"].strip())
            if 0 <= at <= 8:
                slot["emitted"] = said[:at] + slot["emitted"].strip()
        piece = stream_delta(said, slot["emitted"])
        if piece:
            if not slot["emitted"]:
                log("first p%d %.1fs" % (slot["n"], time.time() - slot["t0"]))
            slot["emitted"] += piece
            self._emit(slot, piece)
            if len(list(sentence_ends(slot["emitted"]))) >= 2:
                self.refresh_state("")
                self._close_job(slot, slot["emitted"])
                return
        slot["stable"] += 1
        if slot["stable"] >= (4 if said.endswith((".", "!", "?", "…")) else 10):
            self.refresh_state("")
            self._close_job(slot, said if said.startswith(slot["emitted"]) else slot["emitted"])

    def _fail(self, slot, found):
        if slot["emitted"]:
            self.refresh_state("")
            self._close_job(slot, slot["emitted"])
            return
        if found == "captcha":
            self.refresh_state("captcha")
            msg = "Google просит проверку. Откройте экран сервера, порт %d." % VNC_PORT
        elif found == "login":
            self.refresh_state("login")
            msg = "Нужно войти в Google. Экран сервера открыт на порту %d." % VNC_PORT
        else:
            self.refresh_state(found or "empty")
            msg = "Google ничего не ответил."
        self._close_job(slot, msg)


def worker():
    chat = Chat()
    try:
        chat.start()
    except Exception as exc:
        log("browser fail %s" % exc)
        with state_lock:
            state["problem"] = "браузер не запустился"
    pending = []
    while True:
        try:
            chat.pump()
        except Exception as exc:
            log("pump %s" % type(exc).__name__)
        try:
            while True:
                pending.append(jobs.get_nowait())
        except queue.Empty:
            pass
        still = []
        for job in pending:
            if job.get("cancel"):
                if not job["done"].is_set():
                    job["out"] = job.get("out") or "Google не успел ответить."
                    if job.get("stream"):
                        job["chunks"].put(None)
                    job["done"].set()
                continue
            try:
                if not chat.submit(job):
                    still.append(job)
            except Exception as exc:
                log("ask fail %s" % type(exc).__name__)
                job["out"] = "Нейросеть не отвечает."
                if job.get("stream"):
                    job["chunks"].put(job["out"])
                    job["chunks"].put(None)
                job["done"].set()
        pending = still
        time.sleep(0.1)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def send_json(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/v1/debug", "/debug"):
            job = {"op": "debug", "done": threading.Event(), "out": {}}
            jobs.put(job)
            job["done"].wait(15)
            self.send_json(200, job["out"] if isinstance(job["out"], dict) else {"error": job["out"]})
            return
        if path not in ("/health", "/v1/health"):
            self.send_error(404)
            return
        with state_lock:
            self.send_json(200, dict(state, ok=True))

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self.send_error(404)
            return
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            self.send_json(403, {"error": "only local"})
            return
        length = int(self.headers.get("Content-Length") or "0")
        try:
            payload = json.loads(self.rfile.read(length) if 0 < length < 200000 else b"{}")
        except ValueError:
            self.send_json(400, {"error": "json"})
            return
        stream = bool(payload.get("stream"))
        speaker = (self.headers.get("X-Yse-Base") or "").strip()
        job = {
            "speaker": speaker,
            "messages": payload.get("messages") or [],
            "done": threading.Event(),
            "out": "",
            "stream": stream,
            "chunks": queue.Queue(),
            "cancel": False,
        }
        jobs.put(job)
        if stream:
            self.close_connection = True
            self.protocol_version = "HTTP/1.0"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            while True:
                try:
                    item = job["chunks"].get(timeout=WAIT_S + 12)
                except queue.Empty:
                    job["cancel"] = True
                    item = "Google не успел ответить."
                    self.wfile.write(self._sse_delta(item))
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return
                if item is None:
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return
                self.wfile.write(self._sse_delta(item))
                self.wfile.flush()
            return
        if not job["done"].wait(WAIT_S + 12):
            job["cancel"] = True
            self.send_json(200, completion("Google не успел ответить."))
            return
        self.send_json(200, completion(job["out"]))

    def _sse_delta(self, text):
        payload = json.dumps({
            "id": "chatcmpl-google-ai",
            "object": "chat.completion.chunk",
            "choices": [{
                "index": 0,
                "delta": {"content": text},
                "finish_reason": None,
            }],
        }, ensure_ascii=False)
        return ("data: %s\n\n" % payload).encode("utf-8")


def completion(text):
    return {
        "id": "chatcmpl-google-ai",
        "object": "chat.completion",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
    }


def main():
    os.makedirs(os.path.dirname(PROFILE), exist_ok=True)
    ensure_display()
    threading.Thread(target=worker, daemon=True).start()
    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    log("listen 127.0.0.1:%d" % PORT)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
