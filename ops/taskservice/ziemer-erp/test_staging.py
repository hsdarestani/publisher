import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import held_mail
import stage


class StagingTest(unittest.TestCase):
    def setUp(self):
        self.origin = "https://relay.example.test"
        self.identity = {"signing": stage.encoded(b"s" * 32), "management": stage.encoded(b"m" * 32)}
        self.settings = stage.policy(self.origin, self.identity)

    def test_scoped_digest_and_idempotent_environment(self):
        original = "Demo__Enabled=true\nMail__DeliveryMode=disabled\n"
        staged = stage.managed_environment(original, self.settings)
        self.assertTrue(staged.startswith(original))
        self.assertIn("Erp__Management__Credentials__ziemer-synthetic__Scope=ziemer-synthetic", staged)
        self.assertNotIn(self.identity["management"], staged)
        self.assertEqual(staged, stage.managed_environment(staged, self.settings))

    def test_unmanaged_and_changed_environment_are_rejected(self):
        for existing in ("export erp__enabled=true\n", stage.MARKER + "\n",
                         stage.managed_environment("Demo__Enabled=true", self.settings)
                         .replace(self.settings["Erp__AccessTokenKey"], stage.encoded(b"r" * 32))):
            with self.subTest(existing=existing[:40]), self.assertRaises(stage.GateError):
                stage.managed_environment(existing, self.settings)

    def test_missing_relay_has_specific_gate(self):
        with tempfile.TemporaryDirectory() as path, patch.object(stage, "RELAY_CONFIG", Path(path) / "missing"):
            with self.assertRaisesRegex(stage.GateError, "Approved synthetic HTTPS Relay configuration missing"):
                stage.approved_relay()

    @patch.object(stage, "checked", return_value=b"93.184.215.14 STREAM example\n")
    @patch.object(stage, "relay_request")
    def test_relay_requires_unauthorized_denial_and_both_signed_probes(self, request, _):
        fixture = {"origin": self.origin, "document": "8efad6bc-1a5b-45d2-8d46-aabae80312c5"}
        metadata = json.dumps([{"id": fixture["document"], "category": "invoice"}]).encode()
        good = [(404, b"text/plain", b""), (200, b"application/json", metadata),
                (200, b"application/pdf", b"%PDF-1.4")]
        request.side_effect = good
        stage.verify_relay("api", fixture)
        for index in range(len(good)):
            outcomes = good.copy()
            outcomes[index] = (403, b"text/plain", b"")
            request.side_effect = outcomes
            with self.subTest(index=index), self.assertRaises(stage.GateError):
                stage.verify_relay("api", fixture)

    @patch.object(stage, "checked", return_value=b"127.0.0.1 STREAM relay\n")
    @patch.object(stage, "relay_request")
    def test_relay_does_not_send_proof_to_private_addresses(self, request, _):
        with self.assertRaises(stage.GateError):
            stage.verify_relay("api", {"origin": self.origin})
        request.assert_not_called()


class HeldMailTest(unittest.TestCase):
    slug = "erp-smoke-abcdefabcdef"
    recipient = "ziemer-erp-demo@taskservice-demo.invalid"
    key = stage.encoded(b"c" * 32)
    link = (held_mail.PORTAL + f"/unternehmen/{slug}/kundeneinladung/"
            "8efad6bc-1a5b-45d2-8d46-aabae80312c5#" + "1" * 64)

    def test_link_must_match_origin_tenant_and_purpose(self):
        self.assertTrue(held_mail.valid_link(self.link, self.slug, "invite"))
        self.assertFalse(held_mail.valid_link(self.link, self.slug, "prospect"))
        self.assertFalse(held_mail.valid_link(self.link, "demo", "invite"))
        self.assertFalse(held_mail.valid_link(self.link.replace("https:", "http:"), self.slug, "invite"))

    @patch.object(held_mail, "capture")
    def test_mailbox_requires_key_and_exact_recipient(self, capture):
        capture.return_value = self.link
        with held_mail.mailbox("api", "/capture", "tenant", self.slug, "company", [self.recipient], self.key) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                def get(recipient, key):
                    query = urlencode({"purpose": "invite", "email": recipient})
                    request = Request(f"http://127.0.0.1:{server.server_port}/?{query}",
                                      headers={"Authorization": "Bearer " + key})
                    return urlopen(request, timeout=3)

                for recipient, key in ((self.recipient, "wrong"), ("other@example.com", self.key)):
                    with self.assertRaises(HTTPError) as error:
                        get(recipient, key)
                    self.assertEqual(error.exception.code, 404)
                capture.assert_not_called()
                with get(self.recipient, self.key) as response:
                    self.assertEqual(json.load(response), {"url": self.link})
                capture.assert_called_once_with("api", "/capture", "tenant", self.slug, "company", self.recipient, "invite")
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
