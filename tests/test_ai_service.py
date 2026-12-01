import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from google import genai
from google.genai import errors, types
from httpx2 import Client, MockTransport, Response

from app.ai_service import (
    AIServiceError,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_MAX_OUTPUT_TOKENS,
    SYSTEM_INSTRUCTIONS,
    _create_client,
    analyze_business_question,
    get_user_request_limit,
)


def valid_context():
    return {
        "date_range": {"start": "2026-06-01", "end": "2026-06-01", "inclusive_days": 1},
        "scope": {"type": "network", "branch_count": 0},
        "sales": {"paid_revenue": "0.00", "sales_count": 0, "average_check": "0.00"},
        "targets": {
            "basis": "currently_configured_daily_targets_applied_to_requested_period",
            "daily_target": "0.00",
            "period_target": "0.00",
            "actual_sales": "0.00",
            "difference": "0.00",
            "completion_percentage": None,
        },
        "expenses": {
            "recorded_total": "0.00", "recorded_count": 0,
            "by_category": [], "other_category_count": 0, "other_category_total": "0.00",
        },
        "operating_result": "0.00",
        "previous_period": None,
        "inventory": {"snapshot_date": "2026-06-01", "by_branch": [], "low_stock_examples": []},
        "branch_comparisons": [],
        "daily_sales_trend": [{"date": "2026-06-01", "paid_revenue": "0.00"}],
        "data_limitations": ["No recorded sales."],
    }


class AiServiceTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.models.generate_content.return_value = SimpleNamespace(
            text="Fact: recorded revenue was 0.00. Recommendation: review the period after data is available."
        )
        self.env = patch.dict(os.environ, {"GEMINI_API_KEY": "test-secret-key"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("GEMINI_MODEL", None)
        os.environ.pop("GEMINI_FALLBACK_MODEL", None)

    def test_successful_response_uses_only_question_and_prepared_context(self):
        answer = analyze_business_question("Summarize sales", valid_context(), client=self.client)

        self.assertIn("Fact:", answer)
        self.client.models.generate_content.assert_called_once()
        call = self.client.models.generate_content.call_args
        self.assertEqual(call.kwargs["model"], DEFAULT_GEMINI_MODEL)
        request = json.loads(call.kwargs["contents"])
        expected_context = valid_context()
        expected_context["daily_sales_trend"] = {"2026-06-01": "0.00"}
        self.assertEqual(request, {"business_context": expected_context, "question": "Summarize sales"})
        self.assertEqual(call.kwargs["config"]["system_instruction"], SYSTEM_INSTRUCTIONS)
        config = types.GenerateContentConfig.model_validate(call.kwargs["config"])
        self.assertEqual(config.thinking_config.thinking_level, "LOW")
        self.assertEqual(config.max_output_tokens, DEFAULT_MAX_OUTPUT_TOKENS)
        self.assertNotIn("temperature", call.kwargs["config"])
        self.assertNotIn("tools", call.kwargs["config"])

    def test_model_and_timeout_are_configurable(self):
        with patch.dict(os.environ, {
            "GEMINI_MODEL": "configured-model",
            "AI_REQUEST_TIMEOUT_SECONDS": "11",
            "AI_MAX_OUTPUT_TOKENS": "128",
        }), patch("app.ai_service._create_client", return_value=self.client) as create_client:
            analyze_business_question("Trend?", valid_context())

        create_client.assert_called_once_with("test-secret-key", 11)
        call = self.client.models.generate_content.call_args
        self.assertEqual(call.kwargs["model"], "configured-model")
        self.assertEqual(call.kwargs["config"]["max_output_tokens"], 128)
        self.assertNotIn("thinking_config", call.kwargs["config"])

    def test_sdk_client_uses_bounded_timeout_and_disables_retries(self):
        with patch("google.genai.Client") as sdk_client:
            _create_client("mock-key", 7)

        options = sdk_client.call_args.kwargs["http_options"]
        self.assertEqual(options.timeout, 7000)
        self.assertEqual(options.retry_options.attempts, 1)

    def test_missing_api_key_fails_before_client_initialization(self):
        with patch.dict(os.environ, {}, clear=True), patch("app.ai_service._create_client") as create_client:
            with self.assertRaisesRegex(AIServiceError, "not configured"):
                analyze_business_question("Summarize sales", valid_context())
        create_client.assert_not_called()

    def test_invalid_question_and_oversized_question_are_rejected(self):
        with self.assertRaises(ValueError):
            analyze_business_question("  ", valid_context(), client=self.client)
        with self.assertRaisesRegex(ValueError, "length limit"):
            analyze_business_question("q" * 2001, valid_context(), client=self.client)
        self.client.models.generate_content.assert_not_called()

    def test_invalid_or_non_json_context_is_rejected(self):
        invalid_contexts = [
            {"unexpected": "field"},
            {**valid_context(), "customer_email": "private@example.test"},
            {**valid_context(), "sales": {"paid_revenue": float("nan")}},
            {**valid_context(), "branch_comparisons": [object()]},
        ]
        for context in invalid_contexts:
            with self.subTest(context=context):
                with self.assertRaises(ValueError):
                    analyze_business_question("Sales?", context, client=self.client)
        self.client.models.generate_content.assert_not_called()

    def test_oversized_context_is_rejected_before_model_request(self):
        context = valid_context()
        context["data_limitations"] = ["x" * 500]
        with patch.dict(os.environ, {"AI_MAX_CONTEXT_BYTES": "100"}):
            with self.assertRaisesRegex(AIServiceError, "size limit"):
                analyze_business_question("Sales?", context, client=self.client)
        self.client.models.generate_content.assert_not_called()

    def test_timeout_maps_to_safe_user_message(self):
        self.client.models.generate_content.side_effect = TimeoutError("provider timeout")
        with self.assertRaisesRegex(AIServiceError, "timed out"):
            analyze_business_question("Sales?", valid_context(), client=self.client)

    def test_rate_limit_and_quota_errors_are_not_retried(self):
        class QuotaError(RuntimeError):
            code = 429

        self.client.models.generate_content.side_effect = QuotaError("quota exceeded")
        with patch.dict(os.environ, {"GEMINI_FALLBACK_MODEL": "gemini-3.1-flash-lite"}), \
                self.assertRaisesRegex(AIServiceError, "quota is exhausted"):
            analyze_business_question("Sales?", valid_context(), client=self.client)
        self.client.models.generate_content.assert_called_once()

    def test_http_503_falls_back_with_identical_payload_and_remaining_deadline(self):
        history = [{"question": "Private prior question", "answer": "Private history"}]
        sources = [{"title": "Public source", "snippet": "Evidence", "published_date": "2026-06-01"}]
        generate = self.client.models.generate_content
        generate.side_effect = [
            errors.ServerError(503, {"error": {"status": "UNAVAILABLE", "message": "private provider detail"}}),
            SimpleNamespace(text="Fallback answer"),
        ]
        with patch.dict(os.environ, {
            "GEMINI_MODEL": "models/gemini-3.5-flash-lite",
            "GEMINI_FALLBACK_MODEL": "gemini-3.1-flash-lite",
            "AI_REQUEST_TIMEOUT_SECONDS": "10",
        }), patch("app.ai_service.monotonic", side_effect=[0, 0, 2.5, 2.5, 3]), \
                self.assertLogs("app.ai_service", level="INFO") as logs:
            answer = analyze_business_question(
                "Private question", valid_context(), history=history, evidence=sources,
                web_status="researched", client=self.client,
            )
        self.assertEqual(answer, "Fallback answer")
        primary, fallback = [call.kwargs for call in generate.call_args_list]
        self.assertEqual(primary["model"], "models/gemini-3.5-flash-lite")
        self.assertEqual(fallback["model"], "gemini-3.1-flash-lite")
        self.assertEqual(primary["contents"], fallback["contents"])
        payload = json.loads(fallback["contents"])
        self.assertEqual(payload["business_context"]["scope"], valid_context()["scope"])
        self.assertEqual(payload["history"], history)
        self.assertEqual(payload["web_evidence"][0]["snippet"], "Evidence")
        self.assertEqual(payload["web_status"], "researched")
        self.assertEqual(primary["config"]["http_options"]["timeout"], 10000)
        self.assertEqual(fallback["config"]["http_options"]["timeout"], 7500)
        for call in (primary, fallback):
            config = types.GenerateContentConfig.model_validate(call["config"])
            self.assertEqual(config.thinking_config.thinking_level, "LOW")
            self.assertEqual(config.system_instruction, SYSTEM_INSTRUCTIONS)
        self.assertIn("provider_http=503 model=models/gemini-3.5-flash-lite duration_ms=2500", logs.output[0])
        self.assertIn("provider_http=200 model=gemini-3.1-flash-lite duration_ms=500", logs.output[1])
        self.assertNotIn("Private", "\n".join(logs.output))
        self.assertNotIn("private provider detail", "\n".join(logs.output))

    def test_sdk_sends_one_request_per_model_on_http_503(self):
        requests = []

        def respond(request):
            requests.append(request)
            if len(requests) == 1:
                return Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE"}})
            return Response(200, json={"candidates": [{"content": {"parts": [{"text": "Fallback answer"}]}}]})

        with Client(transport=MockTransport(respond)) as transport, genai.Client(
            api_key="test-secret-key", vertexai=False, http_options=types.HttpOptions(
                httpx_client=transport, retry_options=types.HttpRetryOptions(attempts=1),
            ),
        ) as client, patch.dict(os.environ, {"GEMINI_FALLBACK_MODEL": "gemini-3.1-flash-lite"}):
            self.assertEqual(analyze_business_question("Sales?", valid_context(), client=client), "Fallback answer")
        self.assertEqual(len(requests), 2)
        self.assertTrue(requests[0].url.path.endswith(f"/{DEFAULT_GEMINI_MODEL}:generateContent"))
        self.assertTrue(requests[1].url.path.endswith("/gemini-3.1-flash-lite:generateContent"))
        self.assertEqual(requests[0].content, requests[1].content)
        for request in requests:
            self.assertLessEqual(float(request.headers["X-Server-Timeout"]), 40)

    def test_same_model_and_unconfigured_fallback_make_only_one_attempt(self):
        for fallback in ("", f"models/{DEFAULT_GEMINI_MODEL}"):
            with self.subTest(fallback=fallback), patch.dict(os.environ, {"GEMINI_FALLBACK_MODEL": fallback}):
                generate = self.client.models.generate_content
                generate.reset_mock()
                generate.side_effect = errors.ServerError(503, {"error": {"status": "UNAVAILABLE"}})
                with self.assertRaises(AIServiceError) as caught:
                    analyze_business_question("Sales?", valid_context(), client=self.client)
                self.assertEqual(caught.exception.code, "temporary")
                generate.assert_called_once()

    def test_configured_fallback_is_unused_on_success_or_other_errors(self):
        generate = self.client.models.generate_content
        with patch.dict(os.environ, {"GEMINI_FALLBACK_MODEL": "gemini-3.1-flash-lite"}):
            analyze_business_question("Sales?", valid_context(), client=self.client)
            generate.assert_called_once()
            for status in (400, 401, 403, 404, 500, 502, 504):
                with self.subTest(status=status):
                    generate.reset_mock()
                    generate.side_effect = errors.APIError(status, {})
                    with self.assertRaises(AIServiceError):
                        analyze_business_question("Sales?", valid_context(), client=self.client)
                    generate.assert_called_once()

    def test_fallback_failure_is_reported_without_a_third_attempt(self):
        generate = self.client.models.generate_content
        generate.side_effect = [
            errors.ServerError(503, {}), errors.ClientError(429, {}),
        ]
        with patch.dict(os.environ, {"GEMINI_FALLBACK_MODEL": "custom-text-model"}), \
                self.assertRaises(AIServiceError) as caught:
            analyze_business_question("Sales?", valid_context(), client=self.client)
        self.assertEqual(caught.exception.code, "quota")
        self.assertEqual(generate.call_count, 2)
        self.assertNotIn("thinking_config", generate.call_args.kwargs["config"])

    def test_deadline_prevents_fallback_and_rejects_a_late_response(self):
        for side_effect, clock, expected in (
            (errors.ServerError(503, {}), [0, 0, 10], "temporary"),
            (None, [0, 0, 10, 10], "timeout"),
        ):
            with self.subTest(expected=expected), patch.dict(os.environ, {
                "GEMINI_FALLBACK_MODEL": "gemini-3.1-flash-lite",
                "AI_REQUEST_TIMEOUT_SECONDS": "10",
            }), patch("app.ai_service.monotonic", side_effect=clock):
                generate = self.client.models.generate_content
                generate.reset_mock()
                generate.side_effect = side_effect
                with self.assertRaises(AIServiceError) as caught:
                    analyze_business_question("Sales?", valid_context(), client=self.client)
                self.assertEqual(caught.exception.code, expected)
                generate.assert_called_once()

    def test_misconfigured_model_cannot_log_a_key(self):
        self.client.models.generate_content.side_effect = errors.ClientError(404, {})
        with patch.dict(os.environ, {"GEMINI_MODEL": "test-secret-key"}), \
                self.assertLogs("app.ai_service", level="WARNING") as logs, self.assertRaises(AIServiceError):
            analyze_business_question("Sales?", valid_context(), client=self.client)
        self.assertIn("model=<redacted>", logs.output[0])
        self.assertNotIn("test-secret-key", logs.output[0])

    def test_invalid_credentials_do_not_leak_provider_error(self):
        class AuthError(RuntimeError):
            code = 401

        self.client.models.generate_content.side_effect = AuthError("bad credential test-secret-key")
        with self.assertRaises(AIServiceError) as caught:
            analyze_business_question("Sales?", valid_context(), client=self.client)
        self.assertIn("credentials", str(caught.exception))
        self.assertNotIn("test-secret-key", str(caught.exception))

    def test_network_failure_maps_to_safe_message(self):
        self.client.models.generate_content.side_effect = ConnectionError("connection refused")
        with self.assertRaisesRegex(AIServiceError, "could not be reached"):
            analyze_business_question("Sales?", valid_context(), client=self.client)

    def test_empty_and_malformed_responses_are_rejected(self):
        for response_text in (None, "   ", 42):
            with self.subTest(response=response_text):
                self.client.models.generate_content.return_value = SimpleNamespace(text=response_text)
                with self.assertRaisesRegex(AIServiceError, "empty response"):
                    analyze_business_question("Sales?", valid_context(), client=self.client)

    def test_api_key_never_appears_in_logs_or_errors(self):
        with self.assertLogs("app.ai_service", level="WARNING") as logs:
            self.client.models.generate_content.side_effect = RuntimeError("request failed test-secret-key")
            with self.assertRaises(AIServiceError) as caught:
                analyze_business_question("Sales?", valid_context(), client=self.client)
        self.assertNotIn("test-secret-key", str(caught.exception))
        self.assertNotIn("test-secret-key", "\n".join(logs.output))

    def test_token_exhaustion_with_or_without_visible_text_is_reported(self):
        for parts in ([types.Part(text="Internal reasoning", thought=True)], [types.Part(text="Partial answer")]):
            with self.subTest(parts=parts):
                self.client.models.generate_content.return_value = types.GenerateContentResponse(
                    candidates=[types.Candidate(finish_reason="MAX_TOKENS", content=types.Content(parts=parts))],
                    usage_metadata=types.GenerateContentResponseUsageMetadata(thoughts_token_count=512),
                )
                with self.assertLogs("app.ai_service", level="WARNING") as logs, self.assertRaises(AIServiceError) as caught:
                    analyze_business_question("Sales?", valid_context(), client=self.client)
                self.assertEqual(caught.exception.code, "output_limit")
                self.assertIn("thinking_tokens=512", logs.output[0])
                self.assertNotIn(parts[0].text, logs.output[0])

    def test_api_key_in_model_output_is_rejected(self):
        self.client.models.generate_content.return_value = SimpleNamespace(text="test-secret-key")
        with self.assertRaisesRegex(AIServiceError, "invalid response"):
            analyze_business_question("Sales?", valid_context(), client=self.client)

    def test_service_does_not_access_the_database_or_build_context(self):
        from app import db

        with patch.object(db.session, "get", side_effect=AssertionError("database accessed")), \
                patch.object(db.session, "execute", side_effect=AssertionError("database accessed")), \
                patch("app.ai_context.build_ai_context", side_effect=AssertionError("context rebuilt")):
            self.assertTrue(analyze_business_question("Sales?", valid_context(), client=self.client))

    def test_future_per_user_request_limit_is_small_and_configurable(self):
        self.assertEqual(get_user_request_limit(), {"requests": 5, "window_seconds": 3600})
        with patch.dict(os.environ, {
            "AI_REQUEST_LIMIT_PER_USER": "3",
            "AI_REQUEST_WINDOW_SECONDS": "600",
        }):
            self.assertEqual(get_user_request_limit(), {"requests": 3, "window_seconds": 600})


if __name__ == "__main__":
    unittest.main()
