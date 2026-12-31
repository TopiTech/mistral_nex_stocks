"""
Tests for utils/validators.py — input validation, JSON extraction, content extraction.
"""

import json
import math
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils.validators import (
    _is_chat_content_failure,
    extract_chat_content,
    extract_json_payload,
    normalize_analysis_result,
    normalize_chat_parse_payload,
    safe_parse_analysis_result,
    validate_analysis_result,
)


class NormalizeAnalysisResultTestCase(unittest.TestCase):
    """normalize_analysis_result のテスト"""

    def test_empty_dict_gets_defaults(self):
        result = normalize_analysis_result({})
        self.assertEqual(result["recommendation"], "中立")
        self.assertEqual(result["sentiment"], "中立")
        self.assertEqual(result["target_price_3m"], 0)
        self.assertIsInstance(result["key_catalysts"], list)
        self.assertIsInstance(result["risk_factors"], list)

    def test_partial_result_preserves_values(self):
        result = normalize_analysis_result({"recommendation": "買い", "sentiment": "強気"})
        self.assertEqual(result["recommendation"], "買い")
        self.assertEqual(result["sentiment"], "強気")
        # Missing keys get defaults
        self.assertEqual(result["target_price_3m"], 0)

    def test_converts_non_list_catalysts_to_list(self):
        result = normalize_analysis_result({"key_catalysts": "single catalyst"})
        self.assertIsInstance(result["key_catalysts"], list)

    def test_converts_non_list_risks_to_list(self):
        result = normalize_analysis_result({"risk_factors": "single risk"})
        self.assertIsInstance(result["risk_factors"], list)

    def test_none_values_are_overwritten(self):
        result = normalize_analysis_result({"recommendation": None, "sentiment": None})
        self.assertEqual(result["recommendation"], "中立")
        self.assertEqual(result["sentiment"], "中立")


class ValidateAnalysisResultTestCase(unittest.TestCase):
    """validate_analysis_result のテスト"""

    def test_valid_result(self):
        valid, reason = validate_analysis_result({"analysis_summary": "Test"})
        self.assertTrue(valid)
        self.assertEqual(reason, "")

    def test_valid_with_recommendation(self):
        valid, _reason = validate_analysis_result({"recommendation": "買い"})
        self.assertTrue(valid)

    def test_none_returns_false(self):
        valid, reason = validate_analysis_result(None)
        self.assertFalse(valid)
        self.assertIn("not an object", reason)

    def test_empty_dict_returns_false(self):
        valid, reason = validate_analysis_result({})
        self.assertFalse(valid)
        self.assertIn("missing core", reason)

    def test_non_numeric_target_price(self):
        valid, reason = validate_analysis_result(
            {
                "analysis_summary": "test",
                "target_price_3m": "not-a-number",
            }
        )
        self.assertFalse(valid)
        self.assertIn("numeric", reason)

    def test_non_list_catalysts(self):
        valid, reason = validate_analysis_result(
            {
                "analysis_summary": "test",
                "key_catalysts": "not-a-list",
            }
        )
        self.assertFalse(valid)
        self.assertIn("array", reason)

    def test_non_finite_target_price_is_rejected_and_falls_back(self):
        invalid_result = {"analysis_summary": "test", "target_price_3m": math.nan}
        valid, reason = validate_analysis_result(invalid_result)
        self.assertFalse(valid)
        self.assertIn("finite", reason)

        parsed = safe_parse_analysis_result(
            {"choices": [{"message": {"content": invalid_result}}]},
            api_key="test",
            repair_func=lambda *_args: (invalid_result, False),
        )
        self.assertTrue(parsed["fallback_used"])
        self.assertTrue(math.isfinite(parsed["target_price_3m"]))


class ExtractChatContentTestCase(unittest.TestCase):
    """extract_chat_content のテスト"""

    def test_simple_string_content(self):
        response = {"choices": [{"message": {"content": "Hello world"}}]}
        result = extract_chat_content(response)
        self.assertEqual(result, "Hello world")

    def test_empty_response(self):
        result = extract_chat_content(None)
        self.assertIn("空", result)

    def test_error_object_response(self):
        response = {"object": "error", "message": "Rate limit exceeded"}
        result = extract_chat_content(response)
        self.assertEqual(result, "(AIサービスから有効な応答を取得できませんでした)")

    def test_error_dict_response(self):
        response = {"error": {"message": "Invalid API key"}}
        result = extract_chat_content(response)
        self.assertEqual(result, "(AIサービスから有効な応答を取得できませんでした)")

    def test_list_content_chunks(self):
        response = {
            "choices": [
                {
                    "message": {
                        "content": [
                            {"type": "text", "text": "Hello "},
                            {"type": "text", "text": "world!"},
                        ]
                    }
                }
            ]
        }
        result = extract_chat_content(response)
        self.assertEqual(result, "Hello world!")

    def test_thinking_chunks_are_skipped(self):
        response = {
            "choices": [
                {
                    "message": {
                        "content": [
                            {"type": "thinking", "thinking": "I think..."},
                            {"type": "text", "text": "Final answer"},
                        ]
                    }
                }
            ]
        }
        result = extract_chat_content(response)
        self.assertEqual(result, "Final answer")

    def test_no_choices(self):
        response = {"foo": "bar"}
        result = extract_chat_content(response)
        self.assertEqual(result, "(AIサービスから有効な応答を取得できませんでした)")

    def test_text_chunks_with_null_thinking_fields_are_not_misclassified(self):
        from types import SimpleNamespace

        dict_resp = {
            "choices": [
                {
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": "Visible dict text",
                                "thinking": None,
                                "reasoning_content": "",
                                "reasoning": None,
                            }
                        ]
                    }
                }
            ]
        }
        self.assertEqual(extract_chat_content(dict_resp), "Visible dict text")
        self.assertEqual(
            extract_chat_content(dict_resp, preserve_for_history=True),
            "Visible dict text",
        )

        obj_resp = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=[
                            SimpleNamespace(
                                type="text",
                                text="Visible obj text",
                                thinking=None,
                                reasoning_content="",
                                reasoning=None,
                            )
                        ]
                    )
                )
            ]
        )
        self.assertEqual(extract_chat_content(obj_resp), "Visible obj text")


class ExtractJsonPayloadTestCase(unittest.TestCase):
    """extract_json_payload のテスト"""

    def test_simple_json_object(self):
        result = extract_json_payload('{"key": "value"}')
        parsed = json.loads(result)
        self.assertEqual(parsed["key"], "value")

    def test_markdown_fence(self):
        result = extract_json_payload('```json\n{"key": "value"}\n```')
        parsed = json.loads(result)
        self.assertEqual(parsed["key"], "value")

    def test_markdown_fence_without_json_label(self):
        result = extract_json_payload('```\n{"key": "value"}\n```')
        parsed = json.loads(result)
        self.assertEqual(parsed["key"], "value")

    def test_dict_input_passed_through(self):
        result = extract_json_payload({"key": "value"})
        parsed = json.loads(result)
        self.assertEqual(parsed["key"], "value")

    def test_trailing_comma_removed(self):
        result = extract_json_payload('{"key": "value",}')
        parsed = json.loads(result)
        self.assertEqual(parsed["key"], "value")

    def test_truncated_closing_braces_salvaged(self):
        result = extract_json_payload('{"key": {"nested": "value"')
        parsed = json.loads(result)
        self.assertEqual(parsed["key"]["nested"], "value")

    def test_empty_string_raises(self):
        with self.assertRaises(ValueError):
            extract_json_payload("")

    def test_no_json_block_raises(self):
        with self.assertRaises(ValueError):
            extract_json_payload("just some text without json")

    def test_field_extraction_fallback(self):
        # depth tracking が失敗するが、required_fields の正規表現マッチで修復
        text = 'Some text with "recommendation": "Buy" and "sentiment": "Bullish" but no valid JSON'
        result = extract_json_payload(text, required_fields=["recommendation", "sentiment"])
        parsed = json.loads(result)
        self.assertIn("recommendation", parsed)
        self.assertEqual(parsed["recommendation"], "Buy")

    def test_overflowing_numeric_literal_is_not_salvaged_as_infinity(self):
        # 1e999 is a syntactically valid JSON number whose float() is inf.
        # parse_constant never sees it, so the parse_float guard must reject the
        # literal: the existing salvage path may keep the valid prefix, but it
        # must never hand back a non-finite number.
        result = extract_json_payload('{"a": 1, "b": 1e999}')
        self.assertEqual(json.loads(result), {"a": 1})

        only_overflow = json.loads(extract_json_payload('{"n": 1e999}'))
        self.assertFalse(
            any(value == float("inf") for value in only_overflow.values()),
            f"non-finite value escaped: {only_overflow!r}",
        )

    def test_large_but_finite_numeric_literal_still_parses(self):
        result = extract_json_payload('{"n": 1e308}')
        self.assertEqual(json.loads(result)["n"], 1e308)

class TemplateConfigSchemaTestCase(unittest.TestCase):
    """Test TemplateConfigSchema template configuration validation."""

    def test_app_config_schema_openai_fields_preservation(self):
        from schemas.config import TemplateConfigSchema

        data = {
            "has_mistral_api_key": False,
            "has_openai_api_key": True,
            "has_langsearch_api_key": False,
            "has_tavily_api_key": False,
            "has_alphavantage_api_key": False,
            "has_ai_access": True,
            "ai_provider": "openai_compatible",
            "is_beta_provider": True,
            "provider_notice": "Beta notice",
            "openai_base_url": "https://api.openai.com/v1",
            "openai_model": "gpt-4o",
            "openai_embeddings_model": "text-embedding-3-large",
            "is_local_openai_base_url": False,
            "api_mode": "chat",
            "agent_id": "",
            "preview_mode": False,
            "model_selectable": True,
            "mistral_model": "mistral-medium-3.5",
            "is_ai_technical_lines_eligible": True,
        }
        schema = TemplateConfigSchema.model_validate(data)
        dumped = schema.model_dump()
        self.assertEqual(dumped["ai_provider"], "openai_compatible")
        self.assertTrue(dumped["has_openai_api_key"])
        self.assertEqual(dumped["openai_model"], "gpt-4o")
        self.assertEqual(dumped["openai_embeddings_model"], "text-embedding-3-large")
        self.assertTrue(dumped["is_beta_provider"])


class DeeplyNestedProviderContentTestCase(unittest.TestCase):
    """RecursionError (a RuntimeError subclass) must not escape the parsers.

    json.loads / json.dumps raise RecursionError on pathologically nested
    input, and the helpers only caught ValueError/TypeError/KeyError. That let
    a deeply nested provider payload crash the extraction path instead of
    yielding the documented failure sentinel / None fallback.
    """

    @staticmethod
    def _deep_dict(depth: int = 5000) -> dict:
        root: dict = {}
        node = root
        for _ in range(depth):
            child: dict = {}
            node["a"] = child
            node = child
        return root

    def test_extract_chat_content_deep_dict_returns_failure_sentinel(self):
        response = {"choices": [{"message": {"content": self._deep_dict()}}]}
        # CPython 3.14 serializes deep dicts iteratively, so json.dumps no
        # longer raises RecursionError there; extraction must still never raise.
        self.assertIsInstance(extract_chat_content(response), str)
        # Force the RecursionError guard to cover the failure-sentinel path on
        # every interpreter version.
        with patch.object(json, "dumps", side_effect=RecursionError("too deep")):
            content = extract_chat_content(response)
        self.assertIsInstance(content, str)
        self.assertTrue(_is_chat_content_failure(content))

    def test_normalize_chat_parse_payload_deep_json_string_returns_none(self):
        response = {"choices": [{"message": {"content": "[" * 5000 + "]" * 5000}}]}
        self.assertIsNone(normalize_chat_parse_payload(response))

    def test_safe_parse_analysis_result_deep_content_falls_back(self):
        response = {"choices": [{"message": {"content": "[" * 5000 + "]" * 5000}}]}
        result = safe_parse_analysis_result(
            response, "test-key", repair_func=lambda _key, _content: ({}, "")
        )
        self.assertFalse(result["parsed"])
        self.assertTrue(result["fallback_used"])


class NonFiniteAnalysisResultTestCase(unittest.TestCase):
    """normalize_analysis_result must leave only strict-JSON-safe leaves."""

    def test_unknown_extra_fields_with_non_finite_floats_are_sanitized(self):
        result = normalize_analysis_result(
            {
                "recommendation": "買い",
                "sentiment": "強気",
                "rating": float("nan"),
                "extra": {"score": float("inf"), "history": [1.0, float("-inf")]},
            }
        )
        # Strict JSON serialization (the SSE / stream contract) must succeed.
        decoded = json.loads(json.dumps(result, ensure_ascii=False, allow_nan=False))
        self.assertIsNone(decoded["rating"])
        self.assertEqual(decoded["extra"]["score"], None)
        self.assertEqual(decoded["extra"]["history"], [1.0, None])
        self.assertEqual(decoded["recommendation"], "買い")

    def test_safe_parse_sanitizes_parsed_payload_extras(self):
        response = {
            "choices": [
                {
                    "message": {
                        "parsed": {
                            "recommendation": "買い",
                            "sentiment": "強気",
                            "upside": float("inf"),
                            "notes": [float("nan")],
                        }
                    }
                }
            ]
        }
        result = safe_parse_analysis_result(
            response, "test-key", repair_func=lambda _key, _content: ({}, "")
        )
        json.dumps(result, ensure_ascii=False, allow_nan=False)
        self.assertTrue(result["parsed"])
        self.assertIsNone(result["upside"])
        self.assertEqual(result["notes"], [None])

    def test_shared_and_cyclic_references_are_sanitized(self):
        shared = {"score": float("nan")}
        cyclic: dict = {"v": float("inf")}
        cyclic["self"] = cyclic
        result = normalize_analysis_result(
            {"sentiment": "強気", "p": shared, "q": shared, "loop": cyclic}
        )
        self.assertIsNone(result["p"]["score"])
        self.assertIsNone(result["q"]["score"])  # shared copy, not the raw alias
        self.assertIsNone(result["loop"]["v"])
        self.assertIs(result["loop"]["self"], result["loop"])


if __name__ == "__main__":
    unittest.main()
