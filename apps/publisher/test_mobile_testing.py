from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from .models import MobileApp
from .mobile_testing import start_session, MobileTestingError


class MobileTestingTests(TestCase):
    def setUp(self):
        self.app = MobileApp.objects.create(name="Synthetic app", slug="synthetic", repository_url="https://github.com/hsdarestani/a_esthetic")
        self.user = get_user_model().objects.create_user(username="tester", password="test-pass")
        self.client.force_login(self.user)

    @patch("apps.publisher.mobile_testing._api")
    def test_dashboard_and_dispatch(self, api):
        api.return_value = {"workflow_runs": []}
        self.assertContains(self.client.get(reverse("mobile_testing")), "Mobile Testing")
        api.side_effect = [{"private": False}, {"sha": "a" * 40}, {"workflow_runs": []}, {}]
        result = self.client.post(reverse("mobile_testing_start"), {
            "app": self.app.pk, "platform": "ios", "device": "iPhone 16", "runtime": "latest",
            "source": "main", "synthetic": "yes",
        })
        self.assertRedirects(result, reverse("mobile_testing"), fetch_redirect_response=False)
        payload = api.call_args.kwargs["json"]
        self.assertEqual(payload["inputs"]["commit"], "a" * 40)
        self.assertEqual(payload["inputs"]["platform"], "ios")
        self.assertNotIn("token", payload["inputs"])

    @patch("apps.publisher.mobile_testing._api")
    def test_private_source_and_active_run_are_rejected(self, api):
        api.return_value = {"private": True}
        with self.assertRaises(MobileTestingError):
            start_session(self.app, "ios", "main", "iPhone 16", "latest")
        api.side_effect = [{"private": False}, {"sha": "a" * 40},
                           {"workflow_runs": [{"status": "in_progress", "display_title": "Mobile test · ios · app"}]}]
        with self.assertRaises(MobileTestingError):
            start_session(self.app, "ios", "main", "iPhone 16", "latest")

    @patch("apps.publisher.mobile_testing._api")
    def test_stop_only_mobile_testing(self, api):
        api.return_value = {"workflow_runs": []}
        self.client.post(reverse("mobile_testing_stop", args=[9]))
        self.assertEqual(api.call_count, 1)
        api.reset_mock()
        api.side_effect = [{"workflow_runs": [{"id": 9, "status": "in_progress"}]}, {}]
        self.client.post(reverse("mobile_testing_stop", args=[9]))
        self.assertTrue(api.call_args.args[1].endswith("/runs/9/cancel"))

    @patch("apps.publisher.mobile_testing._api")
    def test_login_required(self, api):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("mobile_testing")).status_code, 302)
        api.assert_not_called()
