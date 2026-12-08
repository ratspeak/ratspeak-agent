import hashlib
import sqlite3
import unittest
from unittest.mock import Mock

from ratspeak_pi.contact_mailbox import Mailbox, OutcomeUnknownError


class DraftReplayTests(unittest.TestCase):
    key = "a" * 32
    brief = "Ask about Friday."

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.infer = Mock()
        self.box = self.open_mailbox()

    def open_mailbox(self):
        return Mailbox(self.db, ".", "peer", self.infer, Mock(), Mock())

    def check_released_draft(self, side, inputs, request):
        self.box.create(self.key, side, "draft", "Friday?", "")
        self.box.stage(self.key, "draft", brief=self.brief, draft="Original wording.")
        # The on-disk v0.1.3 hash used compact UTF-8 JSON.
        fingerprint = hashlib.sha256(inputs.encode()).hexdigest()
        with self.db:
            self.db.execute("INSERT INTO friend_draft_turn VALUES (?,?,?,?,?,?)",
                            (self.key, fingerprint, self.brief, "", "", ""))
        original = self.box.row(self.key)
        choice = "draft-request" if side == "out" else "draft-reply"
        self.open_mailbox().perform(choice, self.key, request)
        self.assertEqual(self.box.row(self.key), original)
        self.infer.assert_not_called()

    def test_v013_outgoing_replay(self):
        self.check_released_draft("out", '["Ask about Friday.","",""]', {"brief": self.brief})

    def test_v013_incoming_replay(self):
        request = {"brief": self.brief, "ready_to_draft": True}
        self.check_released_draft("in", '["Ask about Friday.","","",true]', request)
        # Opting into the attachment is a different decision.
        self.infer.return_value = '{"draft":"Updated wording."}'
        self.box.perform("draft-reply", self.key, dict(request, include_attachment=True))
        self.infer.assert_called_once()

    def test_replaying_recovery_preserves_draft_across_restart(self):
        self.infer.side_effect = [OutcomeUnknownError(), '{"draft":"Recovered wording."}']
        with self.assertRaisesRegex(ValueError, "timed out"):
            self.box.perform("draft-request", self.key, {"brief": self.brief})
        recovery = {"fresh_session": True, "retry_from_generation": 0}
        self.box.perform("draft-request", self.key, recovery)
        original = self.box.row(self.key)
        self.assertEqual((original["session_gen"], original["draft"]), (1, "Recovered wording."))
        reopened = self.open_mailbox()
        reopened.perform("draft-request", self.key, recovery)
        reopened.perform("draft-request", self.key, {"fresh_session": True})
        self.assertEqual(reopened.row(self.key), original)
        self.assertEqual(self.infer.call_count, 2)

    def test_second_timeout_requires_a_new_decision(self):
        self.infer.side_effect = [OutcomeUnknownError(), OutcomeUnknownError(), '{"draft":"Saved."}']
        recovery = {"fresh_session": True, "retry_from_generation": 0}
        for request in ({"brief": self.brief}, recovery):
            with self.assertRaisesRegex(ValueError, "timed out"):
                self.box.perform("draft-request", self.key, request)
        self.box.perform("draft-request", self.key, recovery)
        self.assertEqual(self.box.row(self.key)["stage"], "outcome_unknown")
        self.assertEqual(self.infer.call_count, 2)
        next_recovery = dict(recovery, retry_from_generation=1)
        self.box.perform("draft-request", self.key, next_recovery)
        for request in (next_recovery, recovery):
            self.box.perform("draft-request", self.key, request)
        self.assertEqual(self.box.row(self.key)["draft"], "Saved.")
        self.assertEqual([call.kwargs["session_gen"] for call in self.infer.call_args_list], [0, 1, 2])
