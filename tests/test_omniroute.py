"""OmniRoute routing tests: a real local HTTP server plays the gateway; the real google-genai hook runs against it.

Run:  python -m unittest tests.test_omniroute -v
"""
import io
import json
import socket
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from google import genai
from google.genai import models as gmodels
from google.genai import types

from core import omniroute

KEY = "sk-test-SECRET-key-123456"


class _Gateway:
    """Tiny fake OmniRoute: records requests, replies according to `mode`."""

    def __init__(self):
        self.mode = "ok"            # ok | 500 | 401 | empty | slow
        self.models_mode = "ok"     # ok | 401 | 404
        self.slow_seconds = 2.5
        self.bad_models = set()
        self.model_ids = ["gemini/gemini-3.8-flash", "gemini/gemini-3.7-flash", "openai/gpt-x", "deepseek/deepseek-chat"]
        self.requests = []
        gw = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, out):
                raw = json.dumps(out).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass                      # client already gave up (timeout test)

            def do_GET(self):
                gw.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": None})
                if gw.models_mode == "401":
                    self._send(401, {"error": {"message": "invalid api key"}})
                elif gw.models_mode == "404":
                    self._send(404, {"error": {"message": "not found"}})
                else:
                    self._send(200, {"object": "list", "data": [{"id": i} for i in gw.model_ids]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                gw.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
                if gw.mode == "slow":
                    time.sleep(gw.slow_seconds)
                if body.get("model") in gw.bad_models:
                    code, out = 404, {"error": {"message": "model not found"}}
                elif gw.mode == "401":
                    code, out = 401, {"error": {"message": "invalid api key"}}
                elif gw.mode == "500":
                    code, out = 500, {"error": {"message": "upstream exploded"}}
                elif gw.mode == "empty":
                    code, out = 200, {"choices": [{"message": {"content": ""}}]}
                else:
                    code, out = 200, {"choices": [{"message": {"role": "assistant", "content": "ROUTED REPLY"}}]}
                self._send(code, out)

        ThreadingHTTPServer.daemon_threads = True
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class ConversionTests(unittest.TestCase):
    def test_plain_string(self):
        msgs, params = omniroute.convert_request("hello", None)
        self.assertEqual(msgs, [{"role": "user", "content": "hello"}])
        self.assertEqual(params, {})

    def test_list_of_strings_is_one_user_turn(self):
        msgs, _ = omniroute.convert_request(["a", "b"], None)
        self.assertEqual(msgs, [{"role": "user", "content": "a\nb"}])

    def test_system_instruction_kept_sampling_knobs_not_forwarded(self):
        cfg = types.GenerateContentConfig(system_instruction="Be brief.", temperature=0.2, max_output_tokens=300)
        msgs, params = omniroute.convert_request("q", cfg)
        self.assertEqual(msgs[0], {"role": "system", "content": "Be brief."})
        self.assertEqual(msgs[1]["content"], "q")
        self.assertEqual(params, {}, "max_tokens/temperature trigger HTTP 400 on some newer models, so they are dropped")

    def test_conversation_roles(self):
        contents = [types.Content(role="user", parts=[types.Part(text="hi")]),
                    types.Content(role="model", parts=[types.Part(text="hello")]),
                    types.Content(role="user", parts=[types.Part(text="again")])]
        msgs, _ = omniroute.convert_request(contents, None)
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])

    def test_gemini_only_requests_are_not_converted(self):
        img = types.Part.from_bytes(data=b"\x89PNG", mime_type="image/png")
        self.assertIsNone(omniroute.convert_request([img, "where is the button?"], None), "image")
        self.assertIsNone(omniroute.convert_request("news?", {"tools": [{"google_search": {}}]}), "grounding")
        self.assertIsNone(omniroute.convert_request("json pls", {"response_mime_type": "application/json"}), "json mode")
        yt = types.Part(file_data=types.FileData(file_uri="https://youtu.be/x", mime_type="video/*"))
        self.assertIsNone(omniroute.convert_request([yt, "summarise"], None), "video")
        self.assertIsNone(omniroute.convert_request(object(), None), "unknown object (e.g. PIL image)")
        self.assertIsNone(omniroute.convert_request("   ", None), "empty prompt")

    def test_gemini_specific_knobs_are_dropped_not_blocking(self):
        cfg = types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_budget=0), top_k=40)
        self.assertIsNotNone(omniroute.convert_request("hi", cfg))


class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gw = _Gateway()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg_path = Path(cls.tmp.name) / "omniroute.json"

    @classmethod
    def tearDownClass(cls):
        cls.gw.close()
        cls.tmp.cleanup()

    def setUp(self):
        self.gw.mode = "ok"
        self.gw.requests.clear()
        self._write_cfg()
        omniroute._state.update(down_until=0.0, was_down=False, fails=0, last_warn='')
        self.gemini_calls = []

        def fake_gemini(inst, *, model, contents, config=None):
            self.gemini_calls.append(contents)
            return types.GenerateContentResponse(candidates=[types.Candidate(
                content=types.Content(role="model", parts=[types.Part(text="FROM GEMINI")]))])

        self._p1 = patch.object(omniroute, "CONFIG_PATH", self.cfg_path)
        self._p2 = patch.object(gmodels.Models, "_generate_content", fake_gemini)
        self._p1.start(); self._p2.start()
        omniroute._cache.update(mtime=None, data=None)
        omniroute.install()
        self.client = genai.Client(api_key="gemini-key-not-used")

    def tearDown(self):
        self._p1.stop(); self._p2.stop()
        omniroute._cache.update(mtime=None, data=None)

    def _write_cfg(self, **over):
        cfg = {"enabled": True, "url": f"http://127.0.0.1:{self.gw.port}/v1", "api_key": KEY, "model": "auto",
               "timeout": 10, "fallback": True}
        cfg.update(over)
        self.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        omniroute._cache.update(mtime=None, data=None)

    def ask(self, contents="hello", **kw):
        return self.client.models.generate_content(model="gemini-flash-latest", contents=contents, **kw)

    def test_text_request_is_routed_with_key_and_model(self):
        out = io.StringIO()
        with redirect_stdout(out):
            r = self.ask("What is 2+2? SECRET-PROMPT")
        self.assertEqual(r.text, "ROUTED REPLY")
        self.assertEqual(self.gemini_calls, [])
        req = self.gw.requests[-1]
        self.assertEqual(req["path"], "/v1/chat/completions")
        self.assertEqual(req["auth"], f"Bearer {KEY}")
        self.assertEqual(req["body"]["model"], "auto")
        self.assertEqual(req["body"]["messages"][-1]["content"], "What is 2+2? SECRET-PROMPT")
        self.assertNotIn(KEY, out.getvalue(), "key must never be printed")
        self.assertNotIn("SECRET-PROMPT", out.getvalue(), "prompts must never be printed")

    def test_system_instruction_reaches_gateway(self):
        self.ask("q", config=types.GenerateContentConfig(system_instruction="Answer in one word.", temperature=0.1))
        body = self.gw.requests[-1]["body"]
        self.assertEqual(body["messages"][0], {"role": "system", "content": "Answer in one word."})
        self.assertNotIn("temperature", body)
        self.assertNotIn("max_tokens", body)

    def test_grounded_and_image_requests_stay_on_gemini(self):
        self.ask("latest news", config={"tools": [{"google_search": {}}]})
        self.ask([types.Part.from_bytes(data=b"x", mime_type="image/png"), "find the button"])
        self.assertEqual(len(self.gemini_calls), 2)
        self.assertEqual(self.gw.requests, [])

    def test_gateway_error_falls_back_then_skips_gateway_for_a_while(self):
        self.gw.mode = "500"
        out = io.StringIO()
        with redirect_stdout(out):
            r1 = self.ask("one")
            n_after_first = len(self.gw.requests)
            r2 = self.ask("two")
        self.assertEqual((r1.text, r2.text), ("FROM GEMINI", "FROM GEMINI"))
        self.assertEqual(n_after_first, 1)
        self.assertEqual(len(self.gw.requests), 1, "second call must not wait on the failing gateway")
        self.assertIn("not answering", out.getvalue())

    def test_recovers_after_outage(self):
        self.gw.mode = "500"
        with redirect_stdout(io.StringIO()):
            self.ask("one")
        self.gw.mode = "ok"
        omniroute._state["down_until"] = 0.0          # breaker window elapsed
        with redirect_stdout(io.StringIO()):
            r = self.ask("two")
        self.assertEqual(r.text, "ROUTED REPLY")

    def test_rejected_key_backs_off_long_and_explains(self):
        self.gw.mode = "401"
        out = io.StringIO()
        with redirect_stdout(out):
            r = self.ask("x")
        self.assertEqual(r.text, "FROM GEMINI")
        self.assertIn("key rejected", out.getvalue())
        self.assertGreater(omniroute._state["down_until"] - __import__("time").monotonic(), 200)
        self.assertNotIn(KEY, out.getvalue())

    def test_gateway_not_running_falls_back_fast(self):
        self._write_cfg(url=f"http://127.0.0.1:{_free_port()}/v1")
        import time
        t0 = time.monotonic()
        with redirect_stdout(io.StringIO()):
            r = self.ask("x")
        self.assertEqual(r.text, "FROM GEMINI")
        self.assertLess(time.monotonic() - t0, 5)

    def test_empty_reply_falls_back(self):
        self.gw.mode = "empty"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.ask("x").text, "FROM GEMINI")

    def test_placeholder_key_never_contacts_gateway(self):
        self._write_cfg(api_key="PASTE_YOUR_OMNIROUTE_KEY_HERE")
        self.assertEqual(self.ask("x").text, "FROM GEMINI")
        self.assertEqual(self.gw.requests, [])

    def test_disabled_flag(self):
        self._write_cfg(enabled=False)
        self.assertEqual(self.ask("x").text, "FROM GEMINI")
        self.assertEqual(self.gw.requests, [])

    def test_fallback_false_raises(self):
        self._write_cfg(fallback=False)
        self.gw.mode = "500"
        with redirect_stdout(io.StringIO()), self.assertRaises(omniroute.OmniRouteError):
            self.ask("x")

    def test_url_variants_are_normalised(self):
        for u in (f"http://127.0.0.1:{self.gw.port}", f"http://127.0.0.1:{self.gw.port}/",
                  f"http://127.0.0.1:{self.gw.port}/v1/chat/completions"):
            self._write_cfg(url=u)
            self.gw.requests.clear()
            self.assertEqual(self.ask("x").text, "ROUTED REPLY", u)
            self.assertEqual(self.gw.requests[-1]["path"], "/v1/chat/completions", u)

    def test_env_var_overrides_file_key(self):
        self._write_cfg(api_key="PASTE_YOUR_OMNIROUTE_KEY_HERE")
        with patch.dict("os.environ", {"OMNIROUTE_API_KEY": "from-env-key"}):
            self.assertEqual(self.ask("x").text, "ROUTED REPLY")
        self.assertEqual(self.gw.requests[-1]["auth"], "Bearer from-env-key")

    def test_refused_request_does_not_trip_the_breaker(self):
        self._write_cfg(model="bad/model")
        self.gw.bad_models = {"bad/model"}
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(self.ask("one").text, "FROM GEMINI")
            self.assertEqual(self.ask("two").text, "FROM GEMINI")
        self.assertEqual(len(self.gw.requests), 2, "a bad model name is not an outage: gateway still tried each time")
        self.assertEqual(out.getvalue().count("was refused"), 1, "warning printed once, not spammed")

    def test_breaker_backs_off_longer_each_time_and_resets_on_success(self):
        self.gw.mode = "500"
        waits = []
        with redirect_stdout(io.StringIO()):
            for _ in range(3):
                omniroute._state["down_until"] = 0.0
                self.ask("x")
                waits.append(round(omniroute._state["down_until"] - time.monotonic()))
        self.assertEqual(waits, [30, 60, 120])
        self.gw.mode = "ok"
        omniroute._state["down_until"] = 0.0
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.ask("x").text, "ROUTED REPLY")
        self.assertEqual(omniroute._state["fails"], 0)

    def test_slow_gateway_times_out_then_falls_back(self):
        self.gw.mode = "slow"
        self.gw.slow_seconds = 2.5
        self._write_cfg(timeout=1)
        t0 = time.monotonic()
        with redirect_stdout(io.StringIO()):
            r = self.ask("x")
        self.assertEqual(r.text, "FROM GEMINI")
        self.assertLess(time.monotonic() - t0, 2.4, "must stop waiting at the configured timeout")

    def test_selftest_explains_a_timeout(self):
        self.gw.mode = "slow"
        self._write_cfg(timeout=1)
        out = io.StringIO()
        with redirect_stdout(out):
            rc = omniroute._selftest()
        text = out.getvalue()
        self.assertEqual(rc, 1)
        self.assertIn("reachable, 4 models listed", text)
        self.assertIn("RESULT: FAILED - no answer within 1s", text)
        self.assertIn("Logs", text)
        self.assertIn("--set-model", text)

    def test_selftest_still_ok_if_model_list_is_refused(self):
        for mm in ("401", "404"):
            self.gw.models_mode = mm
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(omniroute._selftest(), 0, mm)
            self.assertIn("RESULT: OK", out.getvalue())
        self.gw.models_mode = "ok"

    def test_models_command_groups_and_searches(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(omniroute._models_cmd(), 0)
        t = out.getvalue()
        self.assertIn("lists 4 models", t)
        self.assertIn("gemini  (2)", t)
        out = io.StringIO()
        with redirect_stdout(out):
            omniroute._models_cmd("deep")
        self.assertIn("deepseek/deepseek-chat", out.getvalue())
        self.assertNotIn("gemini/", out.getvalue())

    def test_set_model_saves_only_a_working_model(self):
        self.gw.bad_models = {"bad/one"}
        with redirect_stdout(io.StringIO()) as o1:
            rc1 = omniroute._set_model("bad/one")
        self.assertEqual(rc1, 1)
        self.assertEqual(json.loads(self.cfg_path.read_text())["model"], "auto", "failed model must not be saved")
        with redirect_stdout(io.StringIO()):
            rc2 = omniroute._set_model('"gemini/gemini-3.8-flash"')
        saved = json.loads(self.cfg_path.read_text())
        self.assertEqual((rc2, saved["model"]), (0, "gemini/gemini-3.8-flash"))
        self.assertEqual(saved["api_key"], KEY)
        self.assertEqual(self.gw.requests[-1]["body"]["model"], "gemini/gemini-3.8-flash")
        for bad in ("", "two words"):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(omniroute._set_model(bad), 1)

    def test_main_dispatch(self):
        with patch.object(omniroute, "_set_key", return_value=11), patch.object(omniroute, "_set_model", return_value=12) as sm, \
                patch.object(omniroute, "_models_cmd", return_value=13) as mc, patch.object(omniroute, "_selftest", return_value=14):
            self.assertEqual(omniroute._main(["--set-key"]), 11)
            self.assertEqual(omniroute._main(["--set-model", "a/b"]), 12)
            sm.assert_called_with("a/b")
            self.assertEqual(omniroute._main(["--models", "gem"]), 13)
            mc.assert_called_with("gem")
            self.assertEqual(omniroute._main([]), 14)

    def test_install_is_idempotent(self):
        first = gmodels.Models.generate_content
        omniroute.install(); omniroute.install()
        self.assertIs(gmodels.Models.generate_content, first)

    def test_selftest_messages(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = omniroute._selftest()
        self.assertEqual(rc, 0)
        self.assertIn("RESULT: OK", out.getvalue())
        self.assertNotIn(KEY, out.getvalue())
        self._write_cfg(api_key="PASTE_YOUR_OMNIROUTE_KEY_HERE")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(omniroute._selftest(), 1)
        self.assertIn("--set-key", out.getvalue())


class LauncherTests(unittest.TestCase):
    def test_launcher_only_falls_back_to_py_when_python_is_missing(self):
        bat = Path(omniroute.__file__).resolve().parent.parent / "Setup_OmniRoute.bat"
        raw = bat.read_bytes()
        text = raw.decode("ascii")
        self.assertIn(b"\r\n", raw, "batch files need Windows line endings")
        self.assertNotIn("||", text, "'||' reruns the setup whenever the connection test fails (the bug this guards)")
        self.assertIn("where python", text)
        self.assertIn("if %errorlevel%==0", text)
        self.assertEqual(text.count("--set-key"), 2)


class SetKeyTests(unittest.TestCase):
    def setUp(self):
        self.gw = _Gateway()
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config" / "omniroute.json"
        self.path.parent.mkdir()
        self.path.write_text(json.dumps({"enabled": True, "url": f"http://127.0.0.1:{self.gw.port}/v1",
                                         "api_key": "PASTE_YOUR_OMNIROUTE_KEY_HERE", "model": "my-combo",
                                         "timeout": 33, "fallback": False}), encoding="utf-8")
        self._p = patch.object(omniroute, "CONFIG_PATH", self.path)
        self._p.start()
        omniroute._cache.update(mtime=None, data=None)

    def tearDown(self):
        self._p.stop(); self.gw.close(); self.tmp.cleanup()
        omniroute._cache.update(mtime=None, data=None)

    def run_set_key(self, typed):
        out = io.StringIO()
        with patch("getpass.getpass", return_value=typed), redirect_stdout(out):
            rc = omniroute._set_key()
        return rc, out.getvalue()

    def test_saves_key_keeps_other_settings_and_tests_it(self):
        rc, out = self.run_set_key("  sk-real-KEY-987654321 \n")
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["api_key"], "sk-real-KEY-987654321")
        self.assertEqual((saved["model"], saved["timeout"], saved["fallback"]), ("my-combo", 33, False))
        self.assertEqual(rc, 0)
        self.assertIn("RESULT: OK", out)
        self.assertEqual(self.gw.requests[-1]["auth"], "Bearer sk-real-KEY-987654321")
        self.assertNotIn("sk-real-KEY-987654321", out, "key must not be echoed")
        self.assertFalse(self.path.with_suffix(".json.tmp").exists())

    def test_strips_quotes_and_bearer_prefix(self):
        self.run_set_key('"Bearer sk-abcdefgh-12345"')
        self.assertEqual(json.loads(self.path.read_text())["api_key"], "sk-abcdefgh-12345")

    def test_rejects_junk_and_saves_nothing(self):
        before = self.path.read_text()
        for junk in ("", "   ", "short", "has a space inside-key", "PASTE_YOUR_OMNIROUTE_KEY_HERE"):
            rc, out = self.run_set_key(junk)
            self.assertEqual(rc, 1, junk)
            self.assertEqual(self.path.read_text(), before, junk)

    def test_creates_file_if_missing(self):
        self.path.unlink()
        rc, _ = self.run_set_key("sk-fresh-key-0000")
        self.assertEqual(json.loads(self.path.read_text())["api_key"], "sk-fresh-key-0000")

    def test_ctrl_c_saves_nothing(self):
        before = self.path.read_text()
        with patch("getpass.getpass", side_effect=KeyboardInterrupt), redirect_stdout(io.StringIO()):
            self.assertEqual(omniroute._set_key(), 1)
        self.assertEqual(self.path.read_text(), before)


if __name__ == "__main__":
    unittest.main()
