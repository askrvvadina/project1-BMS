"""Flask entry point for the read-only business assistant."""

import hmac
import os
import re
import secrets
import time
from collections import OrderedDict, deque
from math import ceil
from threading import Lock

from flask import jsonify, render_template, request, session

from app import db, role_required
from app.ai_context import assigned_ai_branch, build_ai_context
from app.ai_history import (
    MAX_TITLE, NEW_TITLE, MessageConflict, begin_write, contains_credentials, conversation_summary,
    history_for_prompt, replay_result, scoped_chats, transcript, utc_now, valid_chat_id,
)
from app.ai_research import public_region, public_topic, research_kind, research_requested, search_market
from app.ai_routing import route_question
from app.ai_service import (
    AIServiceError,
    DEFAULT_MAX_QUESTION_CHARS,
    analyze_business_question,
    get_max_question_chars,
    get_provider_keys,
    get_user_request_limit,
    validate_question,
)
from app.models import AIConversation, AIMessage, Branch, User
from app.reporting_dates import business_today


_SUBJECT_REFERENCE = re.compile(
    r"\b(?:эт[аоуимх]|этого|этой|этих|такие|такой|из них|из списка|из перечисленных|предыдущ\w*|"
    r"вышеуказанн\w*|предложенн\w*|рекомендованн\w*)\b|"
    r"(?:по|из) (?:твоим|вашим) рекомендаци\w*|котор\w* (?:ты|вы) (?:рекомендовал|предложил)\w*"
)
_FOLLOW_UP = re.compile(
    r"^\s*(?:а\s|и\s+как\b|а[?!.]|what about\b|and\b|почему\b|подробнее\b|продолжи\b|"
    r"уточни\b|приведи\b|приведите\b|покажи пример\b|дай пример\b|разверни\b|по (?:филиалам|дням)\b|"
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
_EVIDENCE_TTL_SECONDS = 30 * 60
_MAX_CACHED_EVIDENCE = 512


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
    "not_configured": (503, "Бизнес-ассистент пока недоступен. Попросите администратора настроить подключение к Gemini."),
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
    evidence_cache = OrderedDict()
    evidence_lock = Lock()

    def authorization_scope(actor):
        branch_id = assigned_ai_branch(actor)
        if branch_id is not None and db.session.get(Branch, branch_id) is None:
            raise PermissionError("The assigned branch is unavailable.")
        return actor.id, actor.role.lower(), branch_id, actor.session_version

    def current_scope():
        actor = db.session.get(User, session["user_id"], populate_existing=True)
        scope = authorization_scope(actor)
        if scope[-1] != session.get("staff_session_version"):
            raise PermissionError("The staff session was revoked.")
        return actor, scope

    def valid_csrf():
        token = session.get("ai_csrf_token")
        submitted = request.headers.get("X-CSRF-Token", "")
        return bool(token and hmac.compare_digest(token.encode(), submitted.encode()))

    def chat_not_found():
        return jsonify(error="Чат недоступен."), 404

    @app.after_request
    def disable_ai_cache(response):
        if request.endpoint in {"ai_assistant", "ai_chat_collection", "ai_chat"}:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/ai-assistant/conversations", methods=["GET", "POST"])
    @role_required("admin", "manager")
    def ai_chat_collection():
        if request.method == "POST" and not valid_csrf():
            return jsonify(error="Обновите страницу и повторите запрос."), 403
        try:
            if request.method == "POST":
                begin_write()
            _, scope = current_scope()
        except PermissionError:
            return jsonify(error="У вас нет доступа к ассистенту."), 403
        if request.method == "GET":
            chats = scoped_chats(scope).order_by(AIConversation.updated_at.desc(), AIConversation.id.desc())
            return jsonify(conversations=[conversation_summary(chat) for chat in chats], today=business_today().isoformat())

        payload = request.get_json(silent=True)
        chat_id = payload.get("id") if isinstance(payload, dict) else None
        if not valid_chat_id(chat_id):
            return jsonify(error="Некорректный идентификатор чата."), 400
        chat = db.session.get(AIConversation, chat_id)
        if chat is not None:
            if (chat.user_id, chat.role, chat.branch_id) != scope[:3]:
                return chat_not_found()
            return jsonify(conversation_summary(chat))
        now = utc_now()
        chat = AIConversation(id=chat_id, user_id=scope[0], role=scope[1], branch_id=scope[2],
                              title=NEW_TITLE, created_at=now, updated_at=now)
        db.session.add(chat)
        db.session.commit()
        return jsonify(conversation_summary(chat)), 201

    @app.route("/ai-assistant/conversations/<chat_id>", methods=["GET", "PATCH", "DELETE"])
    @role_required("admin", "manager")
    def ai_chat(chat_id):
        if request.method != "GET" and not valid_csrf():
            return jsonify(error="Обновите страницу и повторите запрос."), 403
        if not valid_chat_id(chat_id):
            return chat_not_found()
        try:
            if request.method != "GET":
                begin_write()
            _, scope = current_scope()
        except PermissionError:
            return jsonify(error="У вас нет доступа к ассистенту."), 403
        chat = scoped_chats(scope).filter_by(id=chat_id).one_or_none()
        if chat is None:
            return chat_not_found()
        if request.method == "GET":
            before = request.args.get("before", type=int)
            if "before" in request.args and (before is None or not 0 < before <= 2**63 - 1):
                return jsonify(error="Некорректная страница чата."), 400
            return jsonify(**conversation_summary(chat), **transcript(chat_id, before))
        if request.method == "DELETE":
            # The application also supports SQLite connections with FK enforcement off.
            AIMessage.query.filter_by(conversation_id=chat_id).delete()
            db.session.delete(chat)
            db.session.commit()
            with evidence_lock:
                for key in tuple(evidence_cache):
                    if key[0] == chat_id:
                        del evidence_cache[key]
            return "", 204

        payload = request.get_json(silent=True)
        title = payload.get("title") if isinstance(payload, dict) else None
        title = " ".join(title.split()) if isinstance(title, str) else ""
        if not 1 <= len(title) <= MAX_TITLE or contains_credentials(title):
            return jsonify(error="Введите название до 100 символов без конфиденциальных данных."), 400
        chat.title = title
        db.session.commit()
        return jsonify(conversation_summary(chat))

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
        token = session.get("ai_csrf_token")
        try:
            actor, scope = current_scope()
        except PermissionError:
            return render_template("403.html", requested_path=request.path), 403

        today = business_today()
        start = today.replace(day=1)
        if request.method == "GET":
            if token is None:
                token = session["ai_csrf_token"] = secrets.token_urlsafe(32)
            try:
                max_question_chars = get_max_question_chars()
            except AIServiceError:
                max_question_chars = DEFAULT_MAX_QUESTION_CHARS
            return render_template(
                "ai_assistant.html", csrf_token=token, max_question_chars=max_question_chars,
                start_date=start, end_date=today,
            )

        if not valid_csrf():
            return jsonify(error="Обновите страницу и отправьте вопрос снова."), 403

        request.max_content_length = 128 * 1024
        payload = request.get_json(silent=True)

        try:
            try:
                question = validate_question(payload.get("question") if isinstance(payload, dict) else None)
            except ValueError:
                return jsonify(error=f"Введите вопрос длиной до {get_max_question_chars()} символов."), 400
            chat_id, request_id = payload.get("conversation_id"), payload.get("request_id")
            if not valid_chat_id(chat_id) or not valid_chat_id(request_id):
                return jsonify(error="Укажите чат и идентификатор запроса."), 400
            chat = scoped_chats(scope).filter_by(id=chat_id).one_or_none()
            if chat is None:
                return chat_not_found()
            chat_created_at = chat.created_at
            if contains_credentials(question):
                raise AIServiceError("Remove credentials from the question.", "sensitive_question")
            replay = replay_result(chat_id, request_id, question)
            if replay is not None:
                return jsonify(replay)

            retry_after = reserve_request(scope[0])
            if retry_after is not None:
                minutes = ceil(retry_after / 60)
                return jsonify(error=f"Лимит вопросов BMS исчерпан. Повторите попытку через {minutes} мин."), 429, {
                    "Retry-After": str(retry_after),
                }
            gemini_key, tavily_key = get_provider_keys(question)
            history = history_for_prompt(chat_id)
            research, topic, region, kind, follows = _research_intent(question, history)
            category, sections = route_question(
                question, research=research, previous_sections=history[-1]["sections"] if follows else (),
                follows=follows,
            )
            context = build_ai_context(actor, start, today) if sections else None
            prompt_history = [
                {"question": turn["question"], "answer": _format_answer(turn["answer"], 0)}
                for turn in history if follows and (
                    (not turn["sections"] and (category != "market" or turn["market_subject"]))
                    or (turn["sections"] and turn["sections"] <= sections)
                )
            ]
            db.session.remove()
            evidence = []
            evidence_at = None
            keyless = os.environ.get("TAVILY_KEYLESS", "").strip() == "1"
            if research:
                if follows and (tavily_key or keyless) and not _REFRESH_SEARCH.search(question.casefold()):
                    now = time.monotonic()
                    for turn in reversed(history):
                        if (turn["topic"], turn["region"], turn["kind"]) == (topic, region, kind):
                            with evidence_lock:
                                cached = evidence_cache.get((chat_id, turn["id"]))
                            if cached is not None and now - cached[1] < _EVIDENCE_TTL_SECONDS:
                                evidence, evidence_at = cached
                                break
                if not evidence:
                    evidence = search_market(
                        topic, region, kind, api_key=tavily_key, keyless=keyless, private_values=(gemini_key,),
                    )
                    evidence = [source for source in evidence if not any(
                        contains_credentials(source[key]) for key in ("title", "url", "snippet", "published_date")
                    )]
                    if evidence:
                        evidence_at = time.monotonic()
            answer = analyze_business_question(
                question, context, context_sections=sections, history=prompt_history, evidence=evidence,
                web_status="researched" if evidence else "unavailable" if research else "not_requested",
            )
            if contains_credentials(answer):
                raise AIServiceError("The response contained restricted data.")
            basis_line = _BASIS_LINE.search(answer)
            labels = {label.upper() for label in _ANSWER_BASIS.findall(basis_line[1])} if basis_line else set()
            if context is None:
                labels.discard("BMS")
            used_sources = {}
            answer = _format_answer(answer, len(evidence), used_sources)
            if "BMS" in labels:
                answer = _FINANCIAL_MISLABEL.sub(_REVENUE_LESS_EXPENSES, answer)
            if not answer:
                raise AIServiceError("Gemini returned an empty response.", "empty_response")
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
            details = {
                "basis": basis, "web_status": web_status,
                "sources": [{"id": number, "title": evidence[index - 1]["title"], "url": evidence[index - 1]["url"]}
                            for index, number in used_sources.items()],
                "routing": {
                    "sections": sorted(sections), "topic": topic, "region": region, "kind": kind,
                    "market_subject": research or bool(
                        follows and history[-1]["market_subject"] and topic == history[-1]["topic"]
                    ),
                },
            }
            begin_write()
            if current_scope()[1] != scope:
                raise PermissionError("The authorization scope changed.")
            chat = scoped_chats(scope).filter_by(id=chat_id).one_or_none()
            if chat is None or chat.created_at != chat_created_at:
                return chat_not_found()
            replay = replay_result(chat_id, request_id, question)
            if replay is not None:
                return jsonify(replay)
            latest = db.session.query(db.func.max(AIMessage.id)).filter_by(conversation_id=chat_id).scalar()
            if latest != (history[-1]["id"] if history else None):
                raise MessageConflict
            timestamp = utc_now()
            if latest is None and chat.title == NEW_TITLE:
                chat.title = " ".join(question.split())[:MAX_TITLE]
            chat.updated_at = timestamp
            assistant = AIMessage(conversation_id=chat_id, request_id=request_id, role="assistant",
                                  content=answer, created_at=timestamp, details=details)
            db.session.add_all([
                AIMessage(conversation_id=chat_id, request_id=request_id, role="user",
                          content=question, created_at=timestamp), assistant,
            ])
            db.session.flush()
            assistant_id = assistant.id
            db.session.commit()
            if used_sources:
                with evidence_lock:
                    evidence_cache[(chat_id, assistant_id)] = ([evidence[index - 1] for index in used_sources], evidence_at)
                    if len(evidence_cache) > _MAX_CACHED_EVIDENCE:
                        evidence_cache.popitem(last=False)
            return jsonify(answer=answer, basis=basis, web_status=web_status, sources=details["sources"])
        except MessageConflict:
            return jsonify(error="Чат изменился. Обновите его и повторите запрос."), 409
        except PermissionError:
            return jsonify(error="У вас нет доступа к данным для этого запроса."), 403
        except AIServiceError as error:
            status, message = SERVICE_ERRORS.get(error.code, SERVICE_ERRORS["unavailable"])
            return jsonify(error=message), status
        except ValueError:
            return jsonify(error="Не удалось подготовить данные для анализа. Обратитесь к администратору."), 503
