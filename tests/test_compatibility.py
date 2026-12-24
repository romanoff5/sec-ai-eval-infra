"""Offline contract tests. Mock transport; no network, AWS or Claude CLI."""
import io
import json
import time
import unittest
from unittest.mock import Mock, patch

from api_contract import identity, message, streamed_message, token_count, tools_content
from compatibility_check import check_count, check_multiple, check_overflow, check_tool, run
from local_api import ContractError, LocalAPI

SHA = "a" * 64
CTX = 32768
ALIAS = f"local-{SHA}-c{CTX}"


def envelope(blocks, reason="end_turn"):
    return {"id": "msg_fixture", "type": "message", "role": "assistant", "model": ALIAS,
            "content": blocks, "stop_reason": reason, "usage": {"input_tokens": 10, "output_tokens": 4}}


def text(value="READY"):
    return {"type": "text", "text": value}


def tool(name="echo_marker", value="SYNTHETIC_27", ident="tool_1"):
    return {"type": "tool_use", "name": name, "id": ident, "input": {"value": value}}


def events(block_type="text"):
    start = envelope([])
    start["stop_reason"] = None
    if block_type == "text":
        block = text("")
        delta = {"type": "text_delta", "text": "READY"}
        reason = "end_turn"
    else:
        block = tool()
        block["input"] = {}
        delta = {"type": "input_json_delta", "partial_json": '{"value":"SYNTHETIC_27"}'}
        reason = "tool_use"
    return [
        {"type": "message_start", "message": start},
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 4}},
        {"type": "message_stop"},
    ]


def fake_api():
    api = Mock()
    api.get.side_effect = lambda path: {
        "/health": {"status": "ok"},
        "/v1/models": {"data": [{"id": ALIAS}]},
        "/props": {"model_path": f"/models/{SHA}.gguf", "total_slots": 1,
                   "default_generation_settings": {"n_ctx": CTX}}
    }[path]
    return api


class ContractTests(unittest.TestCase):
    def test_identity_matches(self):
        self.assertEqual(identity(fake_api(), SHA, CTX), ALIAS)

    def test_split_model_path(self):
        def props(path):
            return [{"status": "ok"}, {"data": [{"id": ALIAS}]},
                    {"model_path": path, "total_slots": 1, "default_generation_settings": {"n_ctx": CTX}}]
        api = fake_api()
        api.get.side_effect = props(f"/models/{SHA}-00001-of-00003.gguf")
        self.assertEqual(identity(api, SHA, CTX), ALIAS)
        for bad in (f"/models/{SHA}-00002-of-00003.gguf", f"/models/{SHA}-00001-of-00001.gguf",
                    f"/models/{SHA}-00001-of-00017.gguf", f"/models/{'b' * 64}-00001-of-00003.gguf", None):
            with self.subTest(bad=bad):
                api.get.side_effect = props(bad)
                with self.assertRaises(ContractError):
                    identity(api, SHA, CTX)

    def test_wrong_hash(self):
        with self.assertRaises(ContractError):
            identity(fake_api(), "b" * 64, CTX)

    def test_wrong_props_context_or_path(self):
        for props in ({"model_path": "/models/wrong.gguf", "total_slots": 1,
                       "default_generation_settings": {"n_ctx": CTX}},
                      {"model_path": f"/models/{SHA}.gguf", "total_slots": 1,
                       "default_generation_settings": {"n_ctx": 4096}}):
            api = fake_api()
            api.get.side_effect = [{"status": "ok"}, {"data": [{"id": ALIAS}]}, props]
            with self.assertRaises(ContractError):
                identity(api, SHA, CTX)

    def test_bad_token_count(self):
        for val in (0, -1, True, "10", None):
            with self.subTest(val=val), self.assertRaises(ContractError):
                token_count({"input_tokens": val})

    def test_count_increasing(self):
        api = Mock()
        api.post.side_effect = [{"input_tokens": 5}, {"input_tokens": 100}]
        check_count(api, ALIAS)
        api.post.side_effect = [{"input_tokens": 5}, {"input_tokens": 5}]
        with self.assertRaises(ContractError):
            check_count(api, ALIAS)

    def test_message_wrong_model(self):
        msg = envelope([text()])
        msg["model"] = "other"
        with self.assertRaises(ContractError):
            message(msg, ALIAS)

    def test_duplicate_tool_ids(self):
        with self.assertRaises(ContractError):
            message(envelope([tool(), tool()], "tool_use"), ALIAS)

    def test_stream_text(self):
        self.assertEqual(streamed_message(events(), ALIAS)["content"], [text()])

    def test_stream_tool_json(self):
        self.assertEqual(tools_content(streamed_message(events("tool"), ALIAS)), [tool()])

    def test_stream_overlapping_blocks(self):
        # The order llama-server b13681 sends: the tool block starts before the text block stops.
        first, second = events(), events("tool")
        shifted = [dict(e, index=1) for e in second[1:-3]]
        items = first[:-3] + shifted + [e for e in first if e["type"] == "content_block_stop"]
        items += [dict(e, index=1) for e in second if e["type"] == "content_block_stop"] + second[-2:]
        with self.assertRaisesRegex(ContractError, "invalid block start"):
            streamed_message(items, ALIAS)
        self.assertEqual(streamed_message(items, ALIAS, overlapping=True)["content"], [text(), tool()])

    def test_stream_rejects_truncation(self):
        with self.assertRaises(ContractError):
            streamed_message(events()[:-1], ALIAS)

    def test_stream_rejects_delta_after_stop(self):
        items = events()
        items.insert(4, items[2])
        with self.assertRaises(ContractError):
            streamed_message(items, ALIAS)

    def test_stream_rejects_bad_tool_json(self):
        items = events("tool")
        items[2]["delta"]["partial_json"] = "{"
        with self.assertRaises(ContractError):
            streamed_message(items, ALIAS)

    def test_tool_result_fixture(self):
        api = Mock()
        api.post.side_effect = [envelope([tool()], "tool_use"), envelope([text("FIXTURE_RESULT_731")])]
        check_tool(api, ALIAS)
        followup = api.post.call_args.args[1]
        result = followup["messages"][-1]["content"][0]
        self.assertEqual(result["tool_use_id"], "tool_1")
        self.assertEqual(result["content"], "FIXTURE_RESULT_731")

    def test_multiple_tool_contract(self):
        api = Mock()
        api.post.return_value = envelope([tool("left_marker", "LEFT", "1"), tool("right_marker", "RIGHT", "2")], "tool_use")
        check_multiple(api, ALIAS)
        self.assertEqual(api.post.call_count, 1)
        # One call per reply is accepted, and the follow-up carries the first result.
        left, right = tool("left_marker", "LEFT", "1"), tool("right_marker", "RIGHT", "2")
        api.post = Mock(side_effect=[envelope([left], "tool_use"), envelope([right], "tool_use")])
        check_multiple(api, ALIAS)
        sent = api.post.call_args.args[1]
        self.assertEqual(sent["messages"][-1]["content"][0]["tool_use_id"], left["id"])
        self.assertNotIn("tool_choice", sent)
        for replies in ([[left, tool("left_marker", "LEFT", "3")]],            # the same call twice
                        [[left], [tool("left_marker", "LEFT", "3")]],          # repeated in the next reply
                        [[left], [right, tool("right_marker", "RIGHT", "3")]],  # duplicated second call
                        [[left], [tool("right_marker", "WRONG", "2")]],
                        [[left, right, tool("left_marker", "LEFT", "3"), tool("right_marker", "RIGHT", "4")]]):
            api.post = Mock(side_effect=[envelope(blocks, "tool_use") for blocks in replies])
            with self.assertRaises(ContractError):
                check_multiple(api, ALIAS)
        api.post = Mock(return_value=envelope([tool("left_marker", "LEFT", "1")], "tool_use"))
        with self.assertRaises(ContractError):
            check_multiple(api, ALIAS)

    def test_overflow_explicit_error(self):
        api = Mock()
        api.post.return_value = {"input_tokens": CTX + 1}
        api.request.return_value = (400, {"error": {"message": "context length exceeded"}})
        check_overflow(api, ALIAS, CTX)
        api.request.return_value = (200, {})
        with self.assertRaises(ContractError):
            check_overflow(api, ALIAS, CTX)

    def test_runner_identity_failure_no_generation(self):
        api = fake_api()
        self.assertEqual(run(api, "b" * 64, CTX)["status"], "FAIL")
        api.post.assert_not_called()

    def test_runner_identity_only(self):
        api = fake_api()
        report = run(api, SHA, CTX, identity_only=True)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["coverage"], "identity-only")
        api.post.assert_not_called()

    def test_runner_full_pass(self):
        api = fake_api()
        api.post.side_effect = [
            {"input_tokens": 10}, {"input_tokens": 200}, envelope([text()]), events(),
            envelope([tool()], "tool_use"), envelope([text("FIXTURE_RESULT_731")]),
            events("tool"), envelope([text("FIXTURE_RESULT_731")]),
            envelope([tool("left_marker", "LEFT", "1"), tool("right_marker", "RIGHT", "2")], "tool_use")
        ]
        report = run(api, SHA, CTX)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(len(report["checks"]), 7)

    def test_runner_stops_on_contract_failure(self):
        api = fake_api()
        api.post.side_effect = [{"input_tokens": 9}, {"input_tokens": 1}]
        report = run(api, SHA, CTX)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(len(report["checks"]), 2)
        self.assertEqual(api.post.call_count, 2)


class TransportTests(unittest.TestCase):
    @patch("local_api.http.client.HTTPConnection")
    def test_fixed_loopback_no_redirect(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 302
        with self.assertRaises(ContractError):
            LocalAPI().get("/health")
        connection.assert_called_once_with("127.0.0.1", 8080, timeout=120)
        connection.return_value.request.assert_called_once()
        connection.return_value.close.assert_called_once()

    @patch("local_api.http.client.HTTPConnection")
    def test_configurable_port_stays_on_loopback(self, connection):
        connection.return_value.getresponse.return_value.status = 503
        with self.assertRaises(ContractError):
            LocalAPI(port=18080).get("/health")
        connection.assert_called_once_with("127.0.0.1", 18080, timeout=120)

    @patch("local_api.http.client.HTTPConnection")
    def test_invalid_port_rejected(self, connection):
        for port in (0, 80, 65536, "8080", True):
            with self.subTest(port=port), self.assertRaises(ContractError):
                LocalAPI(port=port)
        connection.assert_not_called()

    @patch("local_api.http.client.HTTPConnection")
    def test_path_allowlist(self, connection):
        with self.assertRaises(ContractError):
            LocalAPI().get("https://example.invalid")
        connection.assert_not_called()

    def test_sse_parser(self):
        wire = "".join(f'event: {e["type"]}\ndata: {json.dumps(e)}\n\n' for e in events()).encode()
        parsed = LocalAPI().read_events(io.BytesIO(wire), time.monotonic())
        self.assertEqual(streamed_message(parsed, ALIAS)["content"], [text()])

    def test_sse_parser_rejects_incomplete(self):
        with self.assertRaises(ContractError):
            LocalAPI().read_events(io.BytesIO(b"event: ping\ndata: {\"type\":\"ping\"}\n\n"), time.monotonic())


if __name__ == "__main__":
    unittest.main()
