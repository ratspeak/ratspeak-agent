import itertools
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
import answer
from agent_rat import Service
from ratspeak_pi import bridge
from ratspeak_pi.admission import AgentInbox


AGENT, OWNER, GUEST = ("a" * 32, "b" * 32, "c" * 32)
TAB = "0102"


class ClearContextTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.profile = Path(directory.name) / "profile"
        self.profile.mkdir()
        self.config = self.profile.parent / "config.json"
        self.configure("owners", [OWNER, GUEST])
        self.policy = AgentInbox(self.profile / "state.sqlite3", AGENT, AGENT * 4, "Test")
        self.addCleanup(self.policy.close)
        self.policy.allow(OWNER)
        self.service = object.__new__(Service)
        self.service.policy = self.policy
        self.ids = itertools.count(1)
        self.enterContext(patch.object(bridge, "CONFIG", self.config))
        self.enterContext(patch.object(bridge.units, "STATE", self.profile.parent))
        self.enterContext(patch.object(bridge.voice, "installed", return_value=None))

    def configure(self, mode, allowed, provider="local"):
        self.config.write_text(json.dumps(dict(name="Test", model="fixture", provider=provider, address=AGENT,
                                               access=dict(mode=mode, owners=allowed))))

    def receive(self, peer, text, thread):
        return self.policy.ingest(dict(event="message", verified=True, source=peer, source_key=peer * 4,
                                       destination=AGENT, message_id=f"{next(self.ids):064x}", text=text, thread=thread))

    def rpc(self, op, **fields):
        return self.service.dispatch(dict(op=op, **fields))

    def exchange(self, peer, text, thread):
        result = self.receive(peer, text, thread)
        self.assertEqual(result["classification"], "admitted_plain")
        model = Mock(return_value="Answer")
        self.assertEqual(bridge.answer_pending(self.profile, self.rpc, model, answer.conversation, "Test", "", Mock()), 1)
        job = self.policy.next_job()
        self.assertEqual((job["address"], job["thread"]), (peer, thread))
        self.policy.finish_job(job["id"], True, native_id=f"{next(self.ids):064x}")
        return job["text"], model

    def check_clear(self, command, thread, other_thread):
        self.exchange(GUEST, "My old turn", thread)
        self.exchange(GUEST, "My other tab", other_thread)
        self.exchange(OWNER, "Owner turn", thread)
        other = self.policy.context(GUEST, other_thread)
        owner = self.policy.context(OWNER, thread)
        text, model = self.exchange(GUEST, command, thread)
        self.assertEqual(text, "Conversation context cleared.")
        model.assert_not_called()
        self.assertEqual(self.policy.context(GUEST, thread)["messages"], [])
        self.assertEqual(self.policy.context(GUEST, other_thread), other)
        self.assertEqual(self.policy.context(OWNER, thread), owner)
        self.assertIn("My old turn", [m["text"] for m in self.policy.history(GUEST, thread=thread)])
        _, model = self.exchange(GUEST, "Fresh turn", thread)
        self.assertEqual([m["content"] for m in model.call_args.args[2][1:]], ["Fresh turn"])

    def test_allowed_contact_clears_named_tab(self):
        self.policy.allow(GUEST)
        self.check_clear("/clear", TAB, "")

    def test_public_guest_clears_main_tab(self):
        self.configure("anyone", [OWNER], provider="venice")
        self.policy.set_open_inbox(True)
        self.enterContext(patch.object(bridge.venice, "_checked", return_value=("fixture", "fixture", None)))
        self.check_clear("/clearcontext", "", TAB)

    def test_reset_requires_current_access_and_matching_message(self):
        self.policy.allow(GUEST)
        mid = self.receive(GUEST, "/clear", TAB)["inbox_id"]
        reset = dict(text="Conversation context cleared.", reply_to=[mid], reset_context=True)
        with self.assertRaises(ValueError):
            self.rpc("send", address=OWNER, **reset)
        with self.assertRaises(ValueError):
            self.rpc("send", address=GUEST, thread="", **reset)
        self.configure("owners", [OWNER])
        with self.assertRaises(ValueError):
            self.rpc("send", address=GUEST, **reset)
        self.assertEqual(self.policy.context(GUEST, TAB)["revision"], 0)
        self.assertEqual(self.policy.context(OWNER, TAB)["revision"], 0)

    def test_guest_help_and_command_boundaries(self):
        cfg = bridge.load()
        help_text = bridge.command(cfg, GUEST, "/help", self.rpc)
        self.assertIn("/clearcontext", help_text)
        self.assertNotIn("/allow", help_text)
        self.assertEqual(bridge.command(cfg, GUEST, "/private", self.rpc), "Only the owner can use that command.")
        self.assertFalse(getattr(bridge.command(cfg, GUEST, "/clear " + OWNER, self.rpc), "reset_context", False))
        for mode, owners, provider in (("owners", [OWNER], "local"), ("owners", [OWNER], "hermes"), ("later", [], "local")):
            self.configure(mode, owners, provider)
            self.assertEqual(self.receive(GUEST, "/clear", TAB)["classification"], "discarded")

    def check_compaction(self, public):
        self.policy.allow(GUEST)
        for text in ("Use /srv/ratspeak. Never upload raw logs.", "The deadline is Friday at 16:30.",
                     "Keep this penultimate exchange.", "Keep this latest exchange."):
            self.exchange(GUEST, text, TAB)
        self.exchange(GUEST, "Different tab", "")
        self.exchange(OWNER, "Different peer", TAB)
        neighbor = self.policy.context(GUEST, "")
        owner = self.policy.context(OWNER, TAB)
        if public:
            self.configure("anyone", [OWNER], provider="venice")
            self.policy.set_open_inbox(True)
            self.enterContext(patch.object(bridge.venice, "_checked", return_value=("fixture", "fixture", None)))
        reply, _ = self.exchange(GUEST, "/compact", TAB)
        self.assertIn("Compacted older messages", reply)
        ctx = self.policy.context(GUEST, TAB)
        for fact in ("/srv/ratspeak", "Never upload raw logs", "Friday at 16:30"):
            self.assertIn(fact, ctx["summary"])
        self.assertEqual([m["text"] for m in ctx["messages"] if m["direction"] == "in"],
                         ["Keep this penultimate exchange.", "Keep this latest exchange."])
        self.assertNotIn("Compacted older", str(ctx))
        self.assertIn("nothing older", self.exchange(GUEST, "/compact", TAB)[0])
        self.assertEqual(ctx, self.policy.context(GUEST, TAB))
        _, model = self.exchange(GUEST, "What did we agree?", TAB)
        prompt = model.call_args.args[2]
        self.assertNotIn("/srv/ratspeak", prompt[0]["content"])
        self.assertIn("Friday at 16:30", str(prompt[1:]))
        self.assertEqual(prompt[-1]["content"], "What did we agree?")
        self.exchange(GUEST, "/clear", TAB)
        self.assertFalse(self.policy.context(GUEST, TAB).get("summary"))
        self.assertEqual(self.policy.db.execute("SELECT count(*) FROM chat_compaction").fetchone()[0], 0)
        _, model = self.exchange(GUEST, "Fresh question", TAB)
        self.assertEqual([m["content"] for m in model.call_args.args[2][1:]], ["Fresh question"])
        self.assertEqual(neighbor, self.policy.context(GUEST, ""))
        self.assertEqual(owner, self.policy.context(OWNER, TAB))
        self.assertIn("Use /srv/ratspeak.", str(self.policy.history(GUEST, thread=TAB)))

    def test_allowed_contact_compacts_local_tab(self):
        self.check_compaction(False)

    def test_public_guest_compacts_venice_tab(self):
        self.check_compaction(True)

    def test_hermes_uses_tab_session_then_clear_changes_it(self):
        self.configure("owners", [OWNER], provider="hermes")
        with patch.object(bridge.hermes, "exchange", return_value={"reply": "Native reply"}) as relay:
            self.assertIn("configured to use Hermes", self.exchange(OWNER, "/status", TAB)[0])
            relay.assert_not_called()
            self.exchange(OWNER, "Old turn", TAB)
            old = relay.call_args.args[1]["session"]
            self.exchange(OWNER, "Other tab", "")
            other = relay.call_args.args[1]["session"]
            self.assertEqual(self.exchange(OWNER, "/compact", TAB)[0], "Native reply")
            request = relay.call_args.args[1]
            self.assertEqual(request["session"], old)
            self.assertTrue(request["compact"])
            self.assertNotIn("text", request)
            relay.reset_mock()
            self.exchange(OWNER, "/clear", TAB)
            relay.assert_not_called()
            self.exchange(OWNER, "Fresh turn", TAB)
            self.assertNotIn(relay.call_args.args[1]["session"], (old, other))
            self.exchange(OWNER, "Other tab followup", "")
            self.assertEqual(relay.call_args.args[1]["session"], other)
            self.assertEqual(self.receive(GUEST, "/compact", TAB)["classification"], "discarded")

    def test_extractive_ranker_falls_back_and_accepts_only_source_lines(self):
        from ratspeak_pi.compact import candidates_for, select_excerpts
        rows = [("User", "We must use port 4761."), ("User", "Never use port 443.")]
        rows += [("Assistant", f"Next, review section {i} of the detailed operations handbook for this release.") for i in range(18)]
        prior = "User: Keep Friday free."
        candidates = candidates_for(rows, prior)
        fallback = select_excerpts(candidates, 1800, None)
        self.assertEqual(fallback, select_excerpts(candidates, 1800, Mock(side_effect=RuntimeError("offline"))))
        self.assertEqual(fallback, select_excerpts(candidates, 1800, Mock(return_value="invented fact")))
        def rank(prompt, choices):
            return json.dumps([int(line.partition(".")[0]) for line in choices.splitlines() if "port" in line] + [999])
        result = select_excerpts(candidates, 1800, rank)
        self.assertIn("Never use port 443.", result)
        self.assertIn("We must use port 4761.", result)
        self.assertLessEqual(len(result), 600)
        self.assertLessEqual(set(result.splitlines()), {prior, *(f"{r}: {t}" for r, t in rows)})

    def test_compaction_commits_with_reply_and_survives_restart(self):
        self.policy.allow(GUEST)
        for turn in ("Remember pin 493.", "Check valve 7.", "Next inspection Monday."):
            self.exchange(GUEST, turn, TAB)
        self.receive(GUEST, "/compact", TAB)
        before = self.policy.context(GUEST, TAB)
        # Failure after answering rolls the inbox acknowledgement and summary back together.
        with patch.object(self.policy, "_queue", side_effect=ValueError("full queue")):
            self.assertEqual(bridge.answer_pending(self.profile, self.rpc, Mock(), answer.conversation, "", "", Mock()), 0)
        self.assertEqual(self.policy.context(GUEST, TAB), before)
        reopened = AgentInbox(self.profile / "state.sqlite3", AGENT, AGENT * 4, "Test")
        self.addCleanup(reopened.close)
        self.service.policy = reopened
        with patch.object(bridge.compact, "prepare", side_effect=AssertionError("regenerated on retry")):
            self.assertEqual(bridge.answer_pending(self.profile, self.rpc, Mock(), answer.conversation, "", "", Mock()), 1)
        ctx = reopened.context(GUEST, TAB)
        self.assertIn("pin 493", ctx["summary"])
        job = reopened.next_job()
        reopened.finish_job(job["id"], True, native_id=f"{next(self.ids):064x}")
        self.exchange(GUEST, "Also remember code 721.", TAB)
        self.exchange(GUEST, "Later question", TAB)
        self.exchange(GUEST, "Another question", TAB)
        self.exchange(GUEST, "/compact", TAB)
        ctx = reopened.context(GUEST, TAB)
        self.assertIn("pin 493", ctx["summary"])
        self.assertIn("code 721", ctx["summary"])
