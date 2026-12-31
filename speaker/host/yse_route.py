# Маршрут фразы до любого включения. Комнаты и устройства приходят снаружи, из реестра дома.
import datetime
import re

VERBS = re.compile(
    r"^(включи|включите|выключи|выключите|отключи|отключите|зажги|погаси|открой|откройте|"
    r"закрой|закройте|запусти|запустите|останови|остановите|поставь|поставьте|сделай|сыграй|играй)\w*"
)
OFF = re.compile(r"^(выключ|отключ|погас|закро|останови)")
PLAYER = ("музык", "плейлист", "волн", "песн", "трек", "альбом", "исполнител")
TEMP = ("температур", "градус")
OUTDOOR = ("улиц", "окн", "снаружи", "дворе", "погод", "прогноз")
QUESTION = {
    "что", "кто", "как", "где", "когда", "почему", "зачем", "какая", "какой", "какие",
    "какое", "каких", "какую", "какого", "какому", "каким", "какими", "сколько", "куда",
}
HERE = {"комната", "комнате", "комнату", "комнаты", "комнатой", "этой", "этом"}
HOME_VERB = re.compile(
    r"^(включи|включите|выключи|выключите|отключи|отключите|зажги|погаси|открой|откройте|"
    r"закрой|закройте|запусти|запустите|останови|остановите)\w*"
)
_ENDINGS = {
    "", "а", "я", "у", "ю", "е", "о", "ы", "и",
    "ой", "ою", "ей", "ею", "ий", "ый", "ая", "яя", "ое", "ее", "ую", "юю",
    "ом", "ем", "ах", "ях", "ам", "ям", "ов", "ев",
    "ого", "ему", "ими", "ыми", "ых", "их",
    "ный", "ная", "ное", "ные",
}
FILLER = {
    "а", "и", "ну", "да", "не", "же", "ли", "бы", "то", "вот", "там", "тут", "здесь",
    "в", "во", "на", "у", "к", "с", "со", "о", "об", "про", "для", "по",
    "пожалуйста", "давай", "мне", "мой", "моя", "мою", "мое", "моё",
    "весь", "вся", "всё", "все", "это", "этот", "эта", "эту",
    "колонка", "колонку", "джарвис",
}
JOIN = re.compile(r"\s*(?:,|\bа также\b|\bа потом\b|\bпотом\b|\bзатем\b|\bи\b)\s*")
MARK = re.compile(r"(?:(?:поставь |мне )?(лайк|дизлайк|не нравится|нравится)|"
                  r"(классный трек|добавь (?:этот трек |эту песню )?в (?:избранное|любимые)))(?: пожалуйста)?")


def norm(text):
    return " ".join(re.sub(r"[^0-9a-zа-яё\s-]", " ", (text or "").lower().replace("ё", "е")).split())


def tokens(text):
    return re.findall(r"[a-zа-я0-9]+", norm(text))


class Rooms(list):
    """Для планировщика это список канонических названий, для привязки — индекс реестра HA."""
    def __init__(self, names, aliases=None, ids=None, stations=None):
        super().__init__(names)
        self.aliases = aliases or {}
        self.ids = ids or {}
        self.stations = stations or {}

    def assigned(self, name, fallback):
        # Назначение устройства в HA важнее старого env после переезда колонки.
        linked = self.stations.get(norm(name), [])
        if len(linked) == 1 and linked[0]:
            return linked[0]
        if fallback in self.ids:
            return self.ids[fallback]
        hits = [a for a in self if norm(fallback) in {norm(v) for v in [a, *self.aliases.get(a, [])]}]
        return hits[0] if len(hits) == 1 else (fallback if not self else "")


# Реестр определяет доступность сервиса; здесь только перевод смысла глагола.
_SPECIAL = {
    "cover": ("open_cover", "close_cover"), "lock": ("unlock", "lock"),
    "valve": ("open_valve", "close_valve"), "vacuum": ("start", "stop"),
    "button": ("press", ""), "input_button": ("press", ""), "scene": ("turn_on", ""),
    "script": ("turn_on", ""), "automation": ("trigger", ""),
}
_BASIC = ("turn_on", "turn_off")
_PHYSICAL = re.compile(r"(?:^|[._\s-])(?:module[_ .-]*\d+|ptvo)(?:[._\s-]|$)", re.I)


def service_pair(domain, services):
    """Никаких произвольных HA-сервисов из текста. Только адресные действия без параметров."""
    offered = services.get(domain) or {}
    if domain in ("homeassistant", "media_player", "remote", "camera", "siren", "alarm_control_panel"):
        return {}
    result = {}
    for direction, name in zip(("on", "off"), _SPECIAL.get(domain, _BASIC)):
        if not name or name not in offered:
            continue
        spec = offered[name] or {}
        if any(v.get("required") and "default" not in v for k, v in (spec.get("fields") or {}).items()
               if k != "entity_id" and isinstance(v, dict)):
            continue
        result[direction] = name
    return result


def action_service(item, on):
    if "services" in item:
        return item["services"].get("on" if on else "off", "")
    return _SPECIAL.get(item["domain"], _BASIC)[0 if on else 1]


def _aliases(values, name):
    return sorted({v.strip() for v in values or [] if isinstance(v, str) and norm(v) and norm(v) != norm(name)})


def build_catalog(rooms, devices, entries, states, services, exposed=None):
    """Чистая сборка голосовой модели. Идентификаторы, имена, связи и действия — из текущего HA."""
    ids = {a["area_id"]: a["name"] for a in rooms if a.get("name")}
    if len({norm(name) for name in ids.values()}) != len(ids):
        raise ValueError("duplicate area names")
    aliases = {a["name"]: _aliases(a.get("aliases"), a["name"]) for a in rooms if a.get("name")}
    areas = Rooms(list(ids.values()), aliases, ids)
    by_device = {d["id"]: d for d in devices}
    domains = {d: service_pair(d, services) for d in services}
    entities = []
    for state in states:
        eid = state["entity_id"]
        domain = eid.partition(".")[0]
        entry = entries.get(eid, {})
        device = by_device.get(entry.get("device_id"), {})
        if entry.get("disabled_by") or device.get("disabled_by"):
            continue
        area = ids.get(entry.get("area_id") or device.get("area_id"), "")
        attrs = state.get("attributes") or {}
        name = entry.get("name") or attrs.get("friendly_name") or entry.get("original_name") or ""
        if entry.get("platform") == "yse_station":
            if domain == "media_player":
                for key in {norm(v) for v in (name, device.get("name"), device.get("name_by_user"))} - {""}:
                    areas.stations.setdefault(key, []).append(area)
            continue
        if not name or entry.get("hidden_by") or entry.get("entity_category") or not domains.get(domain):
            continue
        if any(_PHYSICAL.search(v or "") for v in (eid, name, device.get("name"), device.get("name_by_user"))):
            continue
        if domain in ("light", "switch") and re.fullmatch(r"\d{2}", device.get("name_by_user") or device.get("name") or ""):
            continue
        virtual = eid.endswith("_vrt")
        voice = ((exposed or {}).get(eid) or {}).get("conversation")
        # У обычной техники HA без обёртки допустимы основные функции реального
        # прибора в комнате. Отсутствие записи Assist не разрешает произвольные сервисы.
        native = bool(area and device and domain in ("light", "switch", "fan", "climate", "humidifier", "cover", "vacuum"))
        if voice is False or not (virtual or voice or native):
            continue
        allowed = dict(domains[domain])
        features = attrs.get("supported_features")
        if isinstance(features, int) and domain in ("cover", "valve", "vacuum"):
            masks = (8192, 8) if domain == "vacuum" else (1, 2)
            for key, mask in zip(("on", "off"), masks):
                if not features & mask:
                    allowed.pop(key, None)
        modes = set(attrs.get("supported_color_modes") or ())
        if domain == "light" and "on" in allowed and modes - {"unknown", "onoff"}:
            allowed["brightness_pct"] = "turn_on"
        if (domain == "cover" and isinstance(features, int) and features & 4
                and "set_cover_position" in services[domain]):
            allowed["position"] = "set_cover_position"
        if not allowed:
            continue
        values = list(entry.get("aliases") or [])
        if attrs.get("friendly_name"):
            values.append(attrs["friendly_name"])
        entities.append({"id": eid, "domain": domain, "area": area, "name": name, "assist": bool(voice),
                         "native": native and not virtual,
                         "aliases": _aliases(values, name), "services": allowed,
                         "state": state.get("state", "unknown")})
    return entities, areas


def same(left, right):
    """Окончание, не общий кусок. «ёлку» = «елка», «спать» не равно «спальня». СУ и ТВ — только целиком."""
    if left == right:
        return True
    if len(left) < 3 or len(right) < 3:
        return False
    common = 0
    for a, b in zip(left, right):
        if a != b:
            break
        common += 1
    if common < 3:
        return False
    return left[common:] in _ENDINGS and right[common:] in _ENDINGS


def content(text):
    return [word for word in tokens(text) if word not in FILLER and word not in QUESTION and not VERBS.match(word)]


def player_word(word):
    return (word.startswith(PLAYER) and not word.startswith(("волнуешь", "волнует", "волнени", "музыкант")))


_PLAY = {"включи", "включите", "поставь", "поставьте", "запусти", "запустите", "играй", "сыграй"}
_MUSIC_START = re.compile(
    r"^(?:(?:а|ну|теперь|пожалуйста) )*(?:(?:давай )?(?:включи(?:те)?|поставь(?:те)?|"
    r"запусти(?:те)?|играй|сыграй|вруби|врубай|сделай(?:те)?|послушаем)|хочу послушать|давай) ")
_LIKES = re.compile(
    r"(?:(?:мой |мои |мою |мое )?(?:(?:самое |самые )?(?:любимое|избранное|лайки|"
    r"(?:любимые|избранные|понравившиеся|лайкнутые)(?: песни| треки| композиции)?|"
    r"любимую (?:музыку|песню)|любимый (?:трек|плейлист)))|мою музыку|моя музыка|мой плейлист|мои (?:треки|песни)|"
    r"(?:(?:все )?то |музыку |песни |треки |все )?(?:что |котор(?:ые|ая|ую) )?мне (?:нравится|нравятся|понравилось|понравились)|"
    r"(?:(?:все )?то что|музыку которую|(?:песни|треки) которые) я (?:люблю|лайкнул|лайкнула)|"
    r"(?:музыку |песни |треки )?из (?:моего )?избранного)")
_GENERATED = {"дежавю", "премьера", "тайник", "плейлист дня"}
_STATION_SKIP = {
    "что", "то", "нибудь", "что-то", "что-нибудь", "чтонибудь",
    "какой", "какая", "какое", "какие", "какой-нибудь", "какая-нибудь",
    "какое-нибудь", "какие-нибудь", "музыку", "музыка", "музыке",
    "песню", "песня", "песни", "трек", "треки", "пожалуйста", "мне",
    "самое", "самый", "самую", "самые", "для", "под", "в", "во", "на",
    "стиле", "жанре", "сделай", "сделайте",
}
# Снимок станций Яндекс Музыки: жанр, настроение, занятие, эпоха.
# Совпадение по названию каталога, не по заранее выписанным фразам.
_STATIONS = (
    ("genre:pop", "Поп"), ("genre:meditation", "Музыка для медитации"),
    ("genre:reggaeton", "Реггетон"), ("genre:rusestrada", "Русская эстрада"),
    ("genre:rusrock", "Русский рок"), ("genre:films", "Музыка из фильмов"),
    ("genre:vocal", "Опера и вокал"), ("genre:postpunk", "Постпанк"),
    ("genre:rusfolk", "Русская музыка"), ("genre:tradjazz", "Традиционный джаз"),
    ("genre:rusrap", "Русский рэп"), ("genre:lullaby", "Колыбельные"),
    ("genre:techno", "Техно"), ("genre:soul", "Соул"),
    ("genre:sport", "Спортивная музыка"), ("genre:local-indie", "Местная инди-музыка"),
    ("genre:posthardcore", "Постхардкор"), ("genre:phonkgenre", "Фонк"),
    ("genre:conjazz", "Современный джаз"), ("genre:modern", "Современная классика"),
    ("genre:foreignrap", "Иностранный рэп и хип-хоп"), ("genre:funk", "Фанк"),
    ("genre:house", "Хаус"), ("genre:tatar", "Татарская музыка"),
    ("genre:kazestrada", "Казахская эстрада"), ("genre:rnr", "Рок-н-ролл"),
    ("genre:tvseries", "Музыка из сериалов"), ("genre:dub", "Даб"),
    ("genre:progmetal", "Прогрессив-метал"), ("genre:uzretropop", "Узбекская эстрада"),
    ("genre:allrock", "Рок"), ("genre:epicmetal", "Эпический метал"),
    ("genre:celtic", "Кельтская музыка"), ("genre:turkishrap", "Турецкий рэп и хип-хоп"),
    ("genre:hardcore", "Хардкор"), ("genre:edmgenre", "EDM"),
    ("genre:animated", "Музыка из мультфильмов"), ("genre:trance", "Транс"),
    ("genre:prog", "Прогрессивный рок"), ("genre:classical", "Мировая классика"),
    ("genre:classicalmasterpieces", "Шедевры мировой классики"),
    ("genre:folkmetal", "Фолк-метал"),
    ("genre:turkishalternative", "Турецкая альтернативная музыка"),
    ("genre:ruspop", "Русская поп-музыка"), ("genre:indie", "Инди"),
    ("genre:videogame", "Музыка из видеоигр"),
    ("genre:israelirap", "Израильский рэп и хип-хоп"),
    ("genre:breakbeatgenre", "Брейкбит"), ("genre:postrock", "Построк"),
    ("genre:animemusic", "Аниме"), ("genre:newwave", "New Wave"),
    ("genre:disco", "Диско"), ("genre:metal", "Метал"),
    ("genre:balkan", "Балканская музыка"), ("genre:gothicmetal", "Готический метал"),
    ("genre:arabicrap", "Арабский рэп и хип-хоп"), ("genre:bassgenre", "Бейс"),
    ("genre:bebopgenre", "Бибоп"), ("genre:musical", "Мюзиклы"),
    ("genre:kpop", "K-Pop"), ("genre:vocaljazz", "Вокальный джаз"),
    ("genre:kazakhrap", "Рэп на казахском"), ("genre:dnb", "Драм-н-бэйс"),
    ("genre:alternative", "Альтернатива"), ("genre:industrial", "Индастриал"),
    ("genre:uzbekrap", "Рэп на узбекском"), ("genre:smoothjazz", "Смус-джаз"),
    ("genre:dance", "Танцевальная музыка"), ("genre:eurofolk", "Европейская музыка"),
    ("genre:bollywood", "Болливуд"), ("genre:turkishpop", "Турецкая поп-музыка"),
    ("genre:dubstep", "Дабстеп"), ("genre:folkrock", "Фолк-рок"),
    ("genre:egyptrap", "Египетский рэп и хип-хоп"), ("genre:jewish", "Еврейская музыка"),
    ("genre:postmetal", "Постметал"), ("genre:electronics", "Электроника"),
    ("genre:stonerrock", "Стоунер-рок"), ("genre:uzbekpop", "Узбекская поп-музыка"),
    ("genre:triphopgenre", "Трип-хоп"), ("genre:bigbands", "Биг бэнды"),
    ("genre:sludgemetal", "Сладж-метал"), ("genre:rap", "Рэп и хип-хоп"),
    ("genre:japanesepop", "J-Pop"), ("genre:ukgaragegenre", "UK-гэридж"),
    ("genre:bestofjazz", "Шедевры джаза"), ("genre:hardrock", "Хард-рок"),
    ("genre:khaleejirap", "Халиджи рэп и хип-хоп"), ("genre:numetal", "Ню-метал"),
    ("genre:turkishrock", "Турецкий рок"), ("genre:israelipop", "Израильская поп-музыка"),
    ("genre:rnb", "R'n'B"), ("genre:levantrap", "Рэп и хип-хоп Леванта"),
    ("genre:idmgenre", "IDM"), ("genre:moroccanrap", "Марокканский рэп и хип-хоп"),
    ("genre:jazz", "Джаз"), ("genre:azerbaijanpop", "Азербайджанская поп-музыка"),
    ("genre:metalcoregenre", "Металкор"), ("genre:ambientgenre", "Эмбиент"),
    ("genre:newage", "Нью-эйдж"), ("genre:urduhiphop", "Урду хип-хоп и трэп"),
    ("genre:hyperpopgenre", "Гиперпоп"), ("genre:blues", "Блюз"),
    ("genre:classicmetal", "Хэви-метал"), ("genre:rock", "Иностранный рок"),
    ("genre:mizrahi", "Мизрахи"), ("genre:reggae", "Регги"),
    ("genre:israelirock", "Израильский рок"), ("genre:thrashmetal", "Трэш-метал"),
    ("genre:lounge", "Лаундж"), ("genre:arabicpop", "Арабский поп"),
    ("genre:ska", "Ска"), ("genre:experimental", "Экспериментальная музыка"),
    ("genre:eastern", "Восточная музыка"), ("genre:deathmetal", "Дэт-метал"),
    ("genre:egyptianpop", "Египетский поп"), ("genre:blackmetal", "Блэк-метал"),
    ("genre:punk", "Панк"), ("genre:african", "Африканская музыка"),
    ("genre:folk", "Музыка мира"), ("genre:khaleejipop", "Халиджи"),
    ("genre:doommetal", "Дум-метал"), ("genre:latinfolk", "Латиноамериканская музыка"),
    ("genre:amerfolk", "Американская музыка"),
    ("genre:alternativemetal", "Альтернативный метал"), ("genre:estrada", "Эстрада"),
    ("genre:qazaqpop", "Q-Pop"), ("genre:romances", "Романсы"),
    ("genre:shanson", "Шансон"), ("genre:levantpop", "Левантийский поп"),
    ("genre:country", "Кантри"), ("genre:iraqipop", "Иракский поп"),
    ("genre:argentinetango", "Аргентинское танго"), ("genre:soundtrack", "Саундтреки"),
    ("genre:moroccanpop", "Марокканский поп"), ("genre:armenian", "Армянская музыка"),
    ("genre:punjabipopgenre", "Панджаби поп"), ("genre:relax", "Лёгкая музыка"),
    ("genre:georgian", "Грузинская музыка"), ("genre:azerbaijani", "Азербайджанская музыка"),
    ("genre:urdupopgenre", "Урду поп"), ("genre:caucasian", "Кавказская музыка"),
    ("genre:children", "Детская музыка со всего мира"),
    ("genre:turkishclassical", "Турецкая классическая музыка"),
    ("genre:arabesquemusic", "Арабеска"), ("genre:turkishfolk", "Турецкая народная музыка"),
    ("genre:bard", "Авторская песня"), ("genre:tarab", "Тараб"),
    ("genre:mahraganat", "Махраганат"), ("genre:forchildren", "Детская музыка"),
    ("genre:fairytales", "Сказки"), ("genre:kazakhfolk", "Казахская народная музыка"),
    ("genre:classicalmusic", "Классическая музыка"), ("genre:folkgenre", "Фолк"),
    ("mood:aggressive", "Агрессивное"), ("mood:spring", "Весеннее"),
    ("mood:sad", "Грустное"), ("mood:winter", "Зимнее"),
    ("mood:beautiful", "Красивое"), ("mood:cool", "Крутое"),
    ("mood:summer", "Лето"), ("mood:dream", "Мечтательное"),
    ("mood:haunting", "Мистическое"), ("mood:dark", "Мрачное"),
    ("mood:newyear", "Новый год"), ("mood:autumn", "Осеннее"),
    ("mood:happy", "Радостное"), ("mood:relaxed", "Отдыхаю"),
    ("mood:sentimental", "Сентиментальное"), ("mood:calm", "Спокойное"),
    ("mood:energetic", "Энергичное"), ("mood:epic", "Эпичное"),
    ("activity:wake-up", "Просыпаюсь"), ("activity:run", "Бег"),
    ("activity:workout", "Тренируюсь"), ("activity:driving", "За рулём"),
    ("activity:road-trip", "В дороге"), ("activity:work-background", "Работаю"),
    ("activity:party", "Вечеринка"), ("activity:romantic-date", "Свидание"),
    ("activity:beloved", "Для влюблённых"), ("activity:fall-asleep", "Засыпаю"),
    ("activity:study-background", "Для концентрации"),
    ("epoch:the-greatest-hits", "Вечные хиты"), ("epoch:fifties", "1950-е"),
    ("epoch:sixties", "1960-е"), ("epoch:seventies", "1970-е"),
    ("epoch:eighties", "1980-е"), ("epoch:nineties", "1990-е"),
    ("epoch:zeroes", "2000-е"), ("epoch:tenths", "2010-е"),
    ("epoch:twenties", "2020-е"), ("personal:never-heard", "Незнакомое"),
)
# Смысл, которого нет в русском названии станции.
_STATION_SENSE = (
    ("романти", ("activity:romantic-date", "Свидание")),
    ("танц", ("genre:dance", "Танцевальная музыка")),
    ("попс", ("genre:pop", "Поп")),
    ("весел", ("mood:happy", "Радостное")),
    ("классик", ("genre:classicalmusic", "Классическая музыка")),
    ("металл", ("genre:metal", "Метал")),
    ("тренир", ("activity:workout", "Тренируюсь")),
    ("реп", ("genre:rap", "Рэп и хип-хоп")),
    ("хипхоп", ("genre:rap", "Рэп и хип-хоп")),
)
_TITLE_SKIP = {
    "музыка", "музыку", "песня", "песни", "для", "из", "и", "на", "в", "во",
    "со", "всего", "мира",
}
_ADJ_END = tuple(sorted((
    "ого", "ему", "ыми", "ими", "ами", "ями", "ый", "ий", "ой", "ая", "яя",
    "ое", "ее", "ую", "юю", "ые", "ие", "ым", "им", "ом", "ем", "ых", "их",
), key=len, reverse=True))
_NOUN_END = tuple(sorted((
    "ами", "ями", "ов", "ев", "ей", "ом", "ем", "ах", "ях", "ам", "ям",
    "ой", "ою", "ею", "ью", "а", "я", "у", "ю", "е", "ы", "и",
), key=len, reverse=True))
_STATION_RANK = {"genre": 0, "activity": 1, "mood": 2, "epoch": 3, "personal": 4}
_EPOCHS = (
    ("50", "пятидесят", "epoch:fifties", "1950-е"),
    ("60", "шестидесят", "epoch:sixties", "1960-е"),
    ("70", "семидесят", "epoch:seventies", "1970-е"),
    ("80", "восьмидесят", "epoch:eighties", "1980-е"),
    ("90", "девяност", "epoch:nineties", "1990-е"),
    ("2000", "двухтысяч", "epoch:zeroes", "2000-е"),
)
_VAGUE = ("нормальн", "хорош", "обычн")
MOOD_ENERGY = {
    "mood:happy": "fun",
    "mood:energetic": "active",
    "mood:calm": "calm",
    "mood:sad": "sad",
}
ROTOR_BASES = ("genre", "activity", "epoch")


def _fold(text):
    return (text or "").lower().replace("ё", "е")


def _station_tokens(text):
    return re.findall(r"[a-zа-я0-9]+", _fold(text).replace("-", " "))


def _title_words(title):
    return [word for word in _station_tokens(title) if word not in _TITLE_SKIP]


def _stem(word):
    value = _fold(word)
    for end in _ADJ_END:
        if value.endswith(end) and len(value) - len(end) >= 4:
            return value[:-len(end)]
    for end in _NOUN_END:
        if value.endswith(end) and len(value) - len(end) >= 4:
            return value[:-len(end)]
    if value.endswith("лл") and len(value) >= 5:
        return value[:-1]
    return value


def _close_word(left, right):
    left, right = _fold(left), _fold(right)
    if left == right:
        return True
    a, b = _stem(left), _stem(right)
    if a == b and len(a) >= 3:
        return True
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n >= 6


def station_words(text):
    return [word for word in re.findall(r"[a-zа-я0-9-]+", norm(text)) if word not in _STATION_SKIP]


def station_word(word):
    """Одна станция каталога для слова. Имя исполнителя сюда не попадает."""
    raw = _fold(word)
    if not raw or raw in _STATION_SKIP:
        return None
    sensed = []
    compact = raw.replace("-", "")
    stemmed = _stem(raw)
    for prefix, pair in _STATION_SENSE:
        if compact.startswith(prefix) or stemmed.startswith(prefix):
            sensed.append(pair)
    hits = list(sensed)
    for sid, title in _STATIONS:
        words = _title_words(title)
        if raw == _fold(title) or any(_close_word(raw, item) for item in words):
            hits.append((sid, title))
    if not hits:
        return None
    ranked = []
    seen = set()
    for sid, title in hits:
        if sid in seen:
            continue
        seen.add(sid)
        words = _title_words(title)
        first = words[0] if words else ""
        ranked.append((
            0 if raw == _fold(title) else 1,
            0 if first and (_close_word(raw, first) or raw == first) else 1,
            _STATION_RANK.get(sid.split(":", 1)[0], 9),
            len(title),
            sid,
            title,
        ))
    ranked.sort()
    return ranked[0][4], ranked[0][5]


def localize_station(words, station, title):
    russian = any(word.startswith("русск") for word in words)
    foreign = any(word.startswith("иностран") for word in words)
    if russian and station == "genre:allrock":
        return "genre:rusrock", "Русский рок"
    if russian and station == "genre:pop":
        return "genre:ruspop", "Русская поп-музыка"
    if russian and station == "genre:rap":
        return "genre:rusrap", "Русский рэп"
    if foreign and station == "genre:allrock":
        return "genre:rock", "Иностранный рок"
    return station, title


def prefer_station(pairs):
    return sorted(pairs, key=lambda item: _STATION_RANK.get(item[0].split(":", 1)[0], 9))[0]


def station_choice(words):
    """Жанр, настроение, занятие или эпоха по каталогу станций."""
    markers = [word for word in words if word.startswith("русск") or word.startswith("иностран")]
    rest = [word for word in words if word not in markers]
    if any(word.startswith("вечн") for word in rest) and any(word.startswith("хит") for word in rest):
        return "epoch:the-greatest-hits", "Вечные хиты"
    if rest and all(word.startswith("популяр") for word in rest):
        return "chart", "Чарт"
    if rest and all(any(word.startswith(stem) for stem in _VAGUE) for word in rest):
        return "wave", "Моя волна"
    if len(rest) == 1 and (rest[0].startswith("новеньк") or rest[0].startswith("незнаком")):
        return "personal:never-heard", "Незнакомое"
    plain = " ".join(rest)
    for num, stem, station, title in _EPOCHS:
        forms = (num, num + "-х", num + "х", num + "-е", num + "е")
        if plain in forms or any(word.startswith(stem) for word in rest):
            if not any(word not in forms and not word.startswith(stem) for word in rest):
                return station, title
    mapped = []
    for word in rest:
        found = station_word(word)
        if not found:
            return "", ""
        mapped.append(found)
    if not mapped:
        return "", ""
    bases = [item for item in mapped if item[0].split(":", 1)[0] in ROTOR_BASES]
    moods = [item for item in mapped if item[0] in MOOD_ENERGY]
    if len(bases) == 1 and len(moods) == 1 and len(mapped) == 2:
        station, title = bases[0]
        station, title = localize_station(markers + rest, station, title)
        return "%s@%s" % (station, MOOD_ENERGY[moods[0][0]]), "%s, %s" % (title, moods[0][1].lower())
    station, title = prefer_station(mapped)
    return localize_station(markers + rest, station, title)


def music_request(text):
    """Общий для маршрутизатора и плеера разбор объекта. Не заменяет проверку запрета в intent."""
    raw = norm(text)
    if is_mark(raw):
        return "", ""
    body = _MUSIC_START.sub("", raw).removesuffix(" пожалуйста")
    explicit = body != raw.removesuffix(" пожалуйста")
    if not explicit and not re.match(r"^(?:мо[яюейи]|музыка|музыку|плейлист|любимое|избранное)\b", body):
        return "", ""
    body = body.removeprefix("пожалуйста ")
    if body.startswith("мне ") and not body.startswith("мне нрав"):
        body = body[4:]
    body = body.removesuffix(" в яндекс музыке").removesuffix(" из яндекс музыки")
    body = re.sub(r"^(мой )?плей[- ]лист\b", r"\1плейлист", body)
    if _LIKES.fullmatch(body):
        return "likes", ""
    if body in ("музыку", "музыка", "яндекс музыку", "мою волну", "моя волна", "волну"):
        return "wave", ""
    # «Радио юнистар» — эфир станции, не поиск одноимённого трека.
    if re.search(r"\b(?:радио|радиостанци\w*)\b", body):
        name = re.sub(r"\b(?:радио|радиостанци\w*|fm|фм)\b", " ", body)
        return "radio", " ".join(name.split())
    playlist = re.fullmatch(r"(?:мой )?плейлист(?: (.+))?", body)
    if playlist:
        title = playlist[1] or ""
        if _LIKES.fullmatch(title):
            return "likes", ""
        return "playlist", "плейлист дня" if title in ("дня", "день") else title
    if body in _GENERATED:
        return "playlist", body
    if explicit and body in ("чарт", "хиты", "популярное", "топ чарта"):
        return "chart", ""
    if explicit and station_choice(station_words(body))[0]:
        return "station", body
    if explicit:
        for prefix, mode in (("песню ", "track"), ("песня ", "track"), ("трек ", "track"), ("альбом ", "album"),
                             ("исполнителя ", "artist"), ("группу ", "artist"), ("артиста ", "artist")):
            if body.startswith(prefix):
                return mode, body[len(prefix):]
        # «Включи <исполнитель> песня <название>»: ищем трек, не всю дискографию.
        track = re.fullmatch(r"(.+?) (?:песню|песня|трек) (.+)", body)
        if track and not command_verb(track[1]):
            return "track", track[1] + " " + track[2]
    return "", ""


def mark_action(text):
    match = MARK.fullmatch(norm(text))
    if not match:
        return ""
    return "dislike" if match[1] in ("дизлайк", "не нравится") else "like"


_SOUND = re.compile(r"\b(?:шум(?:а|ы)?|звуки? природы|звуки? (?:моря|леса|дождя|волн|птиц)|"
                    r"мяуканье|чириканье|пение птиц|колыбельн\w*|(?:white|brown|pink) noise)\b")
_NEGATED = re.compile(
    r"\bне\s+(?:(?:надо|нужно|стоит|хочу|смей|будешь)\s+)?"
    r"(?:включ|выключ|отключ|постав|ставь|запус|игра|сыгра|откр|закр|погас|зажг|"
    r"останов|продолж|переключ|делай|сделай|переда|отправ|буди|разбуд|звон|удал|отмен|слушай музыку)\w*\b")


def ambient(text):
    return bool(_SOUND.search(norm(text)))


def request_words(text):
    words = tokens(text)
    while words and words[0] in {"а", "ну", "давай", "пожалуйста", "теперь", "мне"}:
        words.pop(0)
    return words


def music_purpose(text):
    """«музыка для сна» — просьба к плееру, даже без глагола «включи»."""
    words = request_words(norm(text))
    return len(words) >= 3 and words[0].startswith("музык") and words[1] in ("для", "под")


def intent(text):
    """Общая граница между вопросом, запретом и разрешением на действие."""
    raw = norm(text)
    words = request_words(raw)
    if not words:
        return "dialog"
    # В условии «если ... надо выключить отопление» нет команды устройствам.
    if words[0] == "если" or words[:2] in (["а", "если"], ["даже", "если"]):
        return "question"
    # «Не» внутри названия трека не запрет. Второй глагол и «не включай» остаются отказом.
    title_negation = (bool(music_request(raw)[0]) and not JOIN.search(raw)
                      and not any(command_verb(word) for word in words[1:]))
    if (_NEGATED.search(raw) or re.match(r"^(?:не надо|не нужно|не хочу)\b", raw)
            or ("не" in words and (command_verb(raw) or any(player_word(w) for w in words)) and not is_mark(raw)
                and not title_negation)):
        return "deny"
    if (words[0] in QUESTION or words[0] in {"можно", "знаешь", "расскажи", "объясни", "поищи"}
            or (words[0] in {"скажи", "скажите", "подскажи"} and any(w in QUESTION for w in words[1:3]))):
        return "question"
    if words[0] in {"позвони", "позвоните", "свяжись"}:
        return "call"
    if words[0] in {"передай", "передайте", "сообщи", "сообщите", "сообщение", "объяви", "объявите"}:
        return "message"
    if music_request(raw)[0] or music_purpose(raw):
        return "media"
    if words[0] in _PLAY or raw in {"музыка", "музыку", "моя волна", "мою волну", "мою музыку", "давай музыку"}:
        if any(player_word(w) for w in words) or ambient(raw) or words[0] in {"играй", "сыграй"}:
            return "media"
        if len(words) > 1 and words[1] in {"чарт", "популярное", "хиты", "радио"}:
            return "media"
    return "command" if command_verb(raw) else "dialog"


def temp_word(word):
    return any(word.startswith(stem) for stem in TEMP)


def outdoor(text):
    words = tokens(text)
    return any(any(word.startswith(stem) for stem in OUTDOOR) for word in words)


def room_temperature(text, areas):
    """Комнатный датчик. «Температура плавления» сюда не входит: лишнее слово не имя комнаты."""
    words = tokens(text)
    if outdoor(text) or not any(temp_word(word) for word in words):
        return False
    rest = [word for word in content(text) if not temp_word(word) and word not in HERE]
    if not rest:
        return True
    found = areas_in_phrase(areas or [], rest)
    return len(found) == 1 and all(word in room_words(areas, found[0], rest) for word in rest)


def area_full(area, words):
    parts = tokens(area)
    if not parts:
        return False
    return all(any(same(part, word) for word in words) for part in parts)


def room_words(areas, area, words):
    names = [area, *getattr(areas, "aliases", {}).get(area, [])]
    return {w for n in names if area_full(n, words) for w in words if any(same(w, p) for p in tokens(n))}


def areas_in_phrase(areas, words):
    full = [area for area in areas if room_words(areas, area, words)]
    if full:
        kept = []
        for area in full:
            parts = room_words(areas, area, words)
            if any(parts < room_words(areas, other, words) for other in full if other != area):
                continue
            kept.append(area)
        return kept
    partial = []
    for area in areas:
        parts = [part for part in tokens(area) if len(part) >= 3]
        if (len(parts) >= 2 and not any(w.isdigit() for w in tokens(area))
                and any(any(same(part, word) for word in words) for part in parts)):
            partial.append(area)
    if len(partial) == 1:
        return partial
    return []


def name_has(word, name, phrase_words=None):
    """Число само по себе имя не называет: «10» не выбирает «напоминание в 10:00»."""
    parts = tokens(name)
    if word.isdigit():
        if word not in parts or not phrase_words:
            return False
        return any(
            not other.isdigit() and any(other == part or same(other, part) for part in parts)
            for other in phrase_words
        )
    return any(word == part or same(word, part) for part in parts)


def item_names(item):
    return [item.get("name") or "", *item.get("aliases", [])]


def item_has(word, item, words=None):
    return any(name_has(word, name, words) for name in item_names(item))


def named_light(phrase, entities):
    """Голое имя света допустимо только целиком, а не по случайному слову."""
    return any(e["domain"] == "light" and any(norm(phrase) == norm(n) for n in item_names(e)) for e in entities)


def _available(item):
    return item.get("state") != "unavailable" and (
        item.get("state") != "unknown" or item["domain"] in ("scene", "button", "input_button"))


POINT = {
    "его", "ее", "её", "их", "им", "ними", "него", "нее", "неё",
    "это", "эти", "этот", "эта", "эту", "этого", "этом", "этих",
    "который", "которая", "которое", "которые", "которого", "которой", "которым", "которых",
    "ты", "вы", "он", "она", "они", "оно",
    "только", "что", "сейчас", "уже", "меня", "тебя", "вас",
}


def home_verb(word):
    return bool(word) and bool(HOME_VERB.match(word))


def command_verb(text):
    """Глагол команды в любом месте фразы. «Как включить» — вопрос, не команда."""
    words = tokens(text)
    if not words or words[0] in QUESTION:
        return ""
    for word in words:
        if home_verb(word):
            return word
    return ""


def command_clause(text):
    """«У тебя телефон, открой гараж» — команда с глагола. «Чайник включи» остаётся целиком."""
    words = norm(text).split()
    if not words or words[0] in QUESTION:
        return " ".join(words)
    at = 0
    while at < len(words) and not home_verb(words[at]):
        at += 1
    if not at or at == len(words):
        return " ".join(words)
    head = words[:at]
    body = [word for word in head if word not in FILLER and word not in POINT and word not in QUESTION]
    if len(body) <= 2 and not any(word in ("в", "во", "на", "у", "с", "со") for word in head):
        return " ".join(words)
    return " ".join(words[at:])


def no_object(text):
    """«Выключи их» и «выключи это» — не песня. Вещи в фразе нет."""
    words = [
        word for word in tokens(text)
        if not VERBS.match(word) and word not in FILLER and word not in QUESTION
        and word not in POINT and word not in HERE
    ]
    return not words


def continue_room(phrase, areas, prev_asked, prev_said):
    """После «Скажите комнату» одна названная комната договаривает ту же команду."""
    if "скажите комнату" not in norm(prev_said or ""):
        return ""
    if leading_verb(phrase):
        return ""
    body = [word for word in tokens(phrase) if word not in FILLER and word not in QUESTION]
    if not body:
        return ""
    found = areas_in_phrase(areas, body)
    if len(found) != 1:
        return ""
    if not all(w in room_words(areas, found[0], body) for w in body):
        return ""
    prev = norm(prev_asked or "")
    if not prev or not home_verb(leading_verb(prev)):
        return ""
    if place_slots(prev):
        prev = re.split(r"\s+(?:во?|на)\s+", prev, maxsplit=1)[0]
    return prev + " в " + " ".join(body)


def leading_verb(text):
    words = norm(text).split()
    if words and VERBS.match(words[0]):
        return words[0]
    return ""


def is_transport(text):
    if norm(text) in ("продолжай музыку", "продолжи музыку", "верни музыку", "продолжай играть",
                      "возобнови", "возобнови музыку", "начни сначала", "поставь на паузу",
                      "поставь музыку на паузу", "следующий трек", "предыдущий трек",
                      "следующая песня", "предыдущая песня", "пропусти трек", "давай дальше"):
        return True
    words = tokens(text)
    if not words:
        return False
    return all(
        word in {"дальше", "назад", "стоп", "хватит", "пауза", "паузу", "замолчи", "отбой", "заново",
                 "сначала", "продолжи", "продолжай", "играй"}
        or word.startswith("следующ") or word.startswith("предыдущ") or word.startswith("пропуст")
        or VERBS.match(word) and len(words) == 1
        for word in words
    )


def is_mark(text):
    return bool(mark_action(text))


def split_clauses(text):
    """Новый глагол или слово плеера начинает новую часть. «Кино и Немцы» остаётся одной."""
    raw = norm(text)
    pieces = [piece for piece in JOIN.split(raw) if piece and tokens(piece)]
    if not pieces:
        return [raw] if raw else []
    clauses = []
    bucket = ""
    verb = ""
    for piece in pieces:
        first = tokens(piece)[:1]
        new = bool(leading_verb(piece) or (first and player_word(first[0])))
        if bucket and new:
            clauses.append(bucket)
            bucket = piece
        elif bucket:
            bucket = bucket + " и " + piece
        else:
            bucket = piece
        if leading_verb(piece):
            verb = leading_verb(piece)
        elif new and verb and not leading_verb(piece):
            bucket = verb + " " + piece
    if bucket:
        clauses.append(bucket)
    return clauses or [raw]


def _entities_for(area, device_words, entities):
    found = []
    for item in entities:
        if item.get("area") != area:
            continue
        if device_words and any(all(name_has(w, name, device_words) for w in device_words) for name in item_names(item)):
            found.append(item)
    if not found and device_words in (["свет"], ["освещение"]):
        # На другом объекте свет может называться «Люстра», без слова «свет».
        found = [e for e in entities if e.get("area") == area and e["domain"] == "light"
                 and (e.get("assist") or e.get("native"))]
    return found


def _name_extras(name, device_words):
    """Слова имени, которых не было в команде. Глагол в имени — не отдельная вещь."""
    extra = []
    for part in tokens(name):
        if VERBS.match(part):
            continue
        if any(part == word or same(part, word) for word in device_words):
            continue
        extra.append(part)
    return extra


def _closest(found, device_words):
    """«Чайник Включить» — сам прибор. «Чайник Звук» добавляет своё слово.
    Несколько светильников по имени «свет» включаются все."""
    if len(found) <= 1 or (all(item.get("domain") == "light" for item in found)
                           and device_words in (["свет"], ["освещение"])):
        return found
    ranked = [(min(len(_name_extras(n, device_words)) for n in item_names(item)
                   if all(name_has(w, n, device_words) for w in device_words)), item) for item in found]
    best = min(score for score, _item in ranked)
    return [item for score, item in ranked if score == best]


def _speaker_area(areas, speaker_area):
    if speaker_area in areas:
        return speaker_area
    hits = areas_in_phrase(areas, tokens(speaker_area))
    return hits[0] if len(hits) == 1 else ""


def place_slots(text):
    """Куски после «в» / «на». «В комнате» — это «здесь», не имя сущности."""
    words = norm(text).split()
    slots = []
    index = 0
    while index < len(words):
        if words[index] not in ("в", "во", "на"):
            index += 1
            continue
        index += 1
        chunk = []
        while index < len(words) and words[index] not in ("в", "во", "на"):
            chunk.append(words[index])
            index += 1
        slot = []
        for word in chunk:
            slot.extend(tokens(word) or [word])
        slot = [word for word in slot if word not in FILLER and word not in QUESTION]
        if _clock_slot(slot):
            continue
        slots.append(slot)
    return slots


def resolve_home(text, entities, areas, speaker_area):
    """Глагол уже есть. Незнакомое место — «нет такой комнаты», хвост без места сюда не попадает."""
    if not command_verb(text) or intent(text) in ("deny", "question"):
        return {"op": "none"}
    named = []
    here = False
    slot_words = set()
    for slot in place_slots(text):
        if not slot:
            continue
        if all(word in HERE for word in slot):
            here = True
            continue
        found = areas_in_phrase(areas, slot)
        if not found:
            return {"op": "say", "speech": "Нет такой комнаты."}
        if len(found) > 1:
            return {"op": "say", "speech": "Скажите комнату.", "reason": "ambiguous_area"}
        for area in found:
            matched_room = room_words(areas, area, slot)
            if not matched_room:
                return {"op": "say", "speech": "Скажите комнату.", "reason": "incomplete_area"}
            slot_words.update(matched_room)
            if area not in named:
                named.append(area)
    phrase_words = content(text)
    device_words = [
        word for word in phrase_words
        if word not in slot_words and word not in HERE and (len(word) > 1 or word.isdigit())
    ]
    # Комната без предлога: «штора столовая закрой». Не вырезать единственное
    # слово объекта, если оно совпало с комнатой («открой гараж»).
    if not named and len(device_words) > 1:
        hits = areas_in_phrase(areas, device_words)
        if len(hits) > 1:
            return {"op": "say", "speech": "Скажите комнату.", "reason": "ambiguous_area"}
        if len(hits) == 1 and room_words(areas, hits[0], device_words):
            rest = [w for w in device_words if w not in room_words(areas, hits[0], device_words)]
            if rest:
                named, device_words = hits, rest
    own = _speaker_area(areas, speaker_area)
    scope = list(named)
    if not scope and own and (here or not place_slots(text)):
        scope = [own]

    def word_ok(word):
        return any(
            item.get("area") == area and item_has(word, item, phrase_words)
            for area in scope for item in entities
        )

    if not device_words:
        if named or here:
            return {"op": "say", "speech": "Скажите, что включить."}
        return {"op": "none"}
    if device_words in (["свет"], ["освещение"]) and scope:
        return _home_bind(text, device_words, scope, entities)
    matched = [word for word in device_words if word_ok(word)]
    if not matched and not named and not here:
        # Без комнаты нельзя молча перенести общее обращение «свет» в чужое помещение.
        if device_words in (["свет"], ["освещение"], ["лампы"], ["шторы"]):
            return {"op": "say", "speech": "Скажите комнату."}
        located = []
        for word in device_words:
            found = {
                item.get("area")
                for item in entities
                if (item.get("area") in areas or not item.get("area"))
                and item_has(word, item, phrase_words)
            }
            if found:
                located.append(found)
        if located:
            common = set.intersection(*located)
            if len(common) != 1:
                return {"op": "say", "speech": "Скажите комнату."}
            scope = list(common)
            matched = [word for word in device_words if word_ok(word)]
    if not matched:
        if not own and any(
            item_has(word, item, phrase_words)
            for word in device_words for item in entities
        ):
            return {"op": "say", "speech": "Скажите комнату."}
        return {"op": "none"}
    if not scope:
        return {"op": "say", "speech": "Скажите комнату."}
    home = _home_bind(text, matched, scope, entities)
    if home.get("op") != "home":
        return home
    unmatched = [word for word in device_words if word not in matched]
    if unmatched:
        return {"op": "partial", "home": home, "rest": unmatched}
    return home


def _home_bind(text, device_words, areas_named, entities):
    chosen = []
    missing = []
    for area in areas_named:
        found = _closest(_entities_for(area, device_words, entities), device_words)
        if device_words in (["свет"], ["освещение"]) and all(item["domain"] == "light" for item in found):
            found = [item for item in found if item.get("assist")] or found
        if not found:
            missing.append(area)
        elif len(found) > 1 and not (all(item.get("domain") == "light" for item in found)
                                     and device_words in (["свет"], ["освещение"])):
            names = ", ".join(item.get("name") or item["id"] for item in found[:3])
            return {"op": "say", "speech": "Их несколько: %s. Скажите точнее." % names}
        else:
            chosen.extend(found)
    if missing or not chosen:
        return {"op": "say", "speech": "В указанной комнате такого устройства нет.", "reason": "no_match"}
    if any(not _available(item) for item in chosen):
        return {"op": "say", "speech": "Устройство сейчас недоступно.", "reason": "unavailable"}
    verb = command_verb(text)
    on = not bool(OFF.match(verb))
    names = home_speech(chosen, on, verb)
    if verb.startswith(("открой", "закрой")) and any(item["domain"] not in ("lock", "valve", "cover") for item in chosen):
        return {"op": "say", "speech": "Это устройство нельзя открыть или закрыть.", "reason": "wrong_action"}
    if any(item["domain"] == "lock" for item in chosen) and not verb.startswith(("открой", "закрой")):
        return {"op": "say", "speech": "Уточните, открыть или закрыть замок.", "reason": "lock_verb"}
    if any(not action_service(item, on) for item in chosen):
        return {"op": "say", "speech": "Устройство не поддерживает эту команду.", "reason": "unsupported_service"}
    return {"op": "home", "entities": chosen, "on": on, "speech": names}


def home_speech(chosen, on, verb):
    """Одно подтверждение действия. Имя объекта из каталога в ответ не читаем."""
    domains = {item.get("domain") for item in chosen}
    if domains == {"light"}:
        return "Свет включён." if on else "Свет выключен."
    if domains == {"cover"}:
        if (verb or "").startswith(("открой", "откры")):
            return "Шторы открыты."
        if (verb or "").startswith(("закрой", "закры")):
            return "Шторы закрыты."
    if on:
        return "Включено."
    return "Выключено."


def level_plan(text, entities, areas, speaker_area):
    """Только абсолютный процент. В HA 0 — полностью закрыто, 100 — открыто."""
    if "яркость" in text or re.match(r"^(?:включи |сделай )?свет\b", text):
        text = re.sub(r" на (?:всю|полную|максимум)(?: пожалуйста)?$", " на 100", text)
        text = re.sub(r"^(?:включи |сделай )?свет(?= .*на 100$)", "яркость света", text)
        text = re.sub(r"^яркость на 100$", "яркость света на 100", text)
    match = re.fullmatch(
        r"(?:(?:поставь|выстави|установи|сделай|измени) )?(яркость|положение) (.+?) (?:на |до )?(\d+)(?: процент\w*)?", text)
    if not match:
        match = re.fullmatch(r"(открой|прикрой|закрой|задвинь) (.+?) (?:на |до )(\d+)(?: процент\w*)?", text)
        if not match:
            return None
    kind, target, value = match.groups()
    value = int(value)
    if not 0 <= value <= 100:
        return [{"op": "say", "speech": "Назовите значение от нуля до ста процентов.", "reason": "invalid_level"}]
    if kind in ("закрой", "прикрой", "задвинь"):
        return [{"op": "say", "speech": "На сколько процентов оставить открытыми? Скажите положение штор от нуля до ста.",
                 "reason": "relative_position"}]
    field = "brightness_pct" if kind == "яркость" else "position"
    if field == "brightness_pct":
        target = re.sub(r"^света\b", "свет", target)
        if target.startswith(("в ", "во ", "на ")):
            target = "свет " + target
    action = resolve_home("включи " + target, entities, areas, speaker_area)
    if action["op"] == "say":
        return [action]
    if action["op"] != "home":
        return [{"op": "say", "speech": "Уточните устройство и комнату.", "reason": "level_target"}]
    if field == "brightness_pct" and all(e["domain"] == "light" for e in action["entities"]):
        switches = [e for e in action["entities"] if field not in e.get("services", {})]
        if switches:
            if value != 100:
                return [{"op": "say", "speech": "У этого света есть только включение и выключение.",
                         "reason": "unsupported_level"}]
            action.update(reason="full_light", speech="Свет включён на полную.")
            if len(switches) == len(action["entities"]):
                return [action]
            # В смешанной группе реле включаются, диммеры получают 100 %.
            action.update(field=field, value=value)
            return [action]
    if not all(field in item.get("services", {}) for item in action["entities"]):
        return [{"op": "say", "speech": "Устройство не поддерживает такую регулировку.", "reason": "unsupported_level"}]
    action.update(field=field, value=value, reason=field, speech="%s — %d процентов." % (kind.capitalize() if kind != "открой" else "Положение", value))
    return [action]


FULL_LEVEL = re.compile(r"на (?:всю|полную|максимум)(?: пожалуйста)?")


def brightness_follow(text, previous):
    """Только явная яркость из последнего хода. Не переносим «на всю» на плеер."""
    if not FULL_LEVEL.fullmatch(norm(text)) or previous.get("route") not in ("ha", "plan"):
        return ""
    prev = norm(previous.get("asked") or "")
    match = re.fullmatch(r"(?:(?:выстави|установи|поставь|сделай|измени) )?яркость (.+)", prev)
    if not match or "не" in tokens(prev):
        return ""
    target = re.sub(r" (?:на |до )?(?:всю|полную|максимум|\d+(?: процент\w*)?)(?: пожалуйста)?$", "", match[1])
    return "яркость %s на 100" % target


def loud_artist(text, entities, areas):
    """Не превращать устройство или команду в имя. Плеер дополнительно проверит точное совпадение."""
    match = re.fullmatch(r"(?:(?:включи|запусти) )?([\w-]+(?: [\w-]+){0,3}) на (?:максимум|полную|всю)(?: пожалуйста)?", text)
    if not match:
        return ""
    name = match[1]
    words = tokens(name)
    if (not words or intent(name) != "dialog" or areas_in_phrase(areas, words)
            or any(w in QUESTION | FILLER or w.startswith(("яркост", "громкост", "звук", "свет", "будильник"))
                   or VERBS.match(w) or player_word(w) or any(item_has(w, e) for e in entities) for w in words)):
        return ""
    return "включи " + name


def _destination(text, areas, peers, speaker_area):
    """«В спальне» при слове плеера — колонка этой комнаты, а не свет."""
    # Имена в названии или фамилии исполнителя не задают адрес. Извлекаем
    # только адрес после предлога, сохраняя остальные слова (в том числе «Ваня»).
    words = norm(text).split()
    known = Rooms(list(dict.fromkeys(a for a in [*areas, speaker_area, *(p.get("area") for p in peers)] if a)),
                  getattr(areas, "aliases", {}))
    addresses = []
    names = [(area, tokens(name)) for area in known for name in [area, *known.aliases.get(area, [])]]
    for index, word in enumerate(words):
        if word not in ("в", "во", "на"):
            continue
        start = index + 1
        named = words[start:start + 1] in (["комнате"], ["колонке"], ["колонку"])
        if named:
            start += 1
        slot = []
        cursor = start
        while cursor < len(words) and words[cursor] not in ("в", "во", "на"):
            slot.append(words[cursor])
            cursor += 1
        hits = [(area, len(parts)) for area, parts in names
                if parts and len(slot) >= len(parts)
                and all(same(a, b) for a, b in zip(parts, slot))]
        if hits:
            longest = max(size for _, size in hits)
            chosen = {area for area, size in hits if size == longest}
            if len(chosen) != 1:
                return {"base": "ambiguous"}, text
            addresses.append((chosen.pop(), index, start + longest))
            continue
        # «В детской» — комната, если такое начало названия одно. Имя без предлога адресом не становится.
        found = areas_in_phrase(known, slot[:1]) if slot else []
        if len(found) == 1:
            area = found[0]
            parts = [part for name in [area, *known.aliases.get(area, [])] for part in tokens(name)]
            size = 0
            while size < len(slot) and any(slot[size] == part or same(slot[size], part) for part in parts):
                size += 1
            if size:
                addresses.append((area, index, start + size))
                continue
        if named or len(found) > 1 or (slot and areas_in_phrase(known, slot[:1])):
            return {"base": "ambiguous"}, text
    areas_found = {area for area, _, _ in addresses}
    if len(areas_found) > 1:
        return {"base": "ambiguous"}, text
    if not addresses:
        return None, text
    area, index, end = addresses[0]
    stripped = " ".join(words[:index] + words[end:])
    if area == speaker_area:
        return {"area": area, "base": "local"}, stripped or text
    hits = [p for p in peers if p.get("area") == area]
    if len(hits) > 1:
        return {"base": "ambiguous"}, text
    if hits:
        return hits[0], stripped or text
    return {"area": area, "base": "missing"}, stripped or text


def _pieces(text):
    return [piece for piece in JOIN.split(norm(text)) if tokens(piece)]


def _place_piece(piece, areas):
    words = norm(piece).split()
    if not words or words[0] not in ("в", "во", "на"):
        return False
    slot = []
    for word in words[1:]:
        slot.extend(tokens(word) or [word])
    slot = [word for word in slot if word not in FILLER and word not in QUESTION]
    if not slot:
        return False
    if all(word in HERE for word in slot):
        return True
    return bool(areas_in_phrase(areas, slot))


def climate_kind(text, areas):
    words = tokens(text)
    weather = any(w.startswith(("погод", "прогноз", "холодно", "тепло", "жарко", "температур", "градус"))
                  for w in words)
    if weather and (outdoor(text) or any(w in words for w in ("завтра", "сегодня"))):
        # Домашняя сводка знает только местную погоду сегодня и завтра.
        if (re.search(r"\b(?:зимой|летом|весной|осенью|послезавтра|ощущени\w*|ощущается|недел\w*|экономик\w*|цен\w*)\b", text)
                or re.search(r"\bво? (?!дворе\b|нашем дворе\b)\w+", text)
                or any(w in words for w in ("почему", "зачем"))):
            return "extra"
        return "weather"
    if not any(temp_word(word) for word in words):
        return ""
    if room_temperature(text, areas):
        return "temp"
    return "extra"


def _later_home(pieces, start, verb, entities, areas, speaker_area):
    for piece in pieces[start:]:
        lead = command_verb(piece)
        use = lead if home_verb(lead) else verb
        if not home_verb(use):
            continue
        text = piece if home_verb(lead) else (use + " " + piece).strip()
        if resolve_home(text, entities, areas, speaker_area).get("op") in ("home", "say", "partial"):
            return True
    return False


def _player_actions(piece, verb, entities, areas, peers, speaker_area):
    clause = piece if leading_verb(piece) else ((verb + " " + piece).strip() if verb else piece)
    lead = leading_verb(clause)
    dest, stripped = _destination(clause, areas, peers, speaker_area)
    actions = []
    if ((dest and dest.get("base") == "ambiguous") or
            (not dest and re.search(r"\b(?:музык[уа]|волну)\s+во?\s+", clause)
             and not music_request(clause)[0])):
        return [{"op": "say", "speech": "Уточните, на какой колонке.", "reason": "unknown_speaker"}]
    if dest and dest.get("base") == "missing":
        actions.append({"op": "say", "speech": "В %s нет колонки." % dest.get("area")})
        return actions
    off = bool(OFF.match(lead or ""))
    target = None if dest is None or dest.get("base") == "local" else dest.get("base")
    if off:
        actions.append({"op": "stop", "base": target})
        return actions
    music_text = stripped if dest else clause
    if intent(music_text) == "media":
        actions.append({"op": "music", "text": music_text, "base": target})
    elif lead:
        actions.append({"op": "say", "speech": "Уточните, что сделать с музыкой."})
    return actions


def _useful(actions):
    return bool(actions) and any(item.get("op") != "music" for item in actions)


def plan(phrase, entities, areas, speaker_area, peers, music_open):
    """Список действий или None: вопрос без дома и без погоды уходит в диалог.
    Длинная присказка перед глаголом не отменяет команду, которая в ней есть."""
    full = norm(phrase)
    timed, delay = split_delay(full, datetime.datetime(2000, 1, 1, 12, 0))
    if delay:
        full = timed
    role = intent(full)
    if role == "deny":
        return [{"op": "say", "speech": "Хорошо, ничего не меняю.", "reason": "negation"}]
    if role == "question":
        climate = climate_kind(full, areas)
        return [{"op": climate, "text": full}] if climate in ("weather", "temp") else None
    if role in ("call", "message"):
        return None
    # Не дробить название «Я и ты» на две команды. Второй глагол остаётся границей.
    if role == "media" and music_request(full)[0] in ("playlist", "track", "album", "artist") and not any(
            leading_verb(part) or command_verb(part) for part in _pieces(full)[1:]):
        return _player_actions(full, "", entities, areas, peers, speaker_area)
    level = level_plan(full, entities, areas, speaker_area)
    if level:
        return level
    if FULL_LEVEL.fullmatch(full):
        return [{"op": "say", "reason": "missing_target", "speech": "Что поставить на максимум: яркость или громкость?"}]
    artist = loud_artist(full, entities, areas)
    if artist:
        return [{"op": "artist", "text": artist, "reason": "verify_artist", "value": 100}]
    actions = _plan_raw(full, entities, areas, speaker_area, peers, music_open)
    cut = command_clause(phrase)
    if cut != full and not _useful(actions):
        other = _plan_raw(cut, entities, areas, speaker_area, peers, music_open)
        if _useful(other):
            actions = other
    if actions and any(a["op"] == "say" for a in actions):
        # Не исполнять части неоднозначной команды до уточнения.
        return [next(a for a in actions if a["op"] == "say")]
    return actions


def _plan_raw(phrase, entities, areas, speaker_area, peers, music_open):
    raw = norm(phrase)
    if not raw or is_mark(raw) or is_transport(raw):
        return None
    pieces = _pieces(raw)
    if not pieces:
        return None
    if music_open and intent(raw) != "media" and not climate_kind(raw, areas) and not any(
        home_verb(command_verb(piece)) or any(player_word(word) for word in content(piece))
        for piece in pieces
    ):
        return None
    actions = []
    verb = ""
    index = 0
    while index < len(pieces):
        piece = pieces[index]
        here = command_verb(piece)
        first = leading_verb(piece)
        if here:
            verb = here
        elif not home_verb(verb):
            for later in pieces[index + 1:]:
                found = command_verb(later)
                if found:
                    verb = found
                    break
        kind = "" if home_verb(first) or home_verb(here) else climate_kind(piece, areas)
        if kind in ("weather", "temp"):
            actions.append({"op": kind, "text": piece})
            index += 1
            continue
        if kind == "extra":
            if len(pieces) == 1 and not actions:
                return None
            index += 1
            continue
        # «Включи моё любимое на кухне» — объект становится однозначным без адреса.
        addressed = False
        if here in _PLAY and place_slots(piece):
            dest, stripped = _destination(piece, areas, peers, speaker_area)
            addressed = bool(dest and music_request(stripped)[0])
        if addressed or any(player_word(word) for word in content(piece)) or intent(piece) == "media":
            # В HA это может быть имя прибора («трек 1»), а не просьба к плееру.
            if here and any(item_has(w, e) for w in content(piece) if player_word(w) for e in entities):
                bound = resolve_home(piece, entities, areas, speaker_area)
                if bound["op"] == "home":
                    actions.append(bound)
                    index += 1
                    continue
            actions.extend(_player_actions(piece, verb, entities, areas, peers, speaker_area))
            index += 1
            continue
        use = here if home_verb(here) else (verb if home_verb(verb) else "")
        if not home_verb(use):
            if not actions:
                return None
            return [{"op": "say", "speech": "Уточните вторую часть команды.", "reason": "unresolved_clause"}]
        text = piece if home_verb(here) else (use + " " + piece).strip()
        home = resolve_home(text, entities, areas, speaker_area)
        if home.get("op") == "none" and not any(item.get("op") == "home" for item in actions):
            if no_object(text):
                if _later_home(pieces, index + 1, use, entities, areas, speaker_area):
                    index += 1
                    continue
                return None
            if len(pieces) == 1 and first in _PLAY and not place_slots(text):
                # Исполнитель без слова «музыка» требует точного совпадения в каталоге.
                return [{"op": "artist", "text": text, "reason": "verify_artist"}]
            return [{"op": "say", "speech": "Уточните устройство и комнату.", "reason": "unknown_device"}]
        if home.get("op") == "none":
            words = norm(piece).split()
            if words and words[0] in ("в", "во", "на"):
                actions.append({"op": "say", "speech": "Нет такой комнаты."})
            elif not no_object(text):
                actions.append({"op": "say", "speech": "Какое устройство вы имеете в виду?"})
            index += 1
            continue
        if home.get("op") == "partial":
            return [{"op": "say", "speech": "Уточните название устройства.", "reason": "partial_match"}]
        actions.append(home)
        index += 1
        if home.get("op") != "home":
            continue
        slot_words = {word for slot in place_slots(text) for word in slot}
        devices = [
            word for word in content(text)
            if word not in slot_words and word not in HERE and not player_word(word)
        ]
        while index < len(pieces) and _place_piece(pieces[index], areas):
            extra = use + " " + " ".join(devices) + " " + pieces[index]
            more = resolve_home(extra, entities, areas, speaker_area)
            if more.get("op") in ("partial", "none"):
                return [{"op": "say", "speech": "Уточните название устройства.", "reason": "partial_match"}]
            elif more.get("op") in ("home", "say"):
                actions.append(more)
            index += 1
    if not actions:
        return None
    return actions


_DELAY = re.compile(
    r"(?:^|\s)через\s+"
    r"(?:(\d+)\s+)?"
    r"(час|часа|часов|минуту|минуты|минут|секунду|секунды|секунд)"
    r"(?:\s+и\s+(?:(\d+)\s+)?(минуту|минуты|минут|секунду|секунды|секунд))?"
    r"(?:\s+и\s+(?:(\d+)\s+)?(секунду|секунды|секунд))?"
    r"(?=\s|$)"
)


def _delay_kind(word):
    if word.startswith("час"):
        return "hours"
    if word.startswith("минут"):
        return "minutes"
    return "seconds"


_CLOCK_DAY = {"завтра": 1, "послезавтра": 2}
_CLOCK_PART = {"утра", "вечера", "дня", "ночи"}
_CLOCK_HOUR = {"час", "часа", "часов"}
DELAY_LIMIT = 48 * 3600


def _clock_slot(slot):
    """«10 вечера» после «в» — время, не комната."""
    parsed = _read_clock(["в", *slot], 0)
    return parsed is not None and parsed[0] == len(slot) + 1


def _read_clock(words, index):
    """Срок «в 10 вечера» / «завтра в 8 утра». Возвращает конец куска и поля времени."""
    day = 0
    if index < len(words) and words[index] in _CLOCK_DAY:
        day = _CLOCK_DAY[words[index]]
        index += 1
    if index >= len(words) or words[index] not in ("в", "во", "к"):
        return None
    index += 1
    if index >= len(words) or not words[index].isdigit():
        return None
    hour = int(words[index])
    index += 1
    minute = 0
    if index < len(words) and words[index] in _CLOCK_HOUR:
        index += 1
        if index < len(words) and words[index].isdigit():
            minute = int(words[index])
            index += 1
            if index < len(words) and words[index].startswith("минут"):
                index += 1
    elif index < len(words) and words[index].isdigit():
        minute = int(words[index])
        index += 1
        if index < len(words) and words[index].startswith("минут"):
            index += 1
    elif index < len(words) and words[index].startswith("минут"):
        return None
    part = ""
    if index < len(words) and words[index] in _CLOCK_PART:
        part = words[index]
        index += 1
    if hour > 23 or minute > 59:
        return None
    if part in ("вечера", "дня") and hour < 12:
        hour += 12
    if part == "ночи" and hour == 12:
        hour = 0
    if hour > 23:
        return None
    return index, hour, minute, day


def _split_clock(raw, now):
    words = raw.split()
    for start, word in enumerate(words):
        if word not in ("в", "во", "к", "завтра", "послезавтра"):
            continue
        parsed = _read_clock(words, start)
        if not parsed:
            continue
        end, hour, minute, day = parsed
        command = " ".join(words[:start] + words[end:])
        if not command:
            return raw, 0
        at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if day:
            at += datetime.timedelta(days=day)
        elif at <= now:
            at += datetime.timedelta(days=1)
        delay = int((at - now).total_seconds())
        if delay <= 0:
            return raw, 0
        return command, delay
    return raw, 0


def split_delay(text, now=None):
    """«включи свет через час» -> («включи свет», 3600). «в 10 вечера» тоже срок. Без срока — 0."""
    raw = norm(text)
    match = _DELAY.search(raw)
    if match:
        buckets = {"hours": 0, "minutes": 0, "seconds": 0}
        buckets[_delay_kind(match.group(2))] += int(match.group(1) or 1)
        if match.group(4):
            buckets[_delay_kind(match.group(4))] += int(match.group(3) or 1)
        if match.group(6):
            buckets["seconds"] += int(match.group(5) or 1)
        command = " ".join((raw[:match.start()] + " " + raw[match.end():]).split())
        delay = buckets["hours"] * 3600 + buckets["minutes"] * 60 + buckets["seconds"]
        if not command or delay <= 0:
            return raw, 0
        return command, delay
    if now is None:
        now = datetime.datetime.now().astimezone()
    return _split_clock(raw, now)


def _slots(**values):
    slots = {}
    for key, value in values.items():
        if value in (None, ""):
            continue
        if key == "domain" and isinstance(value, str):
            value = [value]
        slots[key] = {"value": value}
    return slots


def _entity_slots(item, extra=None):
    values = {"name": item.get("name"), "area": item.get("area"), "domain": item.get("domain")}
    if extra:
        values.update(extra)
    slots = _slots(**values)
    if not slots.get("name") and item.get("area"):
        fallback = {"area": item.get("area"), "domain": item.get("domain")}
        if extra:
            fallback.update(extra)
        slots = _slots(**fallback)
    return slots


def _turn_intent(item, on):
    if item.get("domain") == "cover":
        return "HassOpenCover" if on else "HassCloseCover"
    return "HassTurnOn" if on else "HassTurnOff"


def assist_intents(action, catalog):
    """Понятая команда дома -> intent Assist и слоты из каталога HA."""
    entities = list(action.get("entities") or [])
    if action.get("op") != "home" or not entities:
        return []
    field = action.get("field")
    value = action.get("value")
    rows = []
    index = {}
    for item in entities:
        if field == "brightness_pct":
            services = item.get("services") or {}
            if services and "brightness_pct" not in services:
                intent_type, slots = "HassTurnOn", _entity_slots(item)
            else:
                intent_type, slots = "HassLightSet", _entity_slots(item, {"brightness": int(value)})
        elif field == "position":
            intent_type, slots = "HassSetPosition", _entity_slots(item, {"position": int(value)})
        else:
            intent_type, slots = _turn_intent(item, action.get("on")), _entity_slots(item)
        key = (intent_type, tuple(sorted((name, repr(slot.get("value"))) for name, slot in slots.items())))
        if key in index:
            rows[index[key]]["entities"].append(item)
            continue
        index[key] = len(rows)
        rows.append({"intent": intent_type, "slots": slots, "entities": [item]})
    return rows


def same_utterance(left, right):
    """Одна команда, даже если распознавание разошлось на одном длинном слове."""
    if bool(OFF.match(command_verb(left))) != bool(OFF.match(command_verb(right))):
        return False
    if (intent(left) == "deny") != (intent(right) == "deny"):
        return False
    a = content(left)
    b = content(right)
    if not a or not b:
        return norm(left) == norm(right)
    if a == b:
        return True
    return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))


def claim_wins(mine, others):
    """mine и others: base, rms, text, t. При равной громкости остаётся меньший номер колонки."""
    for other in others:
        if other.get("base") == mine.get("base"):
            continue
        if abs(float(other.get("t") or 0) - float(mine.get("t") or 0)) > 1.2:
            continue
        if not same_utterance(mine.get("text") or "", other.get("text") or ""):
            continue
        if other.get("won"):
            return False
        if float(other.get("rms") or 0) > float(mine.get("rms") or 0):
            return False
        if float(other.get("rms") or 0) == float(mine.get("rms") or 0) and int(other.get("base") or 0) < int(mine.get("base") or 0):
            return False
    return True
