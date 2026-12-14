"""Classify questions locally before loading business aggregates."""

import re


_METRICS = {
    "sales": re.compile(r"продаж|выручк|средн\w* чек|\bsales\b|revenue"),
    "expenses": re.compile(r"расход|затрат|аренд|expenses?|costs?"),
    "inventory": re.compile(r"остатк|склад|в наличии|пополн|дефицит|ниже минимум|inventory|\bstock\b"),
    "targets": re.compile(r"план\w* продаж|выполн\w* план|\btargets?\b"),
    "operating_result": re.compile(r"прибыл|убыт|операционн|финансов\w* результат|profit|loss"),
}
_BRANCHES = re.compile(r"филиал|\bbranch(?:es)?\b")
_POSSESSIVE = r"(?:наш(?:а|е|и|у|ей|его|ему|им|их|ими|ем)?|мо(?:й|я|ё|е|и|ю|его|ему|ей|им|их|ём|ем)|our|my)"
_OWNERSHIP = re.compile(rf"\b(?:{_POSSESSIVE}|у нас)\b")
_OWNED_METRIC = re.compile(
    rf"\b{_POSSESSIVE}\s+(?:(?:текущ\w*|фактическ\w*|monthly|daily)\s+)?"
    r"(?:продаж|выручк|остатк|расход|затрат|склад|филиал|показател|sales|revenue|stock|expenses|branch)"
    r"|(?:продаж\w*|выручк\w*|остатк\w*)\s+(?:у нас|в (?:наш\w*|моих|моём) (?:магазин|филиал))"
)
_BMS_METRICS = re.compile(r"на основе (?:текущих |наших )?показателей|по данным (?:bms|системы|отч[её]та)")
_MEASURE = re.compile(
    r"^(?:(?:а|и)\s+)?(?:покажи|сравни|проанализируй|сколько|какая|каков[аы]?|какой|какие|"
    r"как (?:идут|менялись|изменились)|есть ли данные|какую долю|в каких|show|compare|analyze|how much|how many)\b"
)
_GENERIC = re.compile(
    r"^\s*(?:(?:а|и)\s+)?(?:как (?!идут|менялись|изменились)|что такое|зачем|"
    r"посоветуй|дай совет|how to|what is)\b"
)
_GENERIC_SUBJECT = re.compile(
    r"привлеч|продвиг|реклам|маркетинг|улучш|увелич|стратег|сниз|сократ|повыс|"
    r"promot|market|improv|increas|reduc"
)
_PUBLIC_SUBJECT = re.compile(
    r"рынк|рынок|тренд|конкурент|популярн|в интернете|\b(?:market|trends?|competitors?)\b"
)
_GENERAL_SCOPE = re.compile(r"\b(?:обычно|типичн\w*|в среднем по отрасли|в малом бизнесе|generally|typical)\b")
_AMBIGUOUS_SCOPE = re.compile(r"\b(?:магазин\w*|бизнес\w*|компани\w*|shop|company|business)\b")
_HISTORICAL = re.compile(r"динамик|меня|измен|прошл|предыдущ|по дням|trend|previous|last (?:month|week)")
_DEFINITION = re.compile(r"^(?:(?:а|и)\s+)?(?:что такое|как работает|what is|how does)\b")
_INTERNAL_FOLLOW_UP = re.compile(
    r"^(?:(?:а|и)\s+)?(?:почему|подробнее|продолжи|уточни|как это исправить|что это значит|"
    r"что делать дальше|приведи пример|по филиалам|по дням|за прошл\w+ (?:месяц|недел\w*)|"
    r"за предыдущ\w+ период|why|what does that mean|explain|by branch|by day|last (?:month|week))[?.! ]*$"
)


def route_question(question, *, research, previous_sections=(), follows=False):
    text = question.casefold().strip()
    metrics = {name for name, pattern in _METRICS.items() if pattern.search(text)}
    branches = bool(_BRANCHES.search(text))
    owned_metrics = bool(_OWNED_METRIC.search(text) if research else _OWNERSHIP.search(text) and (metrics or branches))
    public_subject = bool(_PUBLIC_SUBJECT.search(text))
    general_advice = bool(_GENERIC.search(text) and _GENERIC_SUBJECT.search(text))
    general_scope = bool(_GENERAL_SCOPE.search(text))
    measurement = bool(_MEASURE.search(text) and (metrics or branches) and not (
        general_scope or (_AMBIGUOUS_SCOPE.search(text) and not branches and not _HISTORICAL.search(text))
    ))
    explicit_bms = bool(_BMS_METRICS.search(text) or (
        re.search(r"\bbms\b", text) and (metrics or branches) and not public_subject
    ))
    internal = not (_DEFINITION.search(text) or general_scope) and (explicit_bms or owned_metrics or (
        measurement and not research and not public_subject and not general_advice
    ))

    if internal:
        sections = metrics or {"sales", "targets", "expenses", "operating_result", "inventory"}
        if "operating_result" in sections:
            sections.update({"sales", "expenses"})
        if "targets" in sections:
            sections.add("sales")
        if sections - {"inventory"}:
            sections.add("branch_comparisons")
    elif follows and not research and _INTERNAL_FOLLOW_UP.search(text):
        sections = set(previous_sections)
    else:
        sections = set()

    if sections:
        if (_HISTORICAL.search(text) and sections - {"inventory"}) or ("sales" in sections and "месяц" in text):
            sections.add("previous_period")
            if "sales" in sections:
                sections.add("daily_sales_trend")
        return ("hybrid" if research else "internal"), sections
    return ("market" if research else "general"), sections
