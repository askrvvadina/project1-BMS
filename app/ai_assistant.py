"""Flask entry point for the read-only business assistant."""

import hmac
import os
import re
import secrets
import time
from collections import OrderedDict, deque
from datetime import date
from math import ceil
from threading import Lock

from flask import after_this_request, jsonify, render_template, request, session
from werkzeug.exceptions import RequestEntityTooLarge

from app import db, role_required
from app.ai_context import assigned_ai_branch, build_ai_context
from app.ai_research import public_region, public_topic, research_kind, research_requested, search_market
from app.ai_service import (
    AIServiceError,
    DEFAULT_MAX_QUESTION_CHARS,
    analyze_business_question,
    get_max_question_chars,
    get_provider_keys,
    get_user_request_limit,
    validate_question,
)
from app.models import Branch, User


_SUBJECT_REFERENCE = re.compile(
    r"\b(?:эт[аоуимх]|этого|этой|этих|такие|такой|из них|из списка|из перечисленных|предыдущ\w*|"
    r"вышеуказанн\w*|предложенн\w*|рекомендованн\w*)\b|"
    r"(?:по|из) (?:твоим|вашим) рекомендаци\w*|котор\w* (?:ты|вы) (?:рекомендовал|предложил)\w*"
)
_FOLLOW_UP = re.compile(
    r"^\s*(?:а\s|и\s+как\b|а[?!.]|what about\b|and\b|почему\b|подробнее\b|продолжи\b|"
    r"уточни\b|приведи\b|приведите\b|покажи пример\b|дай пример\b|разверни\b|"
    r"сделай план\b|давай подробнее\b|что (?:делать дальше|дальше|закупить|заказать)\b|"
    r"какую партию\b)|\bпрошл\w* (?:месяц|недел\w*)\b"
)
_MARKET_FOLLOW_UP = re.compile(r"источник|актуальн|сейчас|какие из них|закуп|заказат|парти[юи]|sources?")
_REFRESH_SEARCH = re.compile(r"(?:поищи|проверь|найди).{0,30}(?:заново|ещ[её] раз|свеж)|обнови (?:поиск|источники)")
_FINANCIAL_MISLABEL = re.compile(
    r"\b(?:операционн\w*\s+(?:прибыл\w*|убыт\w*)|подтвержд[её]нн\w*\s+убыт\w*)\b", re.IGNORECASE,
)
_REVENUE_LESS_EXPENSES = "Оплаченная выручка минус зарегистрированные расходы"
_MODEL_LINK = re.compile(
    r"!?\[([^\[\]\n]*)\]\([^)\n]*\)|!?\[([^\[\]\n]*)\]\[[^\[\]\n]*\]"
)
_MODEL_URL = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.)[^\s<>\[\]]+", re.IGNORECASE)
_CITATION = re.compile(r"\x60?\[\[([^\[\]\r\n]*)\]\]\x60?|\[\^?[ \t0-9,;–—-]*\]")
_EMPTY_CITATION = re.compile(r"\[[ \t,;–—-]*\]")
_ANSWER_BASIS = re.compile(r"\[\[(BMS|ADVICE)\]\]", re.IGNORECASE)
_BASIS_LINE = re.compile(r"(?:^|\n)((?:\[\[(?:BMS|ADVICE)\]\][ \t]*)+)\s*$", re.IGNORECASE)
_TECHNICAL_TRANSLATION = {
    "web_status": "доступность веб-источников",
    "web_evidence": "сведения из источников",
    "market_mention": "упоминание рынка",
    "business_context": "сводка BMS",
    "date_range": "отчётный период",
    "previous_period": "предыдущий период",
    "branch_comparisons": "сравнение филиалов",
    "daily_sales_trend": "выручка по дням",
    "data_limitations": "ограничения данных",
    "paid_revenue": "оплаченная выручка",
    "sales_count": "число продаж",
    "average_check": "средний чек",
    "operating_result": _REVENUE_LESS_EXPENSES,
    "recorded_expenses": "Зарегистрированные расходы",
    "recorded_total": "сумма зарегистрированных расходов",
    "expense_count": "число записей о расходах",
    "expense_categories": "категории расходов",
    "period_target": "план на период",
    "completion_percentage": "выполнение плана",
    "low_stock_examples": "примеры низких остатков",
    "snapshot_date": "дата снимка остатков",
}
_TECHNICAL_LABEL = re.compile(
    r"(?<!\w)\x60?(" + "|".join(_TECHNICAL_TRANSLATION) + r")\x60?"
    r"(?:\s*[:=]\s*\x60?(unavailable|not_requested|researched)\x60?)?(?!\w)",
    re.IGNORECASE,
)
_SEARCH_UNAVAILABLE = "Актуальные сведения по рынку не удалось проверить."
_HISTORY_TTL_SECONDS = 30 * 60
_MAX_CHATS = 512
_MAX_TURNS = 4


def _research_intent(question, history):
    text = question.casefold()
    refers_to_subject = bool(_SUBJECT_REFERENCE.search(text))
    follows = bool(history and (refers_to_subject or _FOLLOW_UP.search(text) or _REFRESH_SEARCH.search(text)))
    previous = history[-1] if follows else {}
    research = research_requested(text)
    carries_topic = refers_to_subject or (previous.get("market_subject") and _MARKET_FOLLOW_UP.search(text))
    topic = public_topic(text, previous.get("topic") if carries_topic else None)
    region = public_region(text)
    kind = research_kind(text)
    if follows:
        if topic is None:
            topic = previous["topic"]
        if region is None:
            region = previous["region"]
        if kind is None and topic == previous["topic"]:
            kind = previous["kind"]
        # Re-check current evidence only for follow-ups that ask for current facts,
        # sources, or how a market differs in another location.
        research = research or (
            previous["market_subject"] and bool(
                public_region(text) is not None
                or _MARKET_FOLLOW_UP.search(text)
                or _REFRESH_SEARCH.search(text)
            )
        )
    return research, topic, region, kind, follows


def _format_answer(answer, source_count, used_sources=None):
    """Remove internal markers and map cited evidence to its displayed numbering."""
    answer = _MODEL_LINK.sub(lambda match: match[1] or match[2] or "", answer)
    answer = _MODEL_URL.sub("", answer)

    def citation(match):
        group = match[1]
        if used_sources is None or not group or not re.fullmatch(r"[ \t0-9,;]+", group):
            return ""
        references = re.findall(r"[0-9]+", group)
        valid_ids = dict.fromkeys(
            int(reference) for reference in references if len(reference) <= 2 and 1 <= int(reference) <= source_count
        )
        return " ".join(f"[{used_sources.setdefault(source_id, len(used_sources) + 1)}]" for source_id in valid_ids)

    answer = _EMPTY_CITATION.sub("", _CITATION.sub(citation, answer))
    return _TECHNICAL_LABEL.sub(
        lambda match: _SEARCH_UNAVAILABLE if (match[2] or "").casefold() == "unavailable"
        else _TECHNICAL_TRANSLATION[match[1].casefold()],
        answer,
    ).strip()


SERVICE_ERRORS = {
    "not_configured": (503, "AI-ассистент пока недоступен. Попросите администратора настроить подключение к Gemini."),
    "credentials": (503, "Gemini отклонил подключение. Попросите администратора проверить настройки."),
    "configuration": (503, "Не удалось применить настройки Gemini. Попросите администратора проверить конфигурацию."),
    "model_unavailable": (503, "Выбранная модель Gemini недоступна. Попросите администратора проверить GEMINI_MODEL и доступ проекта."),
    "quota": (429, "Достигнута квота проекта Gemini. Попробуйте позже или попросите администратора проверить лимиты в Google AI Studio."),
    "timeout": (504, "Gemini не успел ответить. Попробуйте ещё раз чуть позже."),
    "network": (503, "Не удалось связаться с Gemini. Попробуйте немного позже."),
    "temporary": (503, "Сервис Gemini временно недоступен. Попробуйте немного позже."),
    "output_limit": (502, "Gemini достиг лимита длины ответа. Задайте более узкий вопрос."),
    "empty_response": (502, "Gemini вернул пустой ответ. Попробуйте переформулировать вопрос."),
    "blocked": (422, "Gemini не смог обработать вопрос. Переформулируйте его и попробуйте снова."),
    "context_size": (503, "Объём данных превышает лимит ассистента. Попросите администратора проверить настройки."),
    "sensitive_question": (400, "Удалите конфиденциальные данные из вопроса."),
    "unavailable": (502, "Не удалось получить ответ Gemini. Попробуйте немного позже."),
}


def register_ai_assistant(app):
    request_times = {}
    request_lock = Lock()
    chats = OrderedDict()
    chat_lock = Lock()

    def authorization_scope(actor):
        branch_id = assigned_ai_branch(actor)
        if branch_id is not None and db.session.get(Branch, branch_id) is None:
            raise PermissionError("The assigned branch is unavailable.")
        return actor.id, actor.role.lower(), branch_id, actor.session_version

    def read_history(token, scope):
        with chat_lock:
            now = time.monotonic()
            while chats and next(iter(chats.values()))[0] <= now:
                chats.popitem(last=False)
            state = chats.get(token)
            if state is not None and state[1] != scope:
                del chats[token]
                return None
            return state

    def store_turn(token, scope, state, turn):
        with chat_lock:
            # Discard slow writes after another request has changed this chat.
            if chats.get(token) is not state:
                return
            now = time.monotonic()
            previous = state[2] if state is not None and state[0] > now else ()
            chats[token] = (now + _HISTORY_TTL_SECONDS, scope, (*previous, turn)[-_MAX_TURNS:])
            chats.move_to_end(token)
            if len(chats) > _MAX_CHATS:
                chats.popitem(last=False)

    def reserve_request(user_id):
        policy = get_user_request_limit()
        with request_lock:
            now = time.monotonic()
            cutoff = now - policy["window_seconds"]
            if user_id not in request_times and len(request_times) >= 10000:
                for key, times in list(request_times.items()):
                    if times[-1] <= cutoff:
                        del request_times[key]
                if len(request_times) >= 10000:
                    return policy["window_seconds"]
            times = request_times.setdefault(user_id, deque())
            while times and times[0] <= cutoff:
                times.popleft()
            if len(times) >= policy["requests"]:
                return max(1, ceil(times[0] - cutoff))
            times.append(now)
            return None

    @app.route("/ai-assistant", methods=["GET", "POST"])
    @role_required("admin", "manager")
    def ai_assistant():
        @after_this_request
        def disable_cache(response):
            response.headers["Cache-Control"] = "no-store"
            return response

        token = session.get("ai_csrf_token")
        actor = db.session.get(User, session["user_id"])
        try:
            scope = authorization_scope(actor)
            if scope[-1] != session.get("staff_session_version"):
                raise PermissionError("The staff session was revoked.")
        except PermissionError:
            with chat_lock:
                chats.pop(token, None)
            return render_template("403.html", requested_path=request.path), 403

        today = date.today()
        start = today.replace(day=1)
        if request.method == "GET":
            if token is None:
                token = session["ai_csrf_token"] = secrets.token_urlsafe(32)
            read_history(token, scope)
            try:
                max_question_chars = get_max_question_chars()
            except AIServiceError:
                max_question_chars = DEFAULT_MAX_QUESTION_CHARS
            return render_template(
                "ai_assistant.html", csrf_token=token, max_question_chars=max_question_chars,
                start_date=start, end_date=today,
            )

        submitted = request.headers.get("X-CSRF-Token", "")
        if not token or not hmac.compare_digest(token.encode(), submitted.encode()):
            return jsonify(error="Обновите страницу и отправьте вопрос снова."), 403

        request.max_content_length = 128 * 1024
        try:
            payload = request.get_json(silent=True)
        except RequestEntityTooLarge:
            return jsonify(error="Вопрос слишком длинный. Сократите его и повторите попытку."), 413

        try:
            try:
                question = validate_question(payload.get("question") if isinstance(payload, dict) else None)
            except ValueError:
                return jsonify(error=f"Введите вопрос длиной до {get_max_question_chars()} символов."), 400

            retry_after = reserve_request(scope[0])
            if retry_after is not None:
                minutes = ceil(retry_after / 60)
                return jsonify(error=f"Лимит вопросов BMS исчерпан. Повторите попытку через {minutes} мин."), 429, {
                    "Retry-After": str(retry_after),
                }
            gemini_key, tavily_key = get_provider_keys(question)
            state = read_history(token, scope)
            history = state[2] if state is not None else ()
            research, topic, region, kind, follows = _research_intent(question, history)
            context = build_ai_context(actor, start, today)
            prompt_history = [
                {"question": turn["question"], "answer": _format_answer(turn["answer"], 0)}
                for turn in history
            ]
            db.session.remove()
            evidence = []
            evidence_at = None
            keyless = os.environ.get("TAVILY_KEYLESS", "").strip() == "1"
            if research:
                if follows and (tavily_key or keyless) and not _REFRESH_SEARCH.search(question.casefold()):
                    now = time.monotonic()
                    for turn in reversed(history):
                        if (turn["topic"], turn["region"], turn["kind"]) == (topic, region, kind) and (
                            turn["evidence"] and now - turn["evidence_at"] < _HISTORY_TTL_SECONDS
                        ):
                            evidence, evidence_at = turn["evidence"], turn["evidence_at"]
                            break
                if not evidence:
                    evidence = search_market(
                        topic, region, kind, api_key=tavily_key, keyless=keyless, private_values=(gemini_key,),
                    )
                    if evidence:
                        evidence_at = time.monotonic()
            answer = analyze_business_question(
                question, context, history=prompt_history, evidence=evidence,
                web_status="researched" if evidence else "unavailable" if research else "not_requested",
            )
            basis_line = _BASIS_LINE.search(answer)
            labels = {label.upper() for label in _ANSWER_BASIS.findall(basis_line[1])} if basis_line else set()
            used_sources = {}
            answer = _format_answer(answer, len(evidence), used_sources)
            if "BMS" in labels:
                answer = _FINANCIAL_MISLABEL.sub(_REVENUE_LESS_EXPENSES, answer)
            if not answer:
                raise AIServiceError("Gemini returned an empty response.", "empty_response")
            if authorization_scope(db.session.get(User, scope[0])) != scope:
                raise PermissionError("The authorization scope changed.")
            store_turn(token, scope, state, {
                "question": question[:800], "answer": answer[:1000],
                "market_subject": research or bool(
                    follows and history[-1]["market_subject"] and topic == history[-1]["topic"]
                ),
                "topic": topic, "region": region, "kind": kind,
                "evidence": [evidence[index - 1] for index in used_sources], "evidence_at": evidence_at,
            })
            basis = ["bms"] if "BMS" in labels else []
            if "ADVICE" in labels or (not basis and not used_sources):
                basis.append("general")
            web_status = "not_requested"
            if used_sources:
                basis.append("web")
                web_status = "researched"
            elif research:
                web_status = "unavailable"
                if _SEARCH_UNAVAILABLE not in answer:
                    answer += f"\n\n{_SEARCH_UNAVAILABLE}"
            return jsonify(
                answer=answer, basis=basis, web_status=web_status,
                sources=[{"id": number, "title": evidence[index - 1]["title"], "url": evidence[index - 1]["url"]}
                         for index, number in used_sources.items()],
            )
        except PermissionError:
            with chat_lock:
                if chats.get(token) is not None and chats[token][1] == scope:
                    del chats[token]
            return jsonify(error="У вас нет доступа к данным для этого запроса."), 403
        except AIServiceError as error:
            status, message = SERVICE_ERRORS.get(error.code, SERVICE_ERRORS["unavailable"])
            return jsonify(error=message), status
        except ValueError:
            return jsonify(error="Не удалось подготовить данные для анализа. Обратитесь к администратору."), 503
