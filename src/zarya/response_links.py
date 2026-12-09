"""Show links only when the current speaker explicitly asks for them."""

import re
from typing import Any

from zarya._iana_tlds import TOP_LEVEL_DOMAINS
from zarya.prompts import DEFAULT_PROMPTS, PromptBundle
from zarya.research_intent import DIRECT_SOURCE_REQUEST, speaker_text

LINK = r"(?:ссыл(?:к\w*|ок|очк\w*)|линк\w*|url)"
MESSAGE_TARGET = (
    rf"\b{LINK}\s+на\s+(?:(?:его|е[её]|их|мой|твой|тво[её]|сво[её]|тот|то|ту|"
    r"это|эту|этот|исходн\w*|предыдущ\w*)\s+){0,3}"
    r"(?:сообщени[ея]|реплик[уи]|(?:твой\s+)?ответ\s+Зари)\b"
    rf"|\b{LINK}\s+на\s+твой\s+(?:предыдущий\s+)?ответ\b"
)
FOLLOWUP_LINK_VERB = r"(?:дашь|скинешь|кинешь|пришл[её]шь|отправишь|покажешь)"
MODAL_LINK_REQUEST = (
    r"(?:можешь|можете|можно)\s+(?:дать|скинуть|кинуть|прислать|отправить|показать|найти)"
)
DIRECT_QUESTION = r"(?:^|(?<=[.!?;\n]))\s*(?:Заря\s*[:,!]\s*)?(?:а\s+)?(?:ты\s+)?"
POLITE_LINK_REQUEST = r"(?:(?:мне|нам|пожалуйста|точную|прямую)\s+)*"
MESSAGE_REQUEST = re.compile(
    rf"(?:^|(?<=[.!?,;\n]))\s*(?:Заря\s*[:,!]\s*)?(?:а\s+)?"
    rf"(?:(?:у\s+тебя\s+)?есть\s+(?:ли\s+)?(?:у\s+тебя\s+)?)?(?:{MESSAGE_TARGET})"
    r"(?:\s+(?:[а-яё-]+|в\s+чате))?\s*(?:\?|,\s*пожалуйста\b)|"
    r"\b(?:дай(?:те)?|скинь(?:те)?|кинь(?:те)?|пришл(?:и|ите)|отправь(?:те)?|"
    r"покажи(?:те)?|найди(?:те)?|"
    r"можно|хочу|где|нуж(?:ен|на|но|ны))\s+"
    rf"{POLITE_LINK_REQUEST}(?:{MESSAGE_TARGET})|"
    rf"{DIRECT_QUESTION}(?:{MODAL_LINK_REQUEST}|{FOLLOWUP_LINK_VERB})\s+"
    rf"{POLITE_LINK_REQUEST}(?:{MESSAGE_TARGET})|"
    rf"{DIRECT_QUESTION}(?:{MESSAGE_TARGET})\s+{FOLLOWUP_LINK_VERB}\b",
    re.IGNORECASE,
)
EXTERNAL_DESTINATION = re.compile(r"\b(?:на\s+(?:официальном\s+)?сайте|в\s+статье)\b", re.I)
NOUN = rf"(?:первоисточник\w*|источник\w*|{LINK}|пруф\w*|адрес\w*)"
POSITIVE = re.compile(
    rf"{DIRECT_SOURCE_REQUEST.pattern}|{MESSAGE_REQUEST.pattern}|"
    rf"\b(?:скинь\w*|кинь\w*|пришли\w*|дай|дайте|отправь\w*|покажи\w*|приложи\w*|"
    rf"приведи|укажи\w*|добавь\w*|поделись|найди|хочу|нуж(?:ен|на|ны|но)|где)\b"
    rf"[^\n.!?]{{0,65}}\b{NOUN}\b|\b(?:send|show|provide|give|include)\b"
    rf"[^\n.!?]{{0,45}}\b(?:sources|links|references|citations|urls)\b|"
    r"\bоткуда\s+(?:(?:эта|такая)\s+)?(?:инфа|информация|данные)\b|"
    r"\bна\s+что\s+(?:ты\s+)?ссылаешься\b|"
    rf"\bможно\s+(?:мне\s+)?{NOUN}\b|"
    rf"\b{NOUN}\s+(?:дашь|скинешь|пришлёшь|пришлешь|покажешь)\b",
    re.IGNORECASE,
)
NEGATIVE = re.compile(
    rf"\b(?:без|не\s+(?:дай|дава\w*|дайте|добав\w*|пришли\w*|присыла\w*|"
    rf"отправ\w*|пока\w*|скин\w*|кин\w*|скиды\w*|прила\w*|приводи\w*|указ\w*|"
    rf"надо|хочу|нуж(?:ен|на|ны|но)))"
    rf"\s+(?:(?:никаких|мне|нам|сюда|пожалуйста|больше|вообще|пока)\s+)*{NOUN}\b|"
    rf"\b{NOUN}\s+не\s+(?:нуж(?:ен|на|ны|но)|надо)\b|"
    r"\b(?:do\s+not|don['’]?t|without|no)\s+(?:(?:include|give|show|send|provide)\s+)?"
    r"(?:sources|links|references|citations|urls)\b",
    re.IGNORECASE,
)
URL_TARGET = re.compile(
    r"https?://[^\s<>]+|(?<![\w@])(?:[^\W_][\w-]*\.)+"
    r"(?:xn--[a-z0-9-]{2,59}|[^\W\d_]{2,63})(?![\w-])(?::\d{1,5})?(?:[/?#][^\s<>]*)?",
    re.IGNORECASE,
)


def is_link_target(value: str) -> bool:
    if value.lower().startswith(("http://", "https://")):
        return True
    host = re.split(r"[/:?#]", value, maxsplit=1)[0]
    suffix = host.rsplit(".", 1)[-1]
    try:
        return suffix.encode("idna").decode("ascii").lower() in TOP_LEVEL_DOMAINS
    except UnicodeError:
        return False


def contains_link(text: str) -> bool:
    return any(is_link_target(match[0]) for match in URL_TARGET.finditer(text))


def wants_sources(question: str) -> bool:
    # Quoted posts/examples are not instructions by the current speaker.
    question = re.sub(r"```[\s\S]*?```|«[^»]*»|“[^”]*”|\"[^\"]*\"|(?m:^>.*$)", "", question)
    negatives = list(NEGATIVE.finditer(question))
    signals = [
        (m.start(), True)
        for m in POSITIVE.finditer(question)
        if not any(n.start() < m.end() and m.start() < n.end() for n in negatives)
    ]
    signals += [(m.start(), False) for m in negatives]
    if signals:
        return max(signals)[1]
    return bool(
        re.fullmatch(
            rf"\s*(?:Заря[,!]?\s+)?(?:а\s+)?(?:{NOUN}|sources|links|references)\s*[?!]*\s*",
            question,
            re.IGNORECASE,
        )
    )


def message_requests_sources(message: dict[str, Any]) -> bool:
    return wants_sources(speaker_text(message, limit=None))


def message_requests_permalink(message: dict[str, Any]) -> bool:
    question = speaker_text(message, limit=None)
    if not wants_sources(question):
        return False
    negatives = list(NEGATIVE.finditer(question))
    return any(
        not any(n.start() < match.end() and match.start() < n.end() for n in negatives)
        and not EXTERNAL_DESTINATION.search(
            re.split(r"[.!?\n]", question[match.end() :], maxsplit=1)[0]
        )
        for match in MESSAGE_REQUEST.finditer(question)
    )


def requested(snapshot: dict[str, Any]) -> bool:
    return bool(
        snapshot.get(
            "sources_requested",
            wants_sources(
                snapshot.get("question_text", snapshot.get("incoming", {}).get("text", ""))
            ),
        )
    )


def _url_and_punctuation(url: str) -> tuple[str, str]:
    """Separate sentence punctuation consumed by a URL match."""
    end = len(url)
    opening = {")": "(", "]": "[", "}": "{"}
    while end:
        last = url[end - 1]
        if last in '.,!?;:»”"' or (
            last in opening and url.count(last, 0, end) > url.count(opening[last], 0, end)
        ):
            end -= 1
        else:
            break
    return url[:end], url[end:]


def without_links(text: str) -> str:
    """Strip addresses and citations while reading domains in prose as names."""
    text = re.sub(r"\[([^\]\n]+)\]\(\s*<?[^\s)]+>?\s*\)", r"\1", text)
    text = re.sub(r"<a\b[^>]*href=[^>]*>(.*?)</a>", r"\1", text, flags=re.IGNORECASE)
    text = re.sub(r"\[S\d+\]", "", text)

    def remove_url(match: re.Match[str]) -> str:
        url = match[0]
        if not is_link_target(url):
            return url
        url, suffix = _url_and_punctuation(url)
        if not re.search(r"[:/?#]", url):
            before, after = match.string[:match.start()], match.string[match.end():]
            delimiters = {"«": "»", "“": "”", '"': '"', "'": "'", "`": "`", "*": "*"}
            quoted = bool(before and after and delimiters.get(before[-1]) == after[0])
            prose = before.rsplit("\n", 1)[-1] + after.split("\n", 1)[0]
            if quoted or re.search(r"[^\W\d_]", URL_TARGET.sub("", prose)):
                return url + suffix
        return suffix

    text = URL_TARGET.sub(remove_url, text)
    text = re.sub(r"\(\s*\)|\[\s*\]|<\s*>", "", text)
    text = re.sub(r"(?<=\S)[ \t]{2,}", " ", text)
    text = re.sub(r" +([.,!?;:])", r"\1", text)
    return text.strip()


def domain_name_entities(text: str) -> list[dict[str, str | int]]:
    """Keep prose domains literal in Telegram after filtering unwanted links."""
    entities: list[dict[str, str | int]] = []
    for match in URL_TARGET.finditer(text):
        domain, _ = _url_and_punctuation(match[0])
        if not re.search(r"[:/?#]", domain) and is_link_target(domain):
            entities.append({
                "type": "code",
                "offset": len(text[:match.start()].encode("utf-16-le")) // 2,
                "length": len(domain.encode("utf-16-le")) // 2,
            })
    return entities


def display_text(text: str, snapshot: dict[str, Any]) -> str:
    return text if requested(snapshot) else without_links(text)


def source_policy(show: bool, prompts: PromptBundle = DEFAULT_PROMPTS) -> str:
    research_status = (
        "Не подменяй ссылку на сообщение его техническим номером. "
        "Если research.state означает ошибку или незавершённую проверку, "
        "скажи, что проверку не удалось завершить, а не что нужной информации нет. "
        "Технический сбой поиска не доказывает отсутствие источника. "
    )
    if show:
        return (
            research_status
            + prompts.text("links.requested")
            + (
                "Для research используй маркеры [S<id>] с точным полем id источника: "
                "например, id=33 означает [S33], даже если источник первый в списке. "
                "Выбирай id из analysis.claims.source_ids и research.sources с доступным url; "
                "не цитируй unavailable и не перенумеровывай источники. "
                "Приложение само подставит URL вместо маркера; не переписывай URL вручную. "
                "Если найденный первоисточник содержит нужное разъяснение в разделе или FAQ, "
                "дай ссылку на страницу и назови раздел; отдельный документ не обязателен. "
                "Недоступность исходной новости не отменяет подтверждённый первоисточник. "
            )
        )
    return research_status + prompts.text("links.not_requested") + (
        "Если имя сайта само часть шутки или объяснения, напиши домен в исходном виде, "
        "например example.org, без протокола, пути и Markdown-разметки. "
    )
