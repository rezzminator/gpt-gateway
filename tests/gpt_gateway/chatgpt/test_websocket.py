"""The Responses WebSocket: the response.create message, the pool's pause, and real gateway exchanges over kept sockets."""
import json
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import Mock, patch

from gpt_gateway.capture import SENT_BODY
from gpt_gateway.chatgpt import stream, websocket
from gpt_gateway.chatgpt.auth import Credentials
from gpt_gateway.upstream import UpstreamError
from tests import fakes
from tests.gpt_gateway.chatgpt import test_errors as errors_tests
from tests.gpt_gateway.chatgpt import test_route as route_tests
from tests.gpt_gateway.chatgpt import test_turn as turn_tests

CALL = dict(role="assistant", content=[dict(type="tool_use", id="call_invented", name="lookup", input={"city": "Harbor"})])
RESULT = dict(role="user", content=[dict(type="tool_result", tool_use_id="call_invented", content="sunny")])
FULL = "full:none"  # the delta of a WebSocket exchange with no completed response to continue


class MessageTest(unittest.TestCase):
    def test_the_body_rides_verbatim_after_the_type_and_the_token_in_client_metadata(self):
        body = b'{"model":"m","input":[{"type":"message"}],"store":false}'
        self.assertEqual(websocket.message(body), b'{"type":"response.create","model":"m","input":[{"type":"message"}],"store":false}')
        framed = websocket.message(body, "ts-invented")
        self.assertTrue(framed.startswith(b'{"type":"response.create","model":"m",'))
        self.assertEqual(json.loads(framed)["client_metadata"], {"x-codex-turn-state": "ts-invented"})
        self.assertEqual(json.loads(websocket.message(b"{}", "t")), {"type": "response.create", "client_metadata": {"x-codex-turn-state": "t"}})
        self.assertEqual(websocket.message(b"{ }"), b'{"type":"response.create"}')
        for bad in (b"[]", b"{", b""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                websocket.message(bad)

    def test_turn_state_merges_metadata_without_duplicate_json_keys(self):
        body = b'{"model":"m","client_metadata":{"thread_id":"thread"}}'
        framed = websocket.message(body, "token")
        self.assertEqual(framed.count(b'"client_metadata"'), 1)
        self.assertEqual(json.loads(framed)['client_metadata'], {'thread_id':'thread','x-codex-turn-state':'token'})

    def test_a_socket_serves_one_lane_and_one_login(self):
        one, other = Credentials("token-a", "account-a"), Credentials("token-b", "account-a")
        self.assertEqual(websocket.socket_key("lane", one), websocket.socket_key("lane", Credentials("token-a", "account-a")))
        for changed in (websocket.socket_key("other", one), websocket.socket_key("lane", Credentials("token-a", "account-b")), websocket.socket_key("lane", other)):
            self.assertNotEqual(websocket.socket_key("lane", one), changed)
        self.assertNotIn("token-a", repr(websocket.socket_key("lane", one)))

    def test_unserved_statuses(self):
        self.assertEqual([s for s in (101, 200, 301, 400, 401, 403, 404, 405, 426, 429, 500) if websocket.unserved(s)],
                         [200, 301, 400, 404, 405, 426])



class PauseTest(unittest.TestCase):
    def test_invalid_compression_upgrade_closes_socket_and_releases_reservation(self):
        sock, upstream = Mock(), Mock()
        upstream.websocket.return_value = websocket.Upgrade(
            101, [("Sec-WebSocket-Extensions", "permessage-deflate; unknown")], socket=sock)
        sockets = websocket.Sockets(upstream, lambda kind, **fields: None)
        key = ("lane", "login")
        self.assertIsNone(sockets.checkout(key))
        with self.assertRaises(Exception) as raised:
            sockets.open(key, [])
        with self.subTest(check="protocol error"):
            self.assertIsInstance(raised.exception, UpstreamError)
        with self.subTest(check="socket closed"):
            sock.close.assert_called_once_with()
        with self.subTest(check="reservation released"):
            self.assertNotIn(key, sockets.busy)

    def test_five_transport_failures_in_a_row_pause_the_socket_for_http_and_a_success_resets_the_count(self):
        events = []
        sockets = websocket.Sockets(None, lambda kind, **fields: events.append((kind, fields)))
        with patch("gpt_gateway.clock.monotonic", return_value=1000.0):
            for _ in range(4):
                sockets.failed("reset")
            sockets.succeeded()
            for _ in range(4):
                sockets.failed("reset")
            self.assertTrue(sockets.usable())
            sockets.failed("reset by peer")
            self.assertFalse(sockets.usable())
        self.assertEqual(events, [("websocket_paused", {
            "seconds": 600, "reason": "5 transport failures in a row, the last reset by peer"})])
        with patch("gpt_gateway.clock.monotonic", return_value=1000.0 + websocket.PAUSE_SECONDS):
            self.assertTrue(sockets.usable())


class WebSocketRouteTest(unittest.TestCase):
    jwt = route_tests.RouteTest.jwt
    gateway = route_tests.RouteTest.gateway
    send = route_tests.RouteTest.send
    responses = route_tests.RouteTest.responses

    def setUp(self):
        route_tests.RouteTest.setUp(self)
        self.env["GPT_GATEWAY_CHATGPT_TRANSPORT"] = "websocket"

    def endings(self, rt):
        """(reused, stale, transport, delta) of each answered exchange's request row."""
        return [(r["reused"], r["stale"], r["transport"], r["delta"]) for r in fakes.gpt_rows(rt)]

    def close_reasons(self, rt):
        return [e["fields"]["reason"] for e in fakes.events(rt, "websocket_close")]

    def test_a_lane_rides_one_kept_socket_and_another_lane_its_own(self):
        rt, port = self.gateway()
        for _ in range(3):
            self.assertEqual(self.send(port)[0].status, 200)
        self.assertEqual(self.send(port, headers=dict(self.headers, **{"x-claude-code-agent-id": "agent-other"}))[0].status, 200)
        self.assertEqual(len(self.fake.upgrades), 2)
        self.assertEqual([x["method"] for x in self.responses()], ["WS"] * 4)
        self.assertEqual(self.endings(rt), [(0, 0, "ws", FULL), (1, 0, "ws", FULL), (1, 0, "ws", FULL), (0, 0, "ws", FULL)])
        for h in self.fake.upgrades:
            self.assertEqual(h["openai-beta"], "responses_websockets=2026-02-06")
            self.assertEqual({h["session-id"], h["thread-id"], h["x-client-request-id"]}, {h["session-id"]})
            self.assertEqual(h["x-openai-subagent"], "collab_spawn")
            self.assertEqual((h["authorization"], h["originator"]), ("Bearer " + self.token, "codex_cli_rs"))
            self.assertFalse({"x-api-key", "anthropic-version", "anthropic-beta"} & set(h))
        sent = sorted(Path(self.capture).rglob(SENT_BODY))
        self.assertEqual([b'{"type":"response.create",' + path.read_bytes()[1:] for path in sent],
                         [x["body"] for x in self.responses()])
        self.assertEqual((len(fakes.events(rt, "websocket_open")), fakes.events(rt, "websocket_close")), (2, []))

    def test_a_turn_state_token_from_response_metadata_rides_the_turns_next_messages(self):
        self.fake.issued = ["ts-ws"]
        rt, port = self.gateway()
        self.send(port)
        self.send(port, dict(self.body, messages=self.body["messages"] + [CALL, RESULT]))
        first, second = (json.loads(x["body"]) for x in self.responses())
        self.assertNotIn("x-codex-turn-state", first["client_metadata"])
        self.assertEqual(second["client_metadata"], dict(first["client_metadata"], **{"x-codex-turn-state": "ts-ws"}))
        self.assertNotIn("x-codex-turn-state", self.fake.upgrades[0])
        self.assertEqual([(r["turn_state"], r["stale"], r["transport"], r["delta"]) for r in fakes.gpt_rows(rt)],
                         [("issued", 0, "ws", FULL), ("sent", 0, "ws", FULL)])

    def test_a_kept_socket_that_dies_before_its_answer_or_while_idle_gives_way_silently(self):
        self.fake.vanish, self.fake.hangup = [False, True], [False, True]
        rt, port = self.gateway()
        self.assertEqual([self.send(port)[0].status for _ in range(3)], [200, 200, 200])
        self.assertEqual(len(self.fake.upgrades), 3)
        self.assertEqual([r["attempts"] for r in fakes.gpt_rows(rt)], [1, 1, 1])
        self.assertEqual(self.endings(rt), [(0, 0, "ws", FULL), (0, 1, "ws", FULL), (0, 0, "ws", FULL)])
        self.assertEqual(fakes.events(rt, "retry") + fakes.events(rt, "final_error"), [])
        self.assertIn("closed-while-idle", self.close_reasons(rt))

    def test_the_connection_limit_reopens_and_a_wrapped_refusal_answers_as_its_status(self):
        limit = {"error": {"code": "websocket_connection_limit_reached", "message": "limit reached"}}
        self.fake.script = [(200, fakes.responses_turn()), (400, limit), (200, fakes.responses_turn()),
                            (429, {"detail": "Rate limit exceeded"}, {"Retry-After": "3"}), (200, fakes.responses_turn())]
        rt, port = self.gateway()
        self.assertEqual(self.send(port)[0].status, 200)
        self.assertEqual(self.send(port)[0].status, 200)
        refused = self.send(port)[0]
        self.assertEqual((refused.status, refused.getheader("retry-after")), (429, "3"))
        self.assertEqual(self.send(port)[0].status, 200)
        self.assertEqual(len(self.fake.upgrades), 3)
        self.assertEqual(self.endings(rt), [(0, 0, "ws", FULL), (0, 1, "ws", FULL), (0, 0, "ws", FULL)])
        self.assertIn({"status": 429, "attempt": 1, "retry_after": 3}, [
            {k: e["fields"][k] for k in ("status", "attempt", "retry_after")} for e in fakes.events(rt, "final_error")])
        self.assertIn("abort", self.close_reasons(rt))

    def test_an_upgrade_the_backend_does_not_serve_pauses_the_socket_and_http_answers(self):
        self.fake.refuse = [426]
        rt, port = self.gateway()
        self.assertEqual([self.send(port)[0].status for _ in range(2)], [200, 200])
        self.assertEqual(len(self.fake.upgrades), 1)
        self.assertEqual([x["method"] for x in self.responses()], ["POST", "POST"])
        self.assertEqual([r["transport"] for r in fakes.gpt_rows(rt)], ["http"] * 2)
        self.assertEqual([e["fields"] for e in fakes.events(rt, "websocket_paused")],
                         [{"seconds": 3600, "reason": "the upgrade answered 426"}])

    def test_a_refused_upgrade_with_a_status_of_its_own_answers_as_that_status(self):
        self.fake.refuse = [503] * 5
        rt, port = self.gateway()
        with patch("gpt_gateway.chatgpt.errors.backoff", return_value=0):
            resp, data = self.send(port)
        self.assertEqual(resp.status, 503)
        self.assertEqual(len(self.fake.upgrades), 5)
        self.assertEqual(self.responses(), [])
        self.assertEqual([(e["fields"]["status"], e["fields"]["attempt"]) for e in fakes.events(rt, "final_error")],
                         [(503, 5)])

    def test_five_transport_failures_pause_the_socket_and_the_next_request_goes_over_http(self):
        self.fake.vanish = [True] * 5
        rt, port = self.gateway()
        with patch("gpt_gateway.chatgpt.errors.backoff", return_value=0):
            failed = self.send(port)[0]
            served = self.send(port)[0]
        self.assertEqual((failed.status, served.status), (502, 200))
        self.assertEqual([x["method"] for x in self.responses()], ["WS"] * 5 + ["POST"])
        self.assertEqual([r["transport"] for r in fakes.gpt_rows(rt)], ["http"])
        self.assertEqual([(e["fields"]["seconds"], e["fields"]["reason"].startswith("5 transport failures in a row"))
                          for e in fakes.events(rt, "websocket_paused")], [(600, True)])

    def test_a_hang_up_after_output_counts_one_failure_and_a_completed_response_resets_the_count(self):
        partial = fakes.responses_event("response.created") + fakes.responses_event(
            "response.output_text.delta", output_index=1, delta="partial")
        self.fake.script = [(200, fakes.Cut(partial))]
        rt, port = self.gateway()
        resp, data = self.send(port)
        self.assertEqual(resp.status, 200)
        self.assertIn(b"event: error", data)
        self.assertEqual(rt.chatgpt.client.sockets.failures, 1)
        self.assertEqual(self.send(port)[0].status, 200)
        self.assertEqual(rt.chatgpt.client.sockets.failures, 0)
        self.assertEqual(len(self.fake.upgrades), 2)
        self.assertIn("ended-early", self.close_reasons(rt))

    def concurrent(self, rt, port, first, second, hold, answered=False):
        """Send `first`, then `second` once the backend stops `first` at `hold`; release it once `second` waits for
        the lane (`answered`: once `second` has its answer). Both statuses, and each timeout the lane was waited on."""
        statuses, waits, parked = {}, [], threading.Event()
        returned = rt.chatgpt.client.sockets.returned
        wait = returned.wait

        def waiting(timeout=None):
            waits.append(timeout)
            if not answered:
                parked.set()
            return wait(timeout)

        def send(name, body):
            try:
                statuses[name] = self.send(port, body)[0].status
            finally:
                if name == "second":
                    parked.set()
        with patch.object(returned, "wait", side_effect=waiting):
            threads = [threading.Thread(target=send, args=pair) for pair in (("first", first), ("second", second))]
            threads[0].start()
            hold.entered.wait()
            threads[1].start()
            parked.wait()
            hold.release.set()
            for thread in threads:
                thread.join()
        return statuses, waits

    def test_an_activity_summary_fork_waits_for_its_lanes_busy_socket_and_rides_its_cache(self):
        # Claude Code sends the fork while the agent's request still runs; a second socket lands on another backend
        # server, whose cache holds only the lane's opening prefix.
        hold = fakes.Hold(self)
        self.fake.stall = [hold]
        rt, port = self.gateway()
        agent = dict(self.body, messages=turn_tests.START + [turn_tests.CALL, turn_tests.RESULT])
        fork = dict(self.body, messages=turn_tests.START + [turn_tests.CALL, turn_tests.FORK])
        self.assertEqual(self.concurrent(rt, port, agent, fork, hold)[0], {"first": 200, "second": 200})
        self.assertEqual(len(self.fake.upgrades), 1)
        self.assertEqual(sorted(self.endings(rt)), [(0, 0, "ws", FULL), (1, 0, "ws", FULL)])  # the waiter can end first

    def test_an_agent_request_waits_for_the_fork_holding_its_lanes_socket(self):
        # The agent's next request can arrive while the fork still holds the socket; a second socket would read the
        # lane's whole prefix uncached and stay in the pool serving later requests from a stale one.
        hold = fakes.Hold(self)
        self.fake.stall = [hold]
        rt, port = self.gateway()
        agent = dict(self.body, messages=turn_tests.START + [turn_tests.CALL, turn_tests.RESULT])
        fork = dict(self.body, messages=turn_tests.START + [turn_tests.CALL, turn_tests.FORK])
        self.assertEqual(self.concurrent(rt, port, fork, agent, hold)[0], {"first": 200, "second": 200})
        self.assertEqual(len(self.fake.upgrades), 1)
        self.assertEqual(sorted(self.endings(rt)), [(0, 0, "ws", FULL), (1, 0, "ws", FULL)])  # the waiter can end first

    def test_a_request_arriving_while_its_lanes_first_socket_opens_waits_for_it(self):
        # Until the upgrade answers, the opening socket is neither idle nor busy; a fork arriving then must still wait.
        hold = fakes.Hold(self)
        self.fake.slow_upgrade = [hold]
        rt, port = self.gateway()
        agent = dict(self.body, messages=turn_tests.START + [turn_tests.CALL, turn_tests.RESULT])
        fork = dict(self.body, messages=turn_tests.START + [turn_tests.CALL, turn_tests.FORK])
        self.assertEqual(self.concurrent(rt, port, agent, fork, hold)[0], {"first": 200, "second": 200})
        self.assertEqual(len(self.fake.upgrades), 1)
        self.assertEqual(len(fakes.events(rt, "websocket_open")), 1)
        self.assertNotIn("lane-spare", self.close_reasons(rt))

    def test_a_fork_waits_out_a_generation_longer_than_the_lane_wait(self):
        # The agent's request can generate for minutes; the fork only labels its last action, so it waits it out.
        hold = fakes.Hold(self)
        self.fake.stall = [hold]
        rt, port = self.gateway()
        agent = dict(self.body, messages=turn_tests.START + [turn_tests.CALL, turn_tests.RESULT])
        fork = dict(self.body, messages=turn_tests.START + [turn_tests.CALL, turn_tests.FORK])
        with patch("gpt_gateway.chatgpt.websocket.LANE_WAIT_SECONDS", 0.1):
            statuses, waits = self.concurrent(rt, port, agent, fork, hold)
        self.assertEqual(statuses, {"first": 200, "second": 200})
        self.assertGreater(waits[0], 60, "the fork waited no longer than the lane wait")
        self.assertEqual(len(self.fake.upgrades), 1)
        self.assertEqual((fakes.events(rt, "lane_wait"), len(fakes.events(rt, "websocket_open"))), ([], 1))

    def test_a_wait_that_runs_out_opens_another_socket_and_the_lane_keeps_the_one_back_last(self):
        hold = fakes.Hold(self)
        self.fake.stall = [hold]
        rt, port = self.gateway()
        agent = dict(self.body, messages=turn_tests.START + [turn_tests.CALL, turn_tests.RESULT])
        with patch("gpt_gateway.chatgpt.websocket.LANE_WAIT_SECONDS", 0.1):
            self.assertEqual(self.concurrent(rt, port, agent, agent, hold, answered=True)[0],
                             {"first": 200, "second": 200})
        self.assertEqual(len(self.fake.upgrades), 2)
        hold = fakes.Hold(self)
        self.fake.stall = [hold]
        self.assertEqual(self.concurrent(rt, port, agent, agent, hold)[0], {"first": 200, "second": 200})
        self.assertEqual(len(self.fake.upgrades), 2)
        self.assertEqual([e["fields"]["wait_s"] for e in fakes.events(rt, "lane_wait")], [0.1])
        self.assertEqual(self.close_reasons(rt).count("lane-spare"), 1)

    def test_a_request_extending_its_sockets_last_response_sends_only_its_new_items_after_its_id(self):
        self.fake.script = [(200, fakes.responses_turn(True, response_id="resp_one")), (200, fakes.responses_turn())]
        rt, port = self.gateway()
        resp, data = self.send(port)
        self.assertEqual(resp.status, 200)
        self.body["messages"] += [dict(role="assistant", content=stream.accumulate(data)["content"]), RESULT]
        self.assertEqual(self.send(port)[0].status, 200)
        first, second = (json.loads(x["body"]) for x in self.responses())
        self.assertNotIn("previous_response_id", first)
        self.assertEqual(second.pop("previous_response_id", None), "resp_one")
        self.assertEqual(second.pop("input"), [{"type": "function_call_output", "call_id": "call_invented", "output": "sunny"}])
        first.pop("input")
        self.assertEqual(second, first)
        self.assertEqual(len(self.fake.upgrades), 1)
        n = len(json.loads(Path(sorted(Path(self.capture).rglob(SENT_BODY))[1]).read_bytes())["input"])
        self.assertEqual(self.endings(rt), [(0, 0, "ws", FULL), (1, 0, "ws", "1/%d" % n)])

    def test_contradictory_completion_output_cannot_prove_a_continuation(self):
        events = [json.loads(text) for text in fakes.sse_data(fakes.responses_turn(True, response_id='resp_one'))]
        events[-1]['response']['output'] = []  # Item.done delivered calls, but completion contradicts them.
        script = b''.join(fakes.responses_event(event.pop('type'), **event) for event in events)
        self.fake.script = [(200, script), (200, fakes.responses_turn())]
        rt, port = self.gateway()
        resp, data = self.send(port)
        self.assertEqual(resp.status, 200)
        self.body['messages'] += [dict(role='assistant', content=stream.accumulate(data)['content']), RESULT]
        self.assertEqual(self.send(port)[0].status, 200)
        second = json.loads(self.responses()[1]['body'])
        self.assertNotIn('previous_response_id', second)
        self.assertEqual(self.endings(rt)[-1][-1], FULL)

    def test_a_continuation_the_backend_no_longer_holds_goes_again_whole_on_a_fresh_socket(self):
        gone = {"error": {"code": "previous_response_not_found", "message": "Previous response not found."}}
        self.fake.script = [(200, fakes.responses_turn(True, response_id="resp_one")), (400, gone),
                            (200, fakes.responses_turn())]
        rt, port = self.gateway()
        resp, data = self.send(port)
        self.body["messages"] += [dict(role="assistant", content=stream.accumulate(data)["content"]), RESULT]
        self.assertEqual(self.send(port)[0].status, 200)
        first, refused, whole = (json.loads(x["body"]) for x in self.responses())
        self.assertEqual((refused.get("previous_response_id"), len(refused["input"])), ("resp_one", 1))
        self.assertNotIn("previous_response_id", whole)
        self.assertEqual(whole["input"][:len(first["input"])], first["input"])
        self.assertEqual(len(whole["input"]), len(first["input"]) + 3)
        self.assertEqual(len(self.fake.upgrades), 2)
        self.assertEqual(self.endings(rt), [(0, 0, "ws", FULL), (0, 1, "ws", FULL)])
        self.assertEqual(fakes.events(rt, "retry") + fakes.events(rt, "final_error"), [])

    # The route's error, retry and refresh behaviour, over the WebSocket.
    test_refresh_once_and_oauth_identity = route_tests.RouteTest.test_refresh_once_and_oauth_identity
    test_usage_limit_and_precommit_context_error = route_tests.RouteTest.test_usage_limit_and_precommit_context_error
    test_nonstream_and_login_failure = route_tests.RouteTest.test_nonstream_and_login_failure
    test_committed_failure_streaming_and_nonstream = route_tests.RouteRetryTest.test_committed_failure_streaming_and_nonstream
    test_an_empty_completion_ends_the_turn_with_no_content = route_tests.RouteRetryTest.test_an_empty_completion_ends_the_turn_with_no_content
    test_server_retry_advice_paces_the_retry_and_reaches_claude_code = (
        errors_tests.ErrorsRouteTest.test_server_retry_advice_paces_the_retry_and_reaches_claude_code)


if __name__ == "__main__":
    unittest.main()
