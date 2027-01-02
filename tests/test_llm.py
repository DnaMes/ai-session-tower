from __future__ import annotations

import io
import json
import subprocess
import sys
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from session_tower import config, llm  # noqa: E402

KEY_ENV = "ST_TEST_LLM_KEY"
SECRET = "sk-test-secret-value"


class FakeResponse:
    def __init__(self, payload):
        self.body = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        return self.body if size < 0 else self.body[:size]


class FakeOpener:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append((request, timeout))
        if self.error:
            raise self.error
        return FakeResponse(self.payload)


CHOICE = {"choices": [{"message": {"content": "hello"}}]}


class LLMTests(unittest.TestCase):
    def patch(self, **values):
        for name, value in values.items():
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_openai_request_shape_and_key_header_only_from_env(self):
        self.patch(LLM_KEY_ENV=KEY_ENV, LLM_MODEL="m-default")
        opener = FakeOpener(CHOICE)
        with mock.patch.dict("os.environ", {KEY_ENV: SECRET}):
            llm.complete("prompt", spec="openai:http://127.0.0.1:8080/v1/", opener=opener)
        request, timeout = opener.requests[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:8080/v1/chat/completions")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {SECRET}")
        self.assertEqual(timeout, 120)
        body = json.loads(request.data)
        self.assertEqual(body["model"], "m-default")
        self.assertEqual(body["temperature"], 0)
        self.assertEqual(body["max_tokens"], 1500)
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertEqual(body["messages"][1]["content"], "prompt")
        self.assertNotIn(SECRET, request.data.decode())

    def test_no_key_env_sends_no_authorization(self):
        self.patch(LLM_KEY_ENV=None)
        opener = FakeOpener(CHOICE)
        with mock.patch.dict("os.environ", {KEY_ENV: SECRET}):
            llm.complete("p", spec="openai:http://localhost:1/v1", opener=opener)
        self.assertIsNone(opener.requests[0][0].get_header("Authorization"))

    def test_missing_key_value_raises_without_leaking(self):
        self.patch(LLM_KEY_ENV=KEY_ENV)
        opener = FakeOpener(CHOICE)
        with mock.patch.dict("os.environ", {}, clear=False) as env:
            env.pop(KEY_ENV, None)
            with self.assertRaises(llm.LLMError):
                llm.complete("p", spec="openai:http://localhost:1/v1", opener=opener)
        self.assertEqual(opener.requests, [])

    def test_model_argument_overrides_config(self):
        self.patch(LLM_KEY_ENV=None, LLM_MODEL="m-default")
        opener = FakeOpener(CHOICE)
        llm.complete("p", spec="openai:http://localhost:1", model="m-x", opener=opener)
        self.assertEqual(json.loads(opener.requests[0][0].data)["model"], "m-x")

    def test_extra_is_merged_into_body_and_wins_except_protected_keys(self):
        extra = {
            "provider": {"data_collection": "deny"},
            "models": ["a", "b"],
            "model": "m-extra",
            "temperature": 0.5,
            "messages": [],
            "stream": True,
            "max_tokens": 1,
        }
        self.patch(LLM_KEY_ENV=None, LLM_MODEL="m-default", LLM_EXTRA=extra)
        opener = FakeOpener(CHOICE)
        llm.complete("prompt", spec="openai:http://localhost:1", opener=opener)
        body = json.loads(opener.requests[0][0].data)
        self.assertEqual(body["provider"], {"data_collection": "deny"})
        self.assertEqual(body["models"], ["a", "b"])
        self.assertEqual(body["model"], "m-extra")
        self.assertEqual(body["temperature"], 0.5)
        self.assertEqual(body["max_tokens"], 1500)
        self.assertNotIn("stream", body)
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertEqual(body["messages"][1]["content"], "prompt")

    def test_unset_extra_leaves_body_unchanged(self):
        self.patch(LLM_KEY_ENV=None, LLM_MODEL="m", LLM_EXTRA=None, LLM_EXTRA_INVALID=False)
        opener = FakeOpener(CHOICE)
        llm.complete("p", spec="openai:http://localhost:1", opener=opener)
        body = json.loads(opener.requests[0][0].data)
        self.assertEqual(set(body), {"model", "messages", "temperature", "max_tokens"})

    def test_invalid_extra_raises_unavailable_and_sends_nothing(self):
        self.patch(LLM_KEY_ENV=None, LLM_EXTRA=None, LLM_EXTRA_INVALID=True)
        opener = FakeOpener(CHOICE)
        with self.assertRaises(llm.LLMUnavailable) as ctx:
            llm.complete("p", spec="openai:http://localhost:1", opener=opener)
        self.assertEqual(str(ctx.exception), "SESSION_TOWER_LLM_EXTRA is not a JSON object")
        self.assertEqual(opener.requests, [])

    def test_extra_is_ignored_by_command_backend(self):
        self.patch(LLM_EXTRA=None, LLM_EXTRA_INVALID=True)
        runner = mock.Mock(return_value=mock.Mock(returncode=0, stdout="ok"))
        self.assertEqual(llm.complete("p", spec="command:echo", runner=runner), "ok")

    def test_config_parses_extra_env(self):
        cases = {
            '{"a": 1}': ({"a": 1}, False),
            "not json": (None, True),
            "[1]": (None, True),
            "": (None, False),
        }
        for raw, expected in cases.items():
            with mock.patch.dict("os.environ", {"X_EXTRA": raw}):
                self.assertEqual(config._json_object_env("X_EXTRA"), expected, raw)
        self.assertEqual(config._json_object_env("X_UNSET_EXTRA"), (None, False))

    def test_openai_parses_choice(self):
        self.patch(LLM_KEY_ENV=None)
        out = llm.complete("p", spec="openai:http://[::1]:1/v1", opener=FakeOpener(CHOICE))
        self.assertEqual(out, "hello")

    def test_openai_malformed_response_raises_llmerror(self):
        self.patch(LLM_KEY_ENV=None)
        for payload in ({}, {"choices": []}, {"choices": [{"message": {}}]}, []):
            with self.assertRaises(llm.LLMError):
                llm.complete("p", spec="openai:http://localhost:1", opener=FakeOpener(payload))

    def test_remote_url_refused_without_allow(self):
        self.patch(LLM_ALLOW_REMOTE=False, LLM_KEY_ENV=None)
        opener = FakeOpener(CHOICE)
        with self.assertRaises(llm.LLMError):
            llm.complete("p", spec="openai:https://api.example.com/v1", opener=opener)
        self.assertEqual(opener.requests, [])

    def test_remote_url_allowed_with_flag(self):
        self.patch(LLM_ALLOW_REMOTE=True, LLM_KEY_ENV=None)
        opener = FakeOpener(CHOICE)
        out = llm.complete("p", spec="openai:https://api.example.com/v1", opener=opener)
        self.assertEqual(out, "hello")
        self.assertEqual(len(opener.requests), 1)

    def test_loopback_allowed(self):
        self.patch(LLM_ALLOW_REMOTE=False)
        for spec in (
            "openai:http://127.0.0.1:8080/v1",
            "openai:http://localhost/v1",
            "openai:http://[::1]:11434/v1",
            "command:echo hi",
        ):
            self.assertTrue(llm.is_local(spec), spec)
        for spec in (
            "openai:https://api.openai.com/v1",
            "openai:http://127.0.0.1.evil.com/v1",
            "openai:http://evil.com\t@localhost/v1",
            "openai:http://evil.com\\@localhost/v1",
            "openai:http://user@localhost/v1",
        ):
            self.assertFalse(llm.is_local(spec), spec)

    def test_command_backend_pipes_stdin(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, stdout="answer\n", stderr="")

        out = llm.complete("the prompt", spec="command:claude -p 'a b'", runner=runner)
        self.assertEqual(out, "answer\n")
        argv, kwargs = calls[0]
        self.assertEqual(argv, ["claude", "-p", "a b"])
        self.assertEqual(kwargs["input"], "the prompt")
        self.assertEqual(kwargs["timeout"], 120)
        self.assertNotIn("shell", kwargs)

    def test_command_nonzero_exit_raises(self):
        def runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 3, stdout="", stderr="boom")

        with self.assertRaises(llm.LLMError):
            llm.complete("p", spec="command:false", runner=runner)

    def test_command_timeout_and_missing_binary_raise(self):
        for error in (subprocess.TimeoutExpired("x", 1), FileNotFoundError("x")):

            def runner(argv, error=error, **kwargs):
                raise error

            with self.assertRaises(llm.LLMError):
                llm.complete("p", spec="command:x", runner=runner)

    def test_command_empty_argv_raises(self):
        with self.assertRaises(llm.LLMError):
            llm.complete("p", spec="command:  ", runner=mock.Mock())

    def test_no_backend_raises(self):
        self.patch(LLM=None)
        with self.assertRaisesRegex(llm.LLMError, "no LLM backend configured"):
            llm.complete("p")

    def test_unknown_scheme_raises(self):
        with self.assertRaises(llm.LLMError):
            llm.complete("p", spec="ftp:whatever")

    def test_http_error_raises_llmerror(self):
        self.patch(LLM_KEY_ENV=None)
        http = urllib.error.HTTPError("http://x", 500, "boom", {}, io.BytesIO(b"x"))
        for error in (http, urllib.error.URLError("down"), TimeoutError("slow")):
            with self.assertRaises(llm.LLMError):
                llm.complete("p", spec="openai:http://localhost:1", opener=FakeOpener(error=error))

    def test_daily_max_falls_back_on_bad_value(self):
        import importlib

        with mock.patch.dict("os.environ", {"SESSION_TOWER_LLM_DAILY_MAX": "abc"}):
            importlib.reload(config)
            self.assertEqual(config.LLM_DAILY_MAX, 200)
        importlib.reload(config)

    def test_unavailable_only_for_missing_or_unreachable_backend(self):
        self.patch(LLM_KEY_ENV=None, LLM=None, LLM_ALLOW_REMOTE=False)
        for kwargs in (
            dict(spec=None),
            dict(spec="ftp:x"),
            dict(spec="command:  "),
            dict(spec="openai:https://api.example.com/v1"),
            dict(spec="command:x", runner=mock.Mock(side_effect=FileNotFoundError("x"))),
            dict(
                spec="openai:http://localhost:1",
                opener=FakeOpener(error=urllib.error.URLError("down")),
            ),
            dict(
                spec="openai:http://localhost:1", opener=FakeOpener(error=ConnectionRefusedError())
            ),
        ):
            with self.assertRaises(llm.LLMUnavailable, msg=kwargs):
                llm.complete("p", **kwargs)
        http = urllib.error.HTTPError("http://x", 503, "boom", {}, io.BytesIO(b"x"))
        for error in (http, TimeoutError("slow")):
            with self.assertRaises(llm.LLMError) as caught:
                llm.complete("p", spec="openai:http://localhost:1", opener=FakeOpener(error=error))
            self.assertNotIsInstance(caught.exception, llm.LLMUnavailable)

        def exited(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")

        with self.assertRaises(llm.LLMError) as caught:
            llm.complete("p", spec="command:x", runner=exited)
        self.assertNotIsInstance(caught.exception, llm.LLMUnavailable)

    def test_remote_endpoint_needs_https(self):
        self.patch(LLM_KEY_ENV=None, LLM=None, LLM_ALLOW_REMOTE=True)
        opener = FakeOpener(CHOICE)
        with self.assertRaisesRegex(llm.LLMUnavailable, "https"):
            llm.complete("p", spec="openai:http://api.example.com/v1", opener=opener)
        self.assertTrue(llm.complete("p", spec="openai:https://api.example.com/v1", opener=opener))

    def test_rate_limit_and_replies_without_an_answer_are_named(self):
        self.patch(LLM_KEY_ENV=None, LLM=None)
        spec = "openai:http://localhost:1"
        http = urllib.error.HTTPError("http://x", 429, "slow down", {}, io.BytesIO(b"x"))
        with self.assertRaises(llm.LLMBusy):
            llm.complete("p", spec=spec, opener=FakeOpener(error=http))
        reply = dict(base_resp=dict(status_code=1026, status_msg="private prompt text"))
        with self.assertRaises(llm.LLMError) as caught:
            llm.complete("p", spec=spec, opener=FakeOpener(reply))
        self.assertIn("code 1026", str(caught.exception))
        self.assertNotIn("private", str(caught.exception))

    def test_command_decodes_with_replace_and_caps_output(self):
        seen = {}

        def runner(argv, **kwargs):
            seen.update(kwargs)
            return subprocess.CompletedProcess(
                argv, 0, stdout="x" * (llm.MAX_RESPONSE + 1), stderr=""
            )

        with self.assertRaises(llm.LLMError):
            llm.complete("p", spec="command:x", runner=runner)
        self.assertEqual(seen["errors"], "replace")
        real = llm.complete(
            "p",
            spec="command:"
            + sys.executable
            + " -c 'import sys; sys.stdout.buffer.write(b\"a\\xffb\")'",
        )
        self.assertEqual(real, "a\ufffdb")

    def test_openai_reply_over_cap_raises(self):
        self.patch(LLM_KEY_ENV=None)
        big = {"choices": [{"message": {"content": "x" * (llm.MAX_RESPONSE + 1)}}]}
        with self.assertRaises(llm.LLMError):
            llm.complete("p", spec="openai:http://localhost:1", opener=FakeOpener(big))


class LoopbackServerTests(unittest.TestCase):
    """The default opener against a real loopback server."""

    def serve(self):
        hits = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append((self.path, self.headers.get("Authorization")))
                self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.startswith("/redirect"):
                    self.send_response(307)
                    self.send_header("Location", "/v1/elsewhere")
                    self.end_headers()
                    return
                body = json.dumps(CHOICE).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"openai:http://127.0.0.1:{server.server_port}", hits

    def setUp(self):
        for name, value in (("LLM_KEY_ENV", KEY_ENV), ("LLM_ALLOW_REMOTE", False)):
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(
            "os.environ",
            {
                KEY_ENV: SECRET,
                "http_proxy": "http://127.0.0.1:9",
                "HTTP_PROXY": "http://127.0.0.1:9",
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def test_proxy_env_is_ignored(self):
        spec, hits = self.serve()
        self.assertEqual(llm.complete("p", spec=spec + "/v1"), "hello")
        self.assertEqual(hits, [("/v1/chat/completions", f"Bearer {SECRET}")])

    def test_redirects_are_refused(self):
        spec, hits = self.serve()
        with self.assertRaisesRegex(llm.LLMError, "redirect"):
            llm.complete("p", spec=spec + "/redirect")
        self.assertEqual(len(hits), 1)  # the redirect target never saw the key


if __name__ == "__main__":
    unittest.main()
