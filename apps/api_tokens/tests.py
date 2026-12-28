from django.test import TestCase
from django.urls import reverse
from model_bakery import baker

from .models import APIToken


class APITokenTests(TestCase):
    def setUp(self):
        self.user = baker.make("users.user")
        self.url = reverse("api:list_api_tokens")

    def get_detail_url(self, id: int):
        return reverse("api:delete_api_token", args=[id])

    async def test_create(self):
        await self.async_client.aforce_login(self.user)
        scope_name = "member:read"
        data = {"scopes": [scope_name]}
        res = await self.async_client.post(
            self.url, data, content_type="application/json"
        )
        self.assertContains(res, scope_name, status_code=201)

        res = await self.async_client.post(
            self.url, {"scopes": ["nope:read"]}, content_type="application/json"
        )
        self.assertEqual(res.status_code, 422)

    async def test_create_duplicate_scope(self):
        """Repeating a scope must not carry into the next scope's bit"""
        await self.async_client.aforce_login(self.user)
        data = {"scopes": ["org:read", "org:read"]}
        res = await self.async_client.post(
            self.url, data, content_type="application/json"
        )
        self.assertEqual(res.json()["scopes"], ["org:read"])

    def test_scope_bits(self):
        """Stored tokens depend on each scope keeping its bit"""
        scopes = [
            "project:read",
            "project:write",
            "project:admin",
            "project:releases",
            "team:read",
            "team:write",
            "team:admin",
            "event:read",
            "event:write",
            "event:admin",
            "org:read",
            "org:write",
            "org:admin",
            "member:read",
            "member:write",
            "member:admin",
        ]
        for bit, scope in enumerate(scopes):
            with self.subTest(scope=scope):
                self.assertEqual(APIToken(scopes=1 << bit).get_scopes(), [scope])

    def test_add_permission_keeps_scopes(self):
        token = baker.make("api_tokens.APIToken", user=self.user)
        token.add_permission("event:read")
        token.add_permission("org:read")
        token.refresh_from_db()
        self.assertEqual(token.get_scopes(), ["event:read", "org:read"])

    def test_admin_change(self):
        token = baker.make("api_tokens.APIToken", user=self.user, scopes=1 << 7)
        self.client.force_login(
            baker.make("users.user", is_staff=True, is_superuser=True)
        )
        url = reverse("admin:api_tokens_apitoken_change", args=[token.pk])
        res = self.client.get(url)
        form = res.context["adminform"].form
        self.assertEqual(form["scopes"].value(), ["event:read"])

        data = {"user": self.user.pk, "scopes": ["org:read", "project:admin"]}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        token.refresh_from_db()
        self.assertEqual(token.get_scopes(), ["project:admin", "org:read"])

    async def test_list(self):
        await self.async_client.aforce_login(self.user)
        api_token = await baker.amake("api_tokens.APIToken", user=self.user)
        other_api_token = await baker.amake("api_tokens.APIToken")
        res = await self.async_client.get(self.url)
        self.assertContains(res, api_token.token)
        self.assertNotContains(res, other_api_token.token)

    async def test_destroy(self):
        await self.async_client.aforce_login(self.user)
        api_token = await baker.amake("api_tokens.APIToken", user=self.user)
        url = self.get_detail_url(api_token.id)
        self.assertTrue(await self.user.apitoken_set.aexists())
        res = await self.async_client.delete(url)
        self.assertEqual(res.status_code, 204)
        self.assertFalse(await self.user.apitoken_set.aexists())

        other_api_token = await baker.amake("api_tokens.APIToken")
        url = self.get_detail_url(other_api_token.id)
        res = await self.async_client.delete(url)
        self.assertEqual(res.status_code, 404)

    async def test_token_auth(self):
        """Token based auth should not be able to create it's own token"""
        organization = await baker.amake("organizations_ext.Organization")
        await organization.aadd_user(self.user)
        auth_token = await baker.amake("api_tokens.APIToken", user=self.user)

        auth_headers = {"HTTP_AUTHORIZATION": f"Bearer {auth_token.token}"}

        scope_name = "member:read"
        data = {"scopes": [scope_name]}
        res = await self.async_client.post(
            self.url, data, content_type="application/json", **auth_headers
        )
        self.assertEqual(res.status_code, 401)  # Was 403, might be better as 403

        res = await self.async_client.get(self.url, **auth_headers)
        self.assertEqual(res.status_code, 401)
