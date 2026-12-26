"""Conservative patterns for explicit requests for a particular stored value."""

import re

PROCEDURE = re.compile(r"^\s*как\b", re.I)
REQUESTING = re.compile(r"\b(?:сколько|како\w*|кака\w*|назови\w*|напомни\w*|покажи\w*|укажи\w*)\b", re.I)
DATE = r"\b(?:20\d{2}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.20\d{2}|\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря))\b"
ID_END = r"\b(?!\.\d|\s+год\w*\b)"
ID_WORD = r"[A-ZА-ЯЁ0-9][A-ZА-ЯЁ0-9-]{1,31}" + ID_END
MIXED_ID = r"(?=[A-ZА-ЯЁ0-9-]*\d)(?=[A-ZА-ЯЁ0-9-]*[A-ZА-ЯЁ])" + ID_WORD
ID_TOPIC = r"(?:(?!\b(?:не|нет|неизвест\w*|отсутств\w*|уточня\w*)\b)[^.!?,;:\n]){0,45}?"
LABELLED_ID = (
    r"(?:" + ID_TOPIC + r"\s+" + MIXED_ID + r"|"
    + ID_TOPIC + r"\s*[—–:=#№]\s*(?=[A-ZА-ЯЁ0-9-]*\d)" + ID_WORD
    + r"|\s+\d{2,16}" + ID_END + r")"
)


# Require an explicit value for a specific attribute, not just a matching topic.
CATALOG = r"\b(?:каталожн\w*\s+номер\w*|номер\w*\s+по\s+каталогу)\b"
ACTOR = r'(?:\b(?:ООО|АО|ИП|ЗАО)\s+|[«"]|(?-i:\b[А-ЯЁA-Z][а-яёa-z-]{2,30}\b))'
SENDER = r"(?:прислал[аи]?|отправил[аи]?|выслал[аи]?|переслал[аи]?)"
SUPPLIER = r"(?:поставляет|поставлял[аи]?|снабжает|снабжал[аи]?)"


def actor_value(verb, role):
    return (rf"(?:{ACTOR}\s+{verb}\b|\b{verb}\s+(?:нам\s+|мне\s+)?{ACTOR}|"
            rf"\b{role}\s*[:—=–-]\s*{ACTOR})")


PATTERNS = {
    "catalog": (CATALOG, CATALOG + LABELLED_ID),
    "color_temperature": (r"\bцветов\w+\s+температур\w*\b", r"\b\d{3,5}\s*(?:[КK]|кельвин\w*)\b"),
    "sender": (rf"\bкто\s+(?:нам\s+|мне\s+)?{SENDER}\b", actor_value(SENDER, "отправитель")),
    "supplier": (rf"\bкто\s+(?:нам\s+|мне\s+)?{SUPPLIER}\b", actor_value(SUPPLIER, "поставщик")),
    "password": (r"\b(?:какой|напомни|назови)\s+(?:был\s+)?пароль\b", r"\bпарол[ья]\b"),
    "recovery": (r"\bкод\s+восстановления\b", r"\bкод\s+восстановления\b"),
    "price": (r"\b(?:цена|цену|стоимость|сколько\s+сто\w*)\b",
              r"\d[\d .,]*(?:тыс\.?\s*|млн\.?\s*)?(?:₽|руб(?:лей|ля)?\b\.?|\$|€|\bUSD\b|\bEUR\b)|"
              r"[$€₽]\s*\d|\b(?:бесплатно|без оплаты)\b"),
    "clock": (r"\bво\s+сколько\b", r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b|\bв\s+(?:[01]?\d|2[0-3])\s+час\w*\b"),
    "duration": (r"\bсколько\s+(?:времени|час\w*|минут\w*|секунд\w*|дней)\b",
                 r"(?<!в )\b\d+(?:[.,]\d+)?\s*(?:час\w*|минут\w*|секунд\w*|дней|суток)\b"),
    "calendar": (r"\b(?:какого\s+числа|какая\s+дата|в\s+каком\s+году|"
                 r"когда\b.{0,90}\b(?:доставил\w*|купил\w*|законч\w*|заверш\w*|"
                 r"ремонтир\w*|отремонтир\w*|сыграл\w*|подписал\w*|провели))\b",
                 DATE + r"|\bв\s+20\d{2}\s+год\w*\b"),
    "serial": (r"\bсерийн\w*\s+номер\b", r"\bсерийн\w*\s+номер\b" + LABELLED_ID),
    "sku": (r"\bартикул\w*\b", r"\bартикул\w*\b" + LABELLED_ID),
    "request": (r"\bномер\s+(?:заявк\w*|заказ\w*|брони\w*)\b",
                r"\bномер\s+(?:заявк\w*|заказ\w*|брони\w*)\b" + LABELLED_ID),
    "maker": (r"\b(?:кто|какой\s+завод)\s+(?:изготовил\w*|выпустил\w*)\b",
              r"\b(?:изготовитель|производитель|выпустил\w*|изготовил\w*)\b.{0,45}"
              r'(?:\bООО\b|\bкомпани\w*\s+[A-ZА-ЯЁ]|\bзавод\s*[«"]|[«"])'),
    "warranty": (r"\bкакая\s+гарантия\b",
                 r"\b(?:без гарантии|гарантия.{0,30}\d+\s*(?:дней|месяц\w*|лет|год\w*))\b"),
    "storage": (r"\b(?:где\s+(?:лежит|хранится|сохранил\w*)|в\s+какой\s+папке)\b",
                r"(?:^|\s)/(?:[^\s.,;:]+/)+[^\s.,;:]+|[A-Z]:\\[^\s.,;:]+|"
                r"\b(?:в|на|под|за)\s+(?:\w+\s+)?(?:папк\w*|ящик\w*|полк\w*|шкаф\w*|"
                r"каталог\w*|стеллаж\w*|стол\w*|диск\w*)\b"),
}
COMPILED = {field: (re.compile(question, re.I), re.compile(value, re.I))
            for field, (question, value) in PATTERNS.items()}

# Count requests keep their unit so a nearby number for another measurement cannot satisfy them.
COUNT_UNITS = {"frames": r"кадр(?:а|ы|ов)?", "attempts": r"попыт(?:ка|ки|ок)", "runs": r"прогон(?:а|ы|ов)?",
               "rounds": r"итераци(?:я|и|й)", "repeats": r"повтор(?:а|ы|ов)?", "examples": r"пример(?:а|ы|ов)?",
               "requests": r"запрос(?:а|ы|ов)?"}
COUNT_VALUE = r"(?<![.,\d])\b(?:\d+|один|одна|одно|два|две|три|четыре|пять|шесть|семь|восемь|девять|десять)"
NOT_RATE = r"(?!\s*(?:/|в\s+(?:секунд\w*|минут\w*|час\w*|сутки|день)\b))"
COUNTS = {f"count_{field}": (re.compile(rf"\bсколько\s+{unit}\b", re.I),
                             re.compile(rf"{COUNT_VALUE}\s+{unit}\b{NOT_RATE}", re.I))
          for field, unit in COUNT_UNITS.items()}

PRICE_PAYMENT = r"(?:заплатил\w*|платил\w*|оплатил\w*|отдал\w*|потратил\w*)"
RECALL_QUESTIONS = {field: re.compile(pattern, re.I) for field, pattern in {
    "price": rf"\bсколько\s+(?:(?:мы|ты|я)\s+)?{PRICE_PAYMENT}\b|\bво\s+что\s+обош[её]л\w*\b",
    "warranty": r"\bкако\w*\s+(?:срок|период)\s+гаранти\w*\b|\bсколько\s+(?:длится|действует)\s+гаранти\w*\b",
    "storage": r"\bкуда\s+(?:(?:мы|ты|я)\s+)?(?:ун[её]с\w*|отн[её]с\w*|отв[её]з\w*|убрал\w*|"
               r"положил\w*|сложил\w*|поставил\w*|перен[её]с\w*|переместил\w*)\b"
               r"|\bгде\s+(?:(?:мы|ты|я)\s+)?(?:остал\w*|оставил\w*)\b",
    "signer": r"\bкто\b[^.!?\n]{0,40}\bподписал\w*\b|\bимя\s+подписант\w*\b",
    "model": r"\b(?:какая|какова|какую|какой|что за|назови\w*|укажи\w*)\s+модель\b",
}.items()}
PERSON_NAME = r"(?-i:[А-ЯЁ][а-яё-]{2,23}(?:[ \t]+[А-ЯЁ][а-яё-]{2,30})?)"
RECALL_VALUES = {field: re.compile(pattern, re.I) for field, pattern in {
    "signer": rf"\b(?:подписал[аи]?\b|подписант\s*[:—=–-]|подпись\s*[:—=–-])\s*"
              rf"(?:(?:инженер|директор|архитектор|оператор|техник)\s+)?{PERSON_NAME}\b",
    "model": r"\b(?:модел[ьи]|марк[аи])\b" + ID_TOPIC + r"(?:\s+|\s*[:—=–-]\s*)" + MIXED_ID,
    "warranty": COMPILED["warranty"][1].pattern +
                rf"|\bгаранти\w*\b[^.!?\n]{{0,30}}?{COUNT_VALUE}\s+(?:дней|месяц\w*|лет|год\w*)\b",
    "storage": COMPILED["storage"][1].pattern +
               r"|\b(?:в|на|у|под|за)\s+(?:\w+\s+){0,2}(?:склад\w*|сейф\w*|кладов\w*|отсек\w*|"
               r"тумб\w*|серверн\w*|ящик\w*|полк\w*|стеллаж\w*|короб\w*|шкаф\w*)\b"
               r"|\bу\s+(?:старш(?:его|ей)\s+смены|дежурн(?:ого|ой)|бригадира|начальника\s+смены)\b",
}.items()}
PRICE_SUBJECT = re.compile(rf"\b{PRICE_PAYMENT}\s+(?:за|на)\s+([^?!.,;\n]{{2,110}})", re.I)
PRICE_SCOPE = re.compile(r"\s+(?:в|на|у|для|от|после|по)\s+", re.I)
STATEMENTS = re.compile(r"[\n;!?]+|(?<!\d)\.(?:\s+|$)|\.(?=\s+[А-ЯЁA-Z])")
ABSENT_VALUE = re.compile(
    r"\b(?:неизвест\w*|нет данных|не\s+(?:фиксир\w*|зафиксир\w*|запис\w*|извест\w*|указ\w*|"
    r"уточн\w*|узна\w*|нашл\w*|сообщ\w*))\b", re.I)


def price_subject(text: str) -> str:
    match = PRICE_SUBJECT.search(text)
    return PRICE_SCOPE.split(match[1], maxsplit=1)[0] if match else ""


def requested_field(text: str, *, quantities=False, details=False) -> str:
    if PROCEDURE.search(text):
        return ""
    asks_value = "?" in text or REQUESTING.search(text)
    if details:
        for field, question in RECALL_QUESTIONS.items():
            if question.search(text):
                return field
    if quantities:
        for field, (question, _) in COUNTS.items():
            if question.search(text):
                return field
    return next((field for field, (question, _) in COMPILED.items()
                 if (asks_value or field not in ("price", "serial", "sku", "request", "catalog", "color_temperature", "recovery")) and question.search(text)), "")


def supports_field(field: str, text: str, *, details=False) -> bool:
    if not field:
        return True
    if details and field in RECALL_VALUES:
        return RECALL_VALUES[field].search(text) is not None
    _, value = COUNTS[field] if field in COUNTS else COMPILED[field]
    return value.search(text) is not None
