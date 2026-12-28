import json
from unittest import mock
from urllib.parse import urlparse

from django.core import mail
from django.core.cache import cache
from django.db import transaction
from django.http import HttpResponse
from django.test import TestCase, override_settings
from django.urls import clear_script_prefix, reverse, set_script_prefix
from django.utils.http import base36_to_int, int_to_base36
from model_bakery import baker

from .. import api
from ..constants import OrganizationUserRole
from ..invites import InvitationTokenGenerator
from ..models import OrganizationOwner, OrganizationUser


class OrganizationUsersTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = baker.make("users.user")
        cls.organization = baker.make(
            "organizations_ext.Organization",
            name="<a>No</a><script>HtmlInOrgName</script>",
        )
        cls.org_user = cls.organization.add_user(cls.user)
        baker.make("organizations_ext.OrganizationUser", user=cls.user, role=5)
        cls.members_url = reverse(
            "api:list_organization_members", args=[cls.organization.slug]
        )

    def setUp(self):
        self.client.force_login(self.user)
        self.async_client.force_login(self.user)

    def get_org_member_detail_url(self, organization_slug, pk):
        return reverse("api:get_organization_member", args=[organization_slug, pk])

    async def test_organization_members_list(self):
        res = await self.async_client.get(self.members_url)
        self.assertContains(res, self.user.email)
        data = res.json()
        self.assertNotIn("teams", data[0].keys())

    async def test_organization_members_email_field(self):
        """
        Org Member email should refer to the invited email before acceptance
        After acceptance, it should refer to the user's primary email address
        """
        url = self.get_org_member_detail_url(self.organization.slug, self.org_user.pk)
        res = await self.async_client.get(url)
        self.assertEqual(res.json()["email"], self.user.email)

    async def test_organization_team_members_list(self):
        team = await baker.amake("teams.Team", organization=self.organization)
        url = reverse(
            "api:list_team_organization_members",
            args=[self.organization.slug, team.slug],
        )
        res = await self.async_client.get(url)
        self.assertNotContains(res, self.user.email)

        await team.members.aadd(self.org_user)
        res = await self.async_client.get(url)
        self.assertContains(res, self.user.email)

    async def test_organization_members_detail(self):
        other_user = await baker.amake("users.user")
        other_organization = await baker.amake("organizations_ext.Organization")
        other_org_user = await other_organization.aadd_user(other_user)
        team = await baker.amake("teams.Team", organization=self.organization)
        await team.members.aadd(self.org_user)

        url = self.get_org_member_detail_url(self.organization.slug, self.org_user.pk)
        res = await self.async_client.get(url)
        self.assertContains(res, self.user.email)
        self.assertContains(res, team.slug)
        self.assertNotContains(res, other_user.email)

        url = self.get_org_member_detail_url(self.organization.slug, other_org_user.pk)
        res = await self.async_client.get(url)
        self.assertEqual(res.status_code, 404)

    async def test_organization_users_add_team_member(self):
        team = await baker.amake("teams.Team", organization=self.organization)
        url = (
            self.get_org_member_detail_url(self.organization.slug, self.org_user.pk)
            + f"teams/{team.slug}/"
        )

        self.assertEqual(await team.members.acount(), 0)
        res = await self.async_client.post(url)
        self.assertEqual(res.status_code, 201)
        self.assertEqual(await team.members.acount(), 1)

        res = await self.async_client.delete(url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(await team.members.acount(), 0)

    async def test_organization_users_add_self_team_member(self):
        team = await baker.amake("teams.Team", organization=self.organization)
        url = reverse(
            "api:add_member_to_team", args=[self.organization.slug, "me", team.slug]
        )

        self.assertEqual(await team.members.acount(), 0)
        res = await self.async_client.post(url)
        self.assertEqual(res.status_code, 201)
        self.assertEqual(await team.members.acount(), 1)

        res = await self.async_client.delete(url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(await team.members.acount(), 0)

    async def test_invite_email_urls_hold_base_path_once(self):
        """A worker renders the email with the default "/" script prefix, a request with BASE_PATH's."""
        self.addCleanup(clear_script_prefix)
        for script_prefix in ("/", "/glitchtip/"):
            with self.subTest(script_prefix=script_prefix):
                set_script_prefix(script_prefix)
                mail.outbox = []
                data = {
                    "email": f"new{len(script_prefix)}@example.com",
                    "orgRole": OrganizationUserRole.MANAGER.label.lower(),
                    "teamRoles": [],
                }
                with override_settings(
                    FORCE_SCRIPT_NAME="/glitchtip",
                    GLITCHTIP_URL=urlparse("https://example.com/glitchtip"),
                ):
                    await self.async_client.post(
                        self.members_url, data, content_type="application/json"
                    )
                email = mail.outbox[0]
                html = email.alternatives[0].content
                self.assertIn("https://example.com/glitchtip/accept/", email.body)
                self.assertIn('href="https://example.com/glitchtip/accept/', html)
                self.assertIn(
                    'src="https://example.com/glitchtip/static/images/logo.png"', html
                )

    async def test_organization_users_create_and_accept_invite(self):
        data = {
            "email": "new@example.com",
            "orgRole": OrganizationUserRole.MANAGER.label.lower(),
            "teamRoles": [],
        }
        res = await self.async_client.post(
            self.members_url, data, content_type="application/json"
        )
        self.assertTrue(res.json()["pending"])

        self.assertEqual(mail.outbox[0].extra_headers["X-Mailer"], "GlitchTip")

        body = mail.outbox[0].body
        html_content = mail.outbox[0].alternatives[0][0]
        self.assertFalse("<a>No</a><script>HtmlInOrgName</script>" in body)
        self.assertTrue("NoHtmlInOrgName" in body)
        self.assertFalse("<a>No</a><script>HtmlInOrgName</script>" in html_content)
        self.assertTrue("NoHtmlInOrgName" in html_content)
        body_split = body[body.find("http://localhost:8000/accept/") :].split("/")
        org_user_id = body_split[4]
        token = body_split[5]
        url = reverse("api:get_accept_invite", args=[org_user_id, token])

        # The emailed link opens the web app, which then calls the API.
        with mock.patch("glitchtip.views.render", return_value=HttpResponse("app")):
            res = await self.async_client.get(f"/accept/{org_user_id}/{token}/")
        self.assertContains(res, "app")

        # Check that we can determine organization name from GET request to accept invite endpoint
        await self.async_client.alogout()
        res = await self.async_client.get(url)
        self.assertContains(res, self.organization.name)

        user = await baker.amake("users.user")
        await self.async_client.aforce_login(user)
        data = {"acceptInvite": True}
        res = await self.async_client.post(url, data, content_type="application/json")
        self.assertContains(res, self.organization.name)
        self.assertFalse(res.json()["orgUser"]["pending"])
        self.assertTrue(
            await OrganizationUser.objects.filter(
                user=user, organization=self.organization
            ).aexists()
        )

        # An accepted invite link can't be viewed or reused by another account
        other_user = await baker.amake("users.user")
        await self.async_client.aforce_login(other_user)
        res = await self.async_client.get(url)
        self.assertEqual(res.status_code, 403)
        res = await self.async_client.post(url, data, content_type="application/json")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(
            (await OrganizationUser.objects.aget(pk=org_user_id)).user_id, user.id
        )

    def test_invite_token_does_not_open_another_invite(self):
        # Invite 12 at time T and invite 1 at time "2T" have the same digits.
        generator = InvitationTokenGenerator()
        token = generator.make_token(OrganizationUser(pk=12))
        shifted = int_to_base36(int(f"2{base36_to_int(token.split('-')[0])}"))
        forged = f"{shifted}-{token.split('-')[1]}"
        self.assertFalse(generator.check_token(OrganizationUser(pk=1), forged))
        self.assertTrue(generator.check_token(OrganizationUser(pk=12), token))

    async def test_organization_users_accept_invite_race(self):
        org_user = await OrganizationUser.objects.acreate(
            organization=self.organization,
            email="race@example.com",
            role=OrganizationUserRole.MEMBER,
        )
        token = InvitationTokenGenerator().make_token(org_user)
        url = reverse("api:accept_invite", args=[org_user.pk, token])
        winner, loser = await baker.amake("users.user", _quantity=2)
        # Both requests passed validate_token before the winner's write landed
        stale = await OrganizationUser.objects.aget(pk=org_user.pk)
        await OrganizationUser.objects.filter(pk=org_user.pk).aupdate(user=winner)

        await self.async_client.aforce_login(loser)
        with mock.patch.object(api, "validate_token", return_value=stale):
            res = await self.async_client.post(
                url, {"acceptInvite": True}, content_type="application/json"
            )
        self.assertEqual(res.status_code, 403)
        await org_user.arefresh_from_db()
        self.assertEqual(org_user.user_id, winner.id)

    async def test_organization_users_accept_invite_as_existing_member(self):
        # setUp logs in self.user, already a member of self.organization
        org_user = await OrganizationUser.objects.acreate(
            organization=self.organization,
            email="second-address@example.com",
            role=OrganizationUserRole.MEMBER,
        )
        token = InvitationTokenGenerator().make_token(org_user)
        url = reverse("api:accept_invite", args=[org_user.pk, token])

        res = await self.async_client.post(
            url, {"acceptInvite": True}, content_type="application/json"
        )
        self.assertEqual(res.status_code, 409)
        await org_user.arefresh_from_db()
        self.assertIsNone(org_user.user_id)

    @override_settings(
        EMAIL_INVITE_THROTTLE_COUNT=1,
        EMAIL_INVITE_REQUIRE_VERIFICATION=True,
    )
    async def test_organization_users_create_throttle(self):
        cache_key = f"email_invite_throttle_{self.user.id}"
        await cache.adelete(cache_key)
        data = {
            "email": "new@example.com",
            "orgRole": OrganizationUserRole.MANAGER.label.lower(),
            "teamRoles": [],
        }
        res = await self.async_client.post(
            self.members_url, data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 403)

        await self.user.emailaddress_set.acreate(email="new@example.com", verified=True)

        res = await self.async_client.post(
            self.members_url, data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 201)
        res = await self.async_client.post(
            self.members_url, data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 429)

        def test_org_name_url_chars_stripped(self):
            self.organization.name = "visit https://evilspam.com"
            self.organization.save()

            data = {
                "email": "new@example.com",
                "orgRole": OrganizationUserRole.MANAGER.label.lower(),
                "teamRoles": [],
            }
            self.client.post(self.members_url, data, content_type="application/json")

            self.assertEqual(mail.outbox[0].extra_headers["X-Mailer"], "GlitchTip")

            body = mail.outbox[0].body
            html_content = mail.outbox[0].alternatives[0][0]
            self.assertFalse("visit https://evilspam.com" in body)
            self.assertTrue("visit sevilspam" in body)
            self.assertFalse("visit https://evilspam.com" in html_content)
            self.assertTrue("visit sevilspam" in html_content)

    async def test_closed_user_registration(self):
        data = {
            "email": "new@example.com",
            "orgRole": OrganizationUserRole.MANAGER.label.lower(),
            "teamRoles": [],
        }

        with override_settings(ENABLE_USER_REGISTRATION=False):
            # Non-existing user cannot be invited
            res = await self.async_client.post(
                self.members_url, data, content_type="application/json"
            )
            self.assertEqual(res.status_code, 403)

            # Existing user can be invited
            self.user = await baker.amake("users.user", email="new@example.com")
            res = await self.async_client.post(
                self.members_url, data, content_type="application/json"
            )
            self.assertEqual(res.status_code, 201)

    def test_organization_users_invite_twice(self):
        """Don't allow inviting user who is already in the group.

        Kept synchronous: uses ``transaction.atomic()`` to contain the
        duplicate-insert error, which is a sync-only context manager.
        """
        data = {
            "email": "new@example.com",
            "orgRole": OrganizationUserRole.MANAGER.label.lower(),
            "teamRoles": [],
            "reinvite": False,
        }
        res = self.client.post(self.members_url, data, content_type="application/json")
        self.assertEqual(res.status_code, 201)
        with transaction.atomic():
            res = self.client.post(
                self.members_url, data, content_type="application/json"
            )
        self.assertEqual(res.status_code, 409)
        data["email"] = self.user.email
        res = self.client.post(self.members_url, data, content_type="application/json")
        self.assertEqual(res.status_code, 409)

    async def test_organization_users_create(self):
        team = await baker.amake("teams.Team", organization=self.organization)
        data = {
            "email": "new@example.com",
            "orgRole": OrganizationUserRole.MANAGER.label.lower(),
            "teamRoles": [{"teamSlug": team.slug}],
        }
        res = await self.async_client.post(
            self.members_url, json.dumps(data), content_type="application/json"
        )
        self.assertContains(res, data["email"], status_code=201)
        self.assertEqual(res.json()["role"], "manager")
        self.assertTrue(
            await OrganizationUser.objects.filter(
                organization=self.organization,
                email=data["email"],
                user=None,
                role=OrganizationUserRole.MANAGER,
            ).aexists()
        )
        self.assertTrue(await team.members.aexists())
        self.assertEqual(len(mail.outbox), 1)

    async def test_organization_users_create_and_accept(self):
        data = {
            "email": "new@example.com",
            "orgRole": OrganizationUserRole.MANAGER.label.lower(),
            "teamRoles": [],
        }
        await self.async_client.post(
            self.members_url, data, content_type="application/json"
        )

        self.assertEqual(mail.outbox[0].extra_headers["X-Mailer"], "GlitchTip")

        body = mail.outbox[0].body
        body[body.find("http://localhost:8000/accept/") :].split("/")[4]

    async def test_organization_users_create_without_permissions(self):
        """Admin cannot add users to org"""
        other_user = await baker.amake("users.user")
        await self.organization.aadd_user(other_user, role=OrganizationUserRole.MANAGER)
        self.org_user.role = OrganizationUserRole.ADMIN
        await self.org_user.asave()
        data = {
            "email": "new@example.com",
            "orgRole": OrganizationUserRole.MANAGER.label.lower(),
            "teamRoles": [],
        }
        res = await self.async_client.post(
            self.members_url, data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 403)

    async def test_organization_users_create_without_org_specific_permissions(self):
        """
        Ensure queryset with role_required checks the correct organization user's role.
        """

        organization_2 = await baker.amake("organizations_ext.Organization")
        org_2_user = await organization_2.aadd_user(self.user)
        org_2_user.role = OrganizationUserRole.ADMIN
        await org_2_user.asave()

        data = {
            "email": "new@example.com",
            "orgRole": OrganizationUserRole.MANAGER.label.lower(),
            "teamRoles": [],
        }
        url = reverse("api:list_organization_members", args=[organization_2.slug])
        res = await self.async_client.post(url, data, content_type="application/json")
        self.assertEqual(res.status_code, 403)

        org_2_user.role = OrganizationUserRole.MANAGER
        await org_2_user.asave()

        res = await self.async_client.post(url, data, content_type="application/json")
        self.assertTrue(
            await OrganizationUser.objects.filter(
                organization=organization_2,
                email=data["email"],
                user=None,
                role=OrganizationUserRole.MANAGER,
            ).aexists()
        )

    async def test_organization_users_reinvite(self):
        other_user = await baker.amake("users.user")
        await baker.amake(
            "organizations_ext.OrganizationUser",
            email=other_user.email,
            organization=self.organization,
        )

        data = {
            "email": other_user.email,
            "orgRole": OrganizationUserRole.MANAGER.label.lower(),
            "teamRoles": [],
        }
        res = await self.async_client.post(
            self.members_url, data, content_type="application/json"
        )
        self.assertContains(res, other_user.email, status_code=201)
        self.assertTrue(len(mail.outbox))

    async def test_organization_users_update(self):
        other_user = await baker.amake("users.user")
        other_org_user = await self.organization.aadd_user(other_user)

        url = self.get_org_member_detail_url(self.organization.slug, other_org_user.pk)

        new_role = OrganizationUserRole.ADMIN
        data = {"orgRole": new_role.label.lower(), "teamRoles": []}
        res = await self.async_client.put(url, data, content_type="application/json")
        self.assertContains(res, other_user.email)
        self.assertTrue(
            await OrganizationUser.objects.filter(
                organization=self.organization, role=new_role, user=other_user
            ).aexists()
        )

    async def test_organization_users_update_ownerless_org(self):
        """Do not allow ownerless organizations"""
        url = self.get_org_member_detail_url(self.organization.slug, self.org_user.pk)
        data = {"orgRole": OrganizationUserRole.MEMBER.label.lower(), "teamRoles": []}
        res = await self.async_client.put(url, data, content_type="application/json")
        self.assertEqual(res.status_code, 422)

    async def test_organization_users_update_without_permissions(self):
        self.org_user.role = OrganizationUserRole.ADMIN
        await self.org_user.asave()
        other_user = await baker.amake("users.user")
        other_org_user = await self.organization.aadd_user(other_user)

        url = self.get_org_member_detail_url(self.organization.slug, other_org_user.pk)

        new_role = OrganizationUserRole.ADMIN
        data = {"orgRole": new_role.label.lower(), "teamRoles": []}
        res = await self.async_client.put(url, data, content_type="application/json")
        self.assertEqual(res.status_code, 403)

    async def test_organization_users_delete(self):
        other_user = await baker.amake("users.user")
        other_org_user = await self.organization.aadd_user(other_user)

        url = self.get_org_member_detail_url(self.organization.slug, other_org_user.pk)

        res = await self.async_client.delete(url)
        self.assertEqual(res.status_code, 204)
        self.assertEqual(
            await other_user.organizations_ext_organizationuser.acount(), 0
        )

        url = self.get_org_member_detail_url(self.organization.slug, self.org_user.pk)
        res = await self.async_client.delete(url)
        self.assertEqual(
            res.status_code,
            400,
            "Org owner should not be able to remove themselves from org",
        )

        third_user = await baker.amake("users.user")
        third_org_user = await self.organization.aadd_user(third_user)
        change_ownership_url = (
            self.get_org_member_detail_url(self.organization.slug, third_org_user.pk)
            + "set_owner/"
        )
        await self.async_client.post(change_ownership_url)

        res = await self.async_client.delete(url)
        self.assertEqual(
            res.status_code,
            204,
            "Can remove self after transferring ownership",
        )

    async def test_organization_users_delete_primary_owner(self):
        """A co-owner can't remove the designated owner, which would delete the
        OrganizationOwner record with it."""
        co_owner = await baker.amake("users.user")
        await self.organization.aadd_user(co_owner, role=OrganizationUserRole.OWNER)
        await self.async_client.aforce_login(co_owner)

        url = self.get_org_member_detail_url(self.organization.slug, self.org_user.pk)
        res = await self.async_client.delete(url)
        self.assertContains(res, "Transfer ownership first.", status_code=400)
        self.assertTrue(
            await OrganizationOwner.objects.filter(
                organization=self.organization, organization_user=self.org_user
            ).aexists()
        )

    async def test_organization_users_delete_without_permissions(self):
        self.org_user.role = OrganizationUserRole.ADMIN
        await self.org_user.asave()
        other_user = await baker.amake("users.user")
        other_org_user = await self.organization.aadd_user(other_user)

        url = self.get_org_member_detail_url(self.organization.slug, other_org_user.pk)

        res = await self.async_client.delete(url)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(
            await other_user.organizations_ext_organizationuser.acount(), 1
        )

    async def test_organization_users_delete_self(self):
        other_user = await baker.amake("users.user")
        other_org_user = await self.organization.aadd_user(other_user)

        await self.async_client.aforce_login(other_user)

        url = self.get_org_member_detail_url(self.organization.slug, other_org_user.pk)

        res = await self.async_client.delete(url)
        self.assertEqual(res.status_code, 204)
        self.assertEqual(
            await other_user.organizations_ext_organizationuser.acount(), 0
        )

    async def test_manager_role_ceiling(self):
        """A manager can't grant owner, or change or remove an owner."""
        self.org_user.role = OrganizationUserRole.MANAGER
        await self.org_user.asave()
        owner = await self.organization.aadd_user(
            await baker.amake("users.user"), role=OrganizationUserRole.OWNER
        )
        member = await self.organization.aadd_user(await baker.amake("users.user"))
        own_url = self.get_org_member_detail_url(
            self.organization.slug, self.org_user.pk
        )
        owner_url = self.get_org_member_detail_url(self.organization.slug, owner.pk)
        member_url = self.get_org_member_detail_url(self.organization.slug, member.pk)

        def role(value):
            return {"orgRole": value.label.lower(), "teamRoles": []}

        def invite(value):
            return {"email": f"{value.label.lower()}@example.com", **role(value)}

        for name, method, url, data, status in (
            (
                "invite owner",
                "post",
                self.members_url,
                invite(OrganizationUserRole.OWNER),
                403,
            ),
            (
                "invite manager",
                "post",
                self.members_url,
                invite(OrganizationUserRole.MANAGER),
                201,
            ),
            ("promote self", "put", own_url, role(OrganizationUserRole.OWNER), 403),
            ("demote owner", "put", owner_url, role(OrganizationUserRole.MEMBER), 403),
            (
                "promote member",
                "put",
                member_url,
                role(OrganizationUserRole.MANAGER),
                200,
            ),
            ("remove owner", "delete", owner_url, None, 403),
        ):
            with self.subTest(name):
                send = getattr(self.async_client, method)
                kwargs = {"content_type": "application/json"} if data else {}
                res = await send(url, data, **kwargs) if data else await send(url)
                self.assertEqual(res.status_code, status)

        await owner.arefresh_from_db()
        await self.org_user.arefresh_from_db()
        self.assertEqual(owner.role, OrganizationUserRole.OWNER)
        self.assertEqual(self.org_user.role, OrganizationUserRole.MANAGER)
        self.assertFalse(
            await OrganizationUser.objects.filter(email="owner@example.com").aexists()
        )

    async def test_organization_members_set_owner(self):
        other_user = await baker.amake("users.user")
        other_org_user = await self.organization.aadd_user(other_user)
        random_org_user = await baker.amake("organizations_ext.OrganizationUser")

        url = reverse(
            "api:set_organization_owner",
            args=[self.organization.slug, random_org_user.pk],
        )
        res = await self.async_client.post(url)
        self.assertEqual(
            res.status_code, 404, "Don't set random unrelated users as owner"
        )

        url = (
            self.get_org_member_detail_url(self.organization.slug, other_org_user.pk)
            + "set_owner/"
        )
        res = await self.async_client.post(url)
        self.assertTrue(
            res.json()["isOwner"], "Current owner may set another org member as owner"
        )

        url = reverse(
            "api:set_organization_owner",
            args=[self.organization.slug, self.org_user.pk],
        )
        url = (
            self.get_org_member_detail_url(self.organization.slug, self.org_user.pk)
            + "set_owner/"
        )
        self.org_user.role = OrganizationUserRole.MANAGER
        await self.org_user.asave()
        res = await self.async_client.post(url)
        self.assertEqual(
            res.status_code, 403, "Can't set self as owner with only manager role"
        )

        self.org_user.role = OrganizationUserRole.OWNER
        await self.org_user.asave()
        res = await self.async_client.post(url)
        self.assertTrue(res.json()["isOwner"], "Owner role may set org member as owner")
        self.assertEqual(await self.organization.owners.acount(), 1)

    async def test_organization_members_set_owner_as_designated_owner(self):
        """
        The designated OrganizationOwner may transfer ownership even without
        the owner role; set_owner moves the owner record, not the role.
        """
        other_user = await baker.amake("users.user")
        other_org_user = await self.organization.aadd_user(other_user)
        await self.organization.achange_owner(other_org_user)
        other_org_user.role = OrganizationUserRole.MANAGER
        await other_org_user.asave()
        await self.async_client.aforce_login(other_user)

        url = (
            self.get_org_member_detail_url(self.organization.slug, self.org_user.pk)
            + "set_owner/"
        )
        res = await self.async_client.post(url)
        self.assertTrue(
            res.json()["isOwner"],
            "Designated owner may transfer ownership without the owner role",
        )
