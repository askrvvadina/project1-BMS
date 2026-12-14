"""Route research and send only predefined public queries to Tavily."""

import json
import logging
import re
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

logger = logging.getLogger(__name__)

_PHONE_ACCESSORIES = (
    r"\b(?:мобильн\w*\s+аксессуар|аксессуар\w*\s+(?:для\s+)?(?:смартфон|телефон|iphone)|"
    r"(?:smartphone|mobile(?: phone)?|cell phone|phone|iphone)\s+accessor|"
    r"(?:phone|iphone|smartphone)\s+(?:cases?|chargers?)\b|magsafe\b|qi\s?2\b|"
    r"чехл\w*\s+(?:для\s+)?(?:смартфон|телефон|iphone|samsung|galaxy)|"
    r"зарядн\w*\s+устройств\w*\s+для\s+(?:смартфон|телефон)|"
    r"защитн\w*\s+ст[её]кл|screen protectors?\b)"
)
_PHONE_ACCESSORY_EVIDENCE = _PHONE_ACCESSORIES + r"|\b(?:пауэрбанк|повербанк|power banks?\b)"
_PUBLIC_TOPICS = (
    (_PHONE_ACCESSORIES, "аксессуары для смартфонов чехлы защитные стёкла MagSafe Qi2"),
    (r"смартфон|телефон|iphone|smartphone", "рынок смартфонов"),
    (r"наушник|earbuds|headphones", "рынок наушников"),
    (r"пауэрбанк|повербанк|power bank|зарядн", "портативные зарядные устройства"),
    (r"ноутбук|компьютер|laptop", "рынок компьютеров и ноутбуков"),
    (r"косметик|beauty", "рынок косметики"),
    (r"одежд|обув|fashion", "рынок одежды и обуви"),
    (r"кофейн|ресторан|кафе|restaurant", "рынок кафе и ресторанов"),
    (r"товар\w* для дома|мебел|furniture", "товары для дома"),
    (r"маркетплейс|электронн\w* коммерц|e-commerce|ecommerce", "электронная коммерция"),
    (r"маркетинг|реклам|соцсет|соц[ .-]*сет|marketing", "маркетинг для малого бизнеса"),
    (r"искусственн\w* интеллект|генеративн\w* [аи]и|\bии\b|\bai\b", "искусственный интеллект для бизнеса"),
    (r"технолог|technolog", "технологии для малого бизнеса"),
    (r"розниц|магазин|retail", "розничная торговля"),
)
_PUBLIC_REGIONS = (
    (r"бишкек|bishkek", "Бишкек"),
    (r"кыргызстан|киргизи|kyrgyzstan", "Кыргызстан"),
    (r"казахстан|kazakhstan", "Казахстан"),
    (r"узбекистан|uzbekistan", "Узбекистан"),
)
_RESEARCH_INTENT = re.compile(
    r"тренд|популярн|рыночн\w* (?:возможност|спрос)|спрос\w* (?:на рынке|сейчас)|"
    r"(?:обзор|исследовани\w*|анализ|размер|объ[её]м|состояни\w*|прогноз|рост|динамик\w*) рынк|"
    r"исследуй рынок|(?:сравни|сопоставь).{0,100}с рынк|"
    r"\bконкурент(?:ы|ов|ами|ах)\b|нов(?:ые|ейшие) технолог|новост|веб[- ]?поиск|в интернете|"
    r"\b(?:trends?|competitors?|market (?:research|opportunities|size|forecast)|latest|emerging technologies)\b"
)
_RECENT = re.compile(r"сейчас|(?:на )?сегодня|актуальн|новинк|в этом году|свеж|\bcurrent\b")
_MARKET = re.compile(
    r"рын(?:ок|к[аеуои])|спрос|аксессуар|товар|бренд|технолог|маркетинг|реклам|"
    r"цены|ассортимент|покупа|прода(?:вать|ётся|ется|ются)|\b(?:market|products?|prices?)\b"
)


def research_requested(text):
    return bool(_RESEARCH_INTENT.search(text) or (
        _RECENT.search(text) and _MARKET.search(text)
        and not re.search(r"в наличии|на нашем складе|\bу нас\b|\bbms\b", text)
    ))


def public_topic(text, prior_topic=None):
    for index, (pattern, _) in enumerate(_PUBLIC_TOPICS):
        if re.search(pattern, text) or (pattern == _PHONE_ACCESSORIES and re.search(r"\bчехл", text)):
            # A generic mention of a shop or retail can describe where to sell the prior products.
            if index == len(_PUBLIC_TOPICS) - 1 and prior_topic is not None:
                return prior_topic
            return index
    return prior_topic


def public_region(text):
    return next((index for index, (pattern, _) in enumerate(_PUBLIC_REGIONS)
                 if re.search(pattern, text)), None)


def research_kind(text):
    if re.search(r"конкурент|competitor", text):
        return "competitors"
    if re.search(r"цен[ыауе]|\bprices?\b", text):
        return "prices"
    return None


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def search_market(topic, region, kind, *, api_key, keyless=False, private_values=()):
    """Return bounded evidence. The request never interpolates chat input."""
    if not (api_key or keyless):
        logger.info("Tavily search skipped: reason=disabled")
        return []
    if topic is None:
        logger.info("Tavily search skipped: reason=unsupported_topic")
        return []

    relevance, query = _PUBLIC_TOPICS[topic]
    if relevance == _PHONE_ACCESSORIES:
        relevance = _PHONE_ACCESSORY_EVIDENCE
    if region is not None:
        query += " " + _PUBLIC_REGIONS[region][1]
    query += {
        "competitors": " рынок компании конкуренты",
        "prices": " розничные цены предложения",
    }.get(kind, " тенденции рынка спрос")
    params = {
        "query": query, "search_depth": "basic", "auto_parameters": False,
        "max_results": 5, "include_answer": False, "include_raw_content": False,
        "time_range": "year", "include_published_date": True,
    }
    if kind == "prices":
        params.pop("time_range")
        params["max_age_hours"] = 168

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        headers["X-Tavily-Access-Mode"] = "keyless"
    try:
        request = Request("https://api.tavily.com/search", data=json.dumps(params).encode(), headers=headers)
        with build_opener(_NoRedirects()).open(request, timeout=5) as response:
            payload = response.read(256 * 1024 + 1)
        if len(payload) > 256 * 1024:
            logger.info("Tavily search unavailable: reason=response_too_large")
            return []
        raw = json.loads(payload)
        results = raw.get("results") if isinstance(raw, dict) else None
        if not isinstance(results, list):
            logger.info("Tavily search unavailable: reason=invalid_response")
            return []
        sources = _parse_results(results, relevance, (*private_values, api_key), region)
        logger.info(
            "Tavily results: reason=%s returned=%d accepted=%d",
            "filtered" if results and not sources else "empty" if not results else "accepted",
            len(results), len(sources),
        )
        return sources
    except HTTPError as error:
        logger.info("Tavily search unavailable: reason=http_error provider_http=%d", error.code)
        error.close()
        return []
    except (URLError, TimeoutError) as error:
        reason = getattr(error, "reason", error)
        logger.info("Tavily search unavailable: reason=%s", "timeout" if isinstance(reason, TimeoutError) else "network")
        return []
    except (ValueError, RecursionError):
        logger.info("Tavily search unavailable: reason=invalid_response")
        return []
    except (HTTPException, OSError):
        logger.info("Tavily search unavailable: reason=transport")
        return []


def _parse_results(results, relevance, private_values, region):
    sources = {}
    for row in results[:5]:
        if not isinstance(row, dict):
            continue
        title, url, snippet = (row.get(field) for field in ("title", "url", "content"))
        if not all(isinstance(value, str) and value.strip() for value in (title, url, snippet)):
            continue
        title = title.strip()[:240]
        snippet = snippet.strip()[:1200]
        text = f"{title}\n{snippet}"
        if not re.search(relevance, text, re.IGNORECASE):
            continue
        published = row.get("published_date")
        published = published[:40] if isinstance(published, str) else ""
        if not _safe_source_url(url) or any(
            secret in value for secret in private_values if secret
            for value in (title, url, snippet, published)
        ):
            continue
        market_mention = None
        if region is not None:
            market_pattern, market = _PUBLIC_REGIONS[region]
            if re.search(market_pattern, text, re.IGNORECASE):
                market_mention = market
        sources.setdefault(url, {
            "title": title, "url": url, "snippet": snippet,
            "published_date": published, "market_mention": market_mention,
        })
    return sorted(
        sources.values(), reverse=True,
        key=lambda source: (bool(source["market_mention"]),
                            bool(re.search(relevance, source["title"], re.IGNORECASE)),
                            bool(source["published_date"])),
    )


def _safe_source_url(url):
    if len(url) > 2048 or re.search(r"[\s\x00-\x1f\x7f\\]", url):
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme in {"http", "https"} and bool(parsed.hostname)
            and parsed.username is None and parsed.password is None
        )
    except ValueError:
        return False
