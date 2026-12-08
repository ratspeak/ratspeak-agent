"""Run with Hermes's venv: python tests/hermes_compact_gateway.py /path/to/hermes-agent."""
import json
import shutil
import socket
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from test_clear_context import ClearContextTests, OWNER, TAB, bridge


def exercise(root, in_place):
    from tests.gateway.fixtures.local_recovery_probe import child_env, daemon
    from tests.gateway.test_session_mutation_compress import SummaryModel

    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), SummaryModel) as model:
        home = Path(tmp) / "profile"
        user = Path(tmp) / "user"
        user.mkdir()
        plugin = REPO / "integrations/hermes/ratspeak-compact"
        shutil.copytree(plugin, home / "plugins" / plugin.name)
        model.requests = []
        threading.Thread(target=model.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{model.server_port}/v1"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cfg = {
            "plugins": {"enabled": [plugin.name]},
            "gateway": {"multiplex_profiles": False, "managed_workers": False, "platforms": {
                "api_server": {"enabled": True, "host": "127.0.0.1", "port": port}}},
            "model": {"provider": "custom", "default": "original", "base_url": base},
            "platform_toolsets": {"api_server": []}, "terminal": {"cwd": str(home)},
            "auxiliary": {"title_generation": {"enabled": False}, "compression": {
                "provider": "custom", "model": "summary", "base_url": base}},
            "compression": {"protect_first_n": 1, "protect_last_n": 2,
                            "min_tail_user_messages": 1, "in_place": in_place},
        }
        (home / "config.yaml").write_text(json.dumps(cfg))
        models = {m: {"id": m, "name": m, "limit": {"context": 1000000, "output": 4000}}
                  for m in ("original", "summary")}
        (home / "models_dev_cache.json").write_text(json.dumps({"custom": {"id": "custom", "models": models}}))
        key = "loopback-only-fixture-key"
        env = child_env()
        env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
                   OPENAI_API_KEY="loopback-only", OPENAI_BASE_URL=base, API_SERVER_KEY=key,
                   API_SERVER_ENABLED="true", API_SERVER_PORT=str(port))

        def post(path, session, body, token=key):
            req = urllib.request.Request(f"http://127.0.0.1:{port}/{path}", data=json.dumps(body).encode(),
                                         headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                                                  "X-Hermes-Session-Id": session})
            with urllib.request.urlopen(req, timeout=90) as resp:
                return json.load(resp)

        def relay(state, request):
            if request.get("compact"):
                return post("p/default/api/ratspeak/compact", request["session"], {})
            result = post("v1/chat/completions", request["session"],
                          {"messages": [{"role": "user", "content": request["text"]}]})
            return {"reply": result["choices"][0]["message"]["content"]}

        case = ClearContextTests()
        try:
            case.setUp()
            case.configure("owners", [OWNER], provider="hermes")
            with daemon(root, home, env, barrier=False), patch.object(bridge.hermes, "exchange", side_effect=relay):
                for path, token, expected in (("api/ratspeak/compact", "wrong", 401),
                                              ("p/unknownprofile/api/ratspeak/compact", key, 404)):
                    with case.assertRaises(urllib.error.HTTPError) as error:
                        post(path, "ratspeak-" + "a" * 32, {}, token)
                    case.assertEqual(error.exception.code, expected)
                case.assertIn("nothing", case.exchange(OWNER, "/compact", TAB)[0])
                case.exchange(OWNER, "OTHER_TAB_MARKER", "")
                for i in range(9):
                    case.exchange(OWNER, f"HISTORY_{i}", TAB)
                reply, _ = case.exchange(OWNER, "/compact", TAB)
                case.exchange(OWNER, "AFTER_COMPACT", TAB)
                messages = json.dumps(model.requests[-1]["messages"])
                case.assertIn("SUMMARY_RETAINED_FACTS", messages)
                case.assertIn("HISTORY_8", messages)
                case.assertNotIn("OTHER_TAB_MARKER", messages)
                case.exchange(OWNER, "/clear", TAB)
                case.exchange(OWNER, "AFTER_CLEAR", TAB)
                messages = json.dumps(model.requests[-1]["messages"])
                case.assertNotIn("SUMMARY_RETAINED_FACTS", messages)
                case.assertNotIn("HISTORY_8", messages)
                case.exchange(OWNER, "Still there?", "")
                messages = json.dumps(model.requests[-1]["messages"])
                case.assertIn("OTHER_TAB_MARKER", messages)
                case.assertNotIn("SUMMARY_RETAINED_FACTS", messages)
                print(f"in_place={in_place}: {reply.splitlines()[0]}. Verified subsequent turns after /compact and /clear.")
        finally:
            case.doCleanups()
            model.shutdown()


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve(strict=True)
    sys.path.insert(0, str(root))
    for in_place in (True, False):
        exercise(root, in_place)
