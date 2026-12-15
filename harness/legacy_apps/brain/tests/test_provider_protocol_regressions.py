import copy
import unittest

from aovs.providers import Adapter, parse_result
from aovs.util import AppError


class ProviderProtocolRegressionTests(unittest.TestCase):
    @staticmethod
    def chat(message=None, finish="stop"):
        return {"choices": [{"message": {"content": "ok"} if message is None else message,
                             "finish_reason": finish}]}

    def assert_protocol_error(self, protocol, payload):
        with self.assertRaises(AppError) as error:
            parse_result(protocol, payload)
        self.assertEqual(error.exception.code, "protocol")
        self.assertEqual(error.exception.status, 502)

    def test_invalid_finish_types_raise_protocol_errors(self):
        for value in ([], {}, ["stop"], 0, True, None):
            with self.subTest(protocol="chat", value=value):
                self.assert_protocol_error("chat", self.chat(finish=value))
            with self.subTest(protocol="responses", value=value):
                self.assert_protocol_error("responses", {"status": value, "output": []})

    def test_invalid_tool_call_fields_raise_protocol_errors(self):
        for field in ("id", "name", "arguments"):
            values = (None, [], {}, 1, True)
            if field != "arguments":
                values += ("", "   ")
            for value in values:
                call = {"id": "call-1", "name": "list_sources", "arguments": "{}"}
                call[field] = value
                chat_call = {"id": call["id"], "type": "function", "function": {
                    "name": call["name"], "arguments": call["arguments"]}}
                response_call = {"type": "function_call", "call_id": call["id"],
                                 "name": call["name"], "arguments": call["arguments"]}
                with self.subTest(protocol="chat", field=field, value=value):
                    self.assert_protocol_error("chat", self.chat({"tool_calls": [chat_call]}, "tool_calls"))
                with self.subTest(protocol="responses", field=field, value=value):
                    self.assert_protocol_error("responses", {"status": "completed", "output": [response_call]})

    def test_invalid_responses_refusal_raises_protocol_error(self):
        for value in (None, [], {}, 1, True):
            with self.subTest(value=value):
                self.assert_protocol_error("responses", {"status": "completed", "output": [{
                    "type": "message", "content": [{"type": "refusal", "refusal": value}]}]})

    def test_invalid_incomplete_details_raise_protocol_errors(self):
        for value in ([], "reason", 1, False, {"reason": []}, {"reason": None}):
            with self.subTest(value=value):
                self.assert_protocol_error("responses", {"status": "incomplete", "output": [],
                                                         "incomplete_details": value})

    def test_invalid_chat_message_and_content_raise_protocol_errors(self):
        for value in (None, [], "", False):
            with self.subTest(message=value):
                payload = self.chat()
                payload["choices"][0]["message"] = value
                self.assert_protocol_error("chat", payload)
        for value in ({}, 1, True, [None], ["text"], [{"text": []}], [{"type": "text"}]):
            with self.subTest(content=value):
                self.assert_protocol_error("chat", self.chat({"content": value}))

    def test_invalid_chat_refusal_raises_protocol_error(self):
        for value in ([], {}, 1, False):
            with self.subTest(value=value):
                self.assert_protocol_error("chat", self.chat({"refusal": value}))

    def test_invalid_tool_call_containers_raise_protocol_errors(self):
        for value in ({}, "", False, [None], [{"function": []}], [{"function": {}}]):
            with self.subTest(value=value):
                self.assert_protocol_error("chat", self.chat({"tool_calls": value}, "tool_calls"))

    def test_chat_native_continuation_is_preserved_and_copied(self):
        message = {"role": "assistant", "content": None,
                   "reasoning_content": "private continuation",
                   "reasoning_details": [{"type": "opaque", "data": {"signature": [1, 2]}}],
                   "extra_content": {"provider": {"continuation": "blob"}},
                   "tool_calls": [{"id": "c1", "type": "function",
                                   "function": {"name": "list_sources", "arguments": "{}"},
                                   "extra_content": {"google": {"thought_signature": "signature"}}}]}
        expected = copy.deepcopy(message)
        result = parse_result("chat", self.chat(message, "tool_calls"))
        self.assertEqual(result.native_items, [expected])
        self.assertEqual(result.calls, [{"id": "c1", "name": "list_sources", "arguments": "{}"}])
        message["reasoning_details"][0]["data"]["signature"].append(3)
        self.assertEqual(result.native_items, [expected])

    def test_responses_native_continuation_is_preserved_and_copied(self):
        output = [{"type": "reasoning", "id": "rs1", "encrypted_content": "opaque",
                   "summary": [], "provider_metadata": {"signature": [1, 2]}},
                  {"type": "function_call", "call_id": "c1", "name": "list_sources",
                   "arguments": "{}", "status": "completed"}]
        expected = copy.deepcopy(output)
        result = parse_result("responses", {"status": "completed", "output": output})
        self.assertEqual(result.native_items, expected)
        self.assertEqual(result.calls[0]["id"], "c1")
        output[0]["provider_metadata"]["signature"].append(3)
        self.assertEqual(result.native_items, expected)

    def test_valid_refusals_and_nullable_chat_fields(self):
        result = parse_result("chat", self.chat({"content": None, "refusal": "declined", "tool_calls": None}))
        self.assertTrue(result.blocked)
        self.assertEqual(result.text, "declined")
        result = parse_result("responses", {"status": "completed", "incomplete_details": None, "output": [{
            "type": "message", "content": [{"type": "refusal", "refusal": "declined"}]}]})
        self.assertTrue(result.blocked)
        self.assertEqual(result.text, "declined")

    def test_valid_content_parts_and_incomplete_details(self):
        result = parse_result("chat", self.chat({"content": [{"type": "text", "text": "partial"}]}, "length"))
        self.assertEqual(result.text, "partial")
        self.assertTrue(result.incomplete)
        result = parse_result("responses", {"status": "incomplete", "output": [],
                                            "incomplete_details": {"reason": "max_output_tokens"}})
        self.assertEqual(result.finish, "incomplete/max_output_tokens")
        self.assertTrue(result.incomplete)


class ProviderModelsRegressionTests(unittest.TestCase):
    profile = {"protocol": "chat", "extra_headers": {}, "base_url": "https://fixture.invalid/v1", "timeout": 90}

    def models(self, payload):
        return Adapter(request_fn=lambda *args: payload).models(self.profile, "")

    def test_malformed_model_lists_raise_protocol_errors(self):
        for payload in (None, [], "", {}, {"data": None}, {"data": {}}, {"data": "model"},
                        {"data": [None]}, {"data": [{"id": []}]}, {"data": [{}]},
                        {"data": [{"id": ""}]}, {"data": [{"id": "   "}]}):
            with self.subTest(payload=payload), self.assertRaises(AppError) as error:
                self.models(payload)
            self.assertEqual(error.exception.code, "protocol")
            self.assertEqual(error.exception.status, 502)

    def test_valid_model_lists_and_empty_results(self):
        self.assertEqual(self.models({"data": [{"id": "fixture-chat", "metadata": {"unknown": []}},
                                               {"id": "fixture-responses"}]}),
                         ["fixture-chat", "fixture-responses"])
        self.assertEqual(self.models({"data": []}), [])

    def test_model_provider_error_is_not_an_empty_list(self):
        with self.assertRaises(AppError) as error:
            self.models({"error": {"message": "authorization failed"}})
        self.assertEqual(error.exception.code, "provider_error")


if __name__ == "__main__":
    unittest.main()
