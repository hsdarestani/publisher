from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import deploy_relay as deploy


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        self.relay = {
            "origin": f"https://{deploy.SCRIPT}.publisher.workers.dev",
            "synthetic": True,
            "installation": "1c6b5b67-ac01-4fe6-9751-9af566075342",
            "tenant": "65359e68-dda7-42d7-a560-6f4363c40540",
            "document": "00db20e4-035a-48ec-bb2f-deed0337c7f7",
            "tenantReference": "ziemer-synthetic-canary",
            "secret": "fake-secret-for-testing",
        }
        self.cf = Mock()
        self.cf.origin.return_value = self.relay["origin"]

    def test_dedicated_script_uses_secret_binding_and_disables_previews(self):
        self.cf.request.side_effect = [None, {}, {}, {"enabled": True, "previews_enabled": False}]
        with tempfile.TemporaryDirectory() as directory:
            for name in deploy.MODULES:
                (Path(directory) / name).write_bytes(b"// Test module")
            with patch("builtins.print"):
                deploy.deploy(self.cf, Path(directory), self.relay)
        inventory, upload, publish, check = self.cf.request.call_args_list
        self.assertEqual(inventory, call("GET", deploy.SCRIPTS + "/script-settings", optional=True))
        self.assertEqual(upload.args[:2], ("PUT", deploy.SCRIPTS))
        self.assertIn(b'"type": "secret_text", "name": "RELAY_BINDINGS"', upload.args[2])
        self.assertIn(b'"observability": {"enabled": false}', upload.args[2])
        self.assertIn(b'"previews_enabled": false', publish.args[2])
        self.assertEqual(check, call("GET", deploy.SCRIPTS + "/subdomain"))

    def test_other_installation_cannot_be_overwritten(self):
        self.cf.request.return_value = {"tags": [deploy.OWNER_TAG, "installation-foreign"]}
        with self.assertRaises(deploy.DeploymentError):
            deploy.deploy(self.cf, Path("/unused"), self.relay)
        self.cf.request.assert_called_once_with("GET", deploy.SCRIPTS + "/script-settings", optional=True)
