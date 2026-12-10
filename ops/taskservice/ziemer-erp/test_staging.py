from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import stat
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import held_mail
import capture_hosted_demo as browser_evidence
import stage


class BrowserEvidenceTest(unittest.TestCase):
    def test_navigation_checks_exact_origin_and_route(self):
        target = browser_evidence.ORIGIN + "/unternehmen/erp-smoke-abcdefabcdef/anfragen/test?ansicht=konto"
        good = SimpleNamespace(status=200, ok=True)
        with redirect_stdout(StringIO()):
            browser_evidence.require_navigation(good, target, target)
            for actual, response in ((target.replace("ansicht=konto", "ansicht=betrieb"), good),
                                     (target.replace(browser_evidence.ORIGIN, "https://example.test"), good),
                                     (target, SimpleNamespace(status=503, ok=False)),
                                     (target, None)):
                with self.assertRaises(browser_evidence.BrowserEvidenceError):
                    browser_evidence.require_navigation(response, actual, target)

    def test_browser_session_requires_actual_signed_in_boolean(self):
        def response(payload, ok=True):
            return SimpleNamespace(ok=ok, json=lambda: payload)
        output = StringIO()
        with redirect_stdout(output):
            browser_evidence.require_browser_session(response({"signedIn": True, "email": "private@example.test", "csrfToken": "private-token"}), True)
            browser_evidence.require_browser_session(response({"signedIn": False}), False)
            for payload, expected, ok in (({"signedIn": False}, True, True),
                                          ({"signedIn": True}, False, True),
                                          ({"signedIn": 1}, True, True),
                                          ({}, False, True),
                                          ({"signedIn": True}, True, False)):
                with self.assertRaises(browser_evidence.BrowserEvidenceError):
                    browser_evidence.require_browser_session(response(payload, ok), expected)
        self.assertIn("signed_in=true", output.getvalue())
        self.assertIn("signed_in=false", output.getvalue())
        self.assertNotIn("private", output.getvalue())

    def test_viewport_check_waits_for_frames_and_rejects_persistent_overflow(self):
        for dimensions, expected in (({"viewport": 390, "document": 390}, True),
                                     ({"viewport": 390, "document": 491}, False),
                                     ({"viewport": 491, "document": 491}, False)):
            calls = []
            def evaluate(expression):
                calls.append(expression)
                return dimensions if "scrollWidth" in expression else None
            page = SimpleNamespace(evaluate=evaluate)
            with self.subTest(dimensions=dimensions), redirect_stdout(StringIO()):
                if expected:
                    self.assertEqual(browser_evidence.require_viewport_fit(page, "showroom", "light", 390, 844), dimensions)
                else:
                    with self.assertRaises(browser_evidence.BrowserEvidenceError):
                        browser_evidence.require_viewport_fit(page, "showroom", "light", 390, 844)
            self.assertEqual(calls[0], "document.fonts.ready")
            self.assertIn("requestAnimationFrame(() => requestAnimationFrame", calls[1])
            self.assertIn("scrollWidth", calls[2])

    def test_failed_browser_check_does_not_log_private_exception(self):
        output = StringIO()
        with redirect_stdout(output), self.assertRaises(browser_evidence.BrowserEvidenceError):
            with browser_evidence.browser_step("erp-antwort", "erp_reply"):
                raise AssertionError("private session data")
        self.assertIn("view=erp-antwort check=erp_reply type=AssertionError", output.getvalue())
        self.assertNotIn("private session data", output.getvalue())


class StagingTest(unittest.TestCase):
    def setUp(self):
        self.origin = "https://relay.example.test"
        self.identity = {"signing": stage.encoded(b"s" * 32), "management": stage.encoded(b"m" * 32)}
        self.settings = stage.policy(self.origin, self.identity)

    def test_readable_capture_bundle_keeps_private_parent_and_copies_only_helper(self):
        with tempfile.TemporaryDirectory() as directory:
            private = Path(directory)
            private.chmod(0o700)
            source = private / "capture"
            source.mkdir(mode=0o700)
            source.chmod(0o700)
            for name in stage.BUNDLE:
                (source / name).write_bytes(b"synthetic helper")
            (source / "private.json").write_bytes(b"must not be copied")
            with patch.object(stage, "PRIVATE", private), patch.object(stage, "protected") as protected:
                with stage.readable_capture_bundle(source) as bundle:
                    self.assertEqual(stat.S_IMODE(bundle.stat().st_mode), 0o755)
                    self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o700)
                    self.assertEqual({p.name for p in bundle.iterdir()}, set(stage.BUNDLE) - {"held_mail.py"})
                    for path in bundle.iterdir():
                        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
                        self.assertEqual(path.read_bytes(), b"synthetic helper")
                    protected.assert_any_call(private, directory=True, exact=True)
                    protected.assert_any_call(source, directory=True)
                    protected.assert_any_call(source / "HeldMail.dll")
                self.assertFalse(bundle.exists())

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

    def test_permission_error_identifies_path_and_metadata(self):
        info = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=1001, st_gid=128)
        with patch.object(stage, "metadata", return_value=info):
            with self.assertRaisesRegex(stage.GateError, "/opt/taskservice uid=1001 gid=128 mode=0755"):
                stage.protected(stage.PROJECT, directory=True)
        self.assertTrue(stage.legacy_project_owner(info))
        info.st_mode = stat.S_IFLNK | 0o755
        self.assertFalse(stage.legacy_project_owner(info))

    def test_env_repair_excludes_unexpected_ownership_and_links(self):
        info = SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_uid=0, st_nlink=1)
        self.assertTrue(stage.exposed_compose_env(info))
        info.st_nlink = 2
        self.assertFalse(stage.exposed_compose_env(info))
        info.st_nlink = 1
        info.st_uid = 1001
        self.assertFalse(stage.exposed_compose_env(info))
        info.st_uid = 0
        info.st_mode = stat.S_IFREG | 0o664
        self.assertFalse(stage.exposed_compose_env(info))

    def test_mode_repair_preserves_file_identity_and_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "api.env"
            path.write_bytes(b"synthetic configuration\n")
            path.chmod(0o644)
            before = path.stat()
            with redirect_stdout(StringIO()):
                stage.repair_existing(path, lambda info: stat.S_IMODE(info.st_mode) == 0o644)
            after = path.stat()
            self.assertEqual((after.st_ino, after.st_uid, after.st_gid), (before.st_ino, before.st_uid, before.st_gid))
            self.assertEqual(stat.S_IMODE(after.st_mode), 0o600)
            self.assertEqual(path.read_bytes(), b"synthetic configuration\n")

    def test_probe_failure_leaves_next_check_available(self):
        failures = []
        output = StringIO()
        with redirect_stdout(output):
            with stage.probe(failures, "RELAY", "verified"):
                raise stage.GateError("approved Relay configuration missing")
            with stage.probe(failures, "HELD_MAIL", "verified"):
                pass
        self.assertEqual(failures, ["RELAY"])
        self.assertIn("RELAY=blocked", output.getvalue())
        self.assertIn("HELD_MAIL=verified", output.getvalue())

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

    @patch.object(stage, "checked")
    def test_api_probe_requires_a_fixed_unencoded_response(self, checked):
        fixture = {"origin": self.origin, "installation": "installation", "tenant": "tenant",
                   "tenantReference": "canary", "secret": self.identity["signing"]}
        checked.return_value = b"[]\n200\napplication/json\n2\n\n\n"
        self.assertEqual(stage.relay_request("api", fixture, "list"), (200, b"application/json", b"[]"))
        for headers in (b"\n\n\n", b"3\n\n\n", b"2\ngzip\n\n", b"2\n\nchunked\n"):
            checked.return_value = b"[]\n200\napplication/json\n" + headers
            with self.subTest(headers=headers), self.assertRaisesRegex(stage.GateError, "exact Content-Length"):
                stage.relay_request("api", fixture, "list")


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

    @patch.object(held_mail.subprocess, "run")
    def test_host_failure_reports_only_fixed_label_and_status(self, run):
        run.return_value = SimpleNamespace(returncode=125, stdout=b"private token", stderr=b"private payload")
        with self.assertRaisesRegex(held_mail.HostOperationError, r"Held-mail helper capture failed \(status=125\)") as caught:
            held_mail.checked(("docker", "run"), operation="Held-mail helper capture")
        self.assertNotIn("private", str(caught.exception))

    @patch.object(held_mail, "runtime")
    @patch.object(held_mail, "checked", return_value=b"encrypted-candidate\n")
    def test_capture_distinguishes_no_match_and_helper_error(self, query, runtime):
        tenant = "8efad6bc-1a5b-45d2-8d46-aabae80312c5"
        company = "2efad6bc-1a5b-45d2-8d46-aabae80312c5"
        runtime.side_effect = held_mail.HostOperationError("Held-mail helper capture", 3)
        with self.assertRaisesRegex(RuntimeError, r"No matching held-mail message \(purpose=invite, candidates=1\)"):
            held_mail.capture("api", "/capture", tenant, self.slug, company, self.recipient, "invite")
        runtime.side_effect = held_mail.HostOperationError("Held-mail helper capture", 137)
        with self.assertRaisesRegex(RuntimeError, r"status=137.*candidates=1"):
            held_mail.capture("api", "/capture", tenant, self.slug, company, self.recipient, "invite")
        query.return_value = b""
        with self.assertRaisesRegex(RuntimeError, "No held-mail entries"):
            held_mail.capture("api", "/capture", tenant, self.slug, company, self.recipient, "invite")
        self.assertEqual(runtime.call_count, 2)

    @patch.object(held_mail, "checked")
    def test_capture_rejects_unscoped_recipient_and_slug(self, query):
        tenant = "8efad6bc-1a5b-45d2-8d46-aabae80312c5"
        for slug, recipient in (("demo", self.recipient), (self.slug, "real@example.com")):
            with self.assertRaisesRegex(ValueError, "Invalid synthetic capture scope"):
                held_mail.capture("api", "/capture", tenant, slug, tenant, recipient, "invite")
        query.assert_not_called()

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
