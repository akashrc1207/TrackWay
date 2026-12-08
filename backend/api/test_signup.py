"""Driver self sign-up (/api/auth/register/)."""

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from .models import Driver

CODE = "TEST-CODE-1"


@override_settings(TRACKWAY_DRIVER_SIGNUP_CODE=CODE)
class DriverSignupTest(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.url = reverse("auth-register")

    def _post(self, **overrides):
        data = {"username": "newdriver", "password": "Bus-Route-4471",
                "driver_code": CODE, "full_name": "Ravi Kumar", "phone": "9876543210"}
        data.update(overrides)
        return self.client.post(self.url, data, format="json")

    def test_signup_creates_driver_and_returns_token(self):
        res = self._post()
        self.assertEqual(res.status_code, 201, res.content)
        body = res.json()
        self.assertTrue(body["token"])
        self.assertEqual(body["username"], "newdriver")
        user = User.objects.get(username="newdriver")
        self.assertEqual(user.first_name, "Ravi")
        self.assertTrue(Driver.objects.filter(user=user, phone="9876543210").exists())

        # the token works on driver-only endpoints
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {body['token']}")
        active = self.client.get(reverse("active-journey"))
        self.assertEqual(active.status_code, 200)
        self.assertFalse(active.json()["has_active_journey"])

    def test_new_driver_can_log_in_later(self):
        self._post()
        res = self.client.post(reverse("auth-login"),
                               {"username": "newdriver", "password": "Bus-Route-4471"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertIn("token", res.json())

    def test_code_is_case_insensitive(self):
        self.assertEqual(self._post(driver_code=CODE.lower()).status_code, 201)

    def test_wrong_code_is_rejected(self):
        res = self._post(driver_code="nope")
        self.assertEqual(res.status_code, 403)
        self.assertFalse(User.objects.filter(username="newdriver").exists())

    def test_duplicate_username_is_rejected(self):
        self._post()
        res = self._post(phone="9876543211", username="NewDriver")
        self.assertEqual(res.status_code, 400)
        self.assertIn("taken", res.json()["error"])

    def test_weak_password_is_rejected(self):
        res = self._post(password="12345678")
        self.assertEqual(res.status_code, 400)
        self.assertFalse(User.objects.filter(username="newdriver").exists())

    def test_bad_username_and_phone_are_rejected(self):
        self.assertEqual(self._post(username="a b").status_code, 400)
        self.assertEqual(self._post(phone="123").status_code, 400)

    def test_phone_is_optional(self):
        res = self._post(phone="")
        self.assertEqual(res.status_code, 201)
        self.assertTrue(Driver.objects.get(user__username="newdriver").phone)

    def test_rate_limit(self):
        for _ in range(10):
            self._post(driver_code="wrong")
        self.assertEqual(self._post().status_code, 429)

    @override_settings(TRACKWAY_DRIVER_SIGNUP_CODE="")
    def test_signup_can_be_turned_off(self):
        self.assertEqual(self._post().status_code, 403)
