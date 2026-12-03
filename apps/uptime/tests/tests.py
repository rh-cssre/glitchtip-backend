import json
from datetime import UTC, datetime, timedelta
from unittest import mock

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core import mail
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from model_bakery import baker

from apps.alerts.models import ProjectAlert
from apps.organizations_ext.constants import OrganizationUserRole
from apps.projects.models import ProjectAlertStatus
from glitchtip.test_utils.aiohttp_mock import mock_aiohttp
from glitchtip.test_utils.test_case import GlitchTipTestCaseMixin

from ..constants import MonitorCheckReason, MonitorType
from ..email import MonitorEmail
from ..models import Monitor, MonitorCheck
from ..tasks import dispatch_checks, save_monitor_checks, send_monitor_notification
from ..utils import fetch_all
from ..webhooks import send_uptime_as_webhook


class UptimeTestCase(GlitchTipTestCaseMixin, TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from glitchtip.partition_manager import PartitionManager

        # Create partitions for 2020-01-01 to 2020-01-07 to cover test data
        manager = PartitionManager()
        start_date = datetime(2020, 1, 1, tzinfo=UTC)
        end_date = start_date + timedelta(days=7)
        manager.create_partitions_for_date_range(
            parent_table="uptime_monitorcheck",
            start_date=start_date,
            end_date=end_date,
            partition_interval="DAY",
            key_type="uuid7",
        )

    def create_user_and_project(self):
        self.create_logged_in_user()

    @mock.patch("apps.uptime.tasks.perform_checks")
    def test_dispatch_checks(self, mocked):
        mocked.aenqueue = mock.AsyncMock()
        test_url = "https://example.com"
        with freeze_time("2020-01-01"):
            mon1 = baker.make(
                Monitor, url=test_url, monitor_type=MonitorType.GET, interval=60
            )
            baker.make(Monitor, url=test_url, monitor_type=MonitorType.GET, interval=60)
            baker.make(MonitorCheck, monitor=mon1, organization=mon1.organization)

        # Run through a full interval to ensure we hit the monitors
        async def run_loop():
            for _ in range(60):
                await dispatch_checks.func()

        async_to_sync(run_loop)()

        self.assertGreaterEqual(mocked.aenqueue.call_count, 1)

    @mock_aiohttp()
    def test_fetch_all(self, mocked):
        test_url = "https://example.com"
        mocked.get(test_url, status=200)
        mon1 = baker.make(Monitor, url=test_url, monitor_type=MonitorType.GET)
        mocked.get(test_url, status=200)
        monitors = list(Monitor.objects.all().values())
        results = async_to_sync(fetch_all)(monitors)
        self.assertEqual(results[0]["id"], mon1.pk)
        # fetch() returns the monitor whatever happens, so without this the
        # scripted response is never actually asserted on.
        self.assertTrue(results[0]["is_up"])

    @mock_aiohttp()
    def test_monitor_checks_integration(self, mocked):
        test_url = "https://example.com"
        mocked.get(test_url, status=200)
        with freeze_time("2020-01-01"):
            mon = baker.make(
                Monitor, url=test_url, monitor_type=MonitorType.GET, interval=60
            )
        self.assertEqual(mon.checks.count(), 1)

        mocked.get(test_url, status=200, repeat=True)
        with freeze_time("2020-01-01"):

            async def run_loop():
                for _ in range(60):
                    await dispatch_checks.func()

            async_to_sync(run_loop)()
        self.assertEqual(mon.checks.count(), 2)

        # Ensure it runs again in the next interval
        with freeze_time("2020-01-02"):
            async_to_sync(run_loop)()
        self.assertEqual(mon.checks.count(), 3)

    def test_is_change_baseline_after_pruning(self):
        """When partition retention prunes all is_change=True records,
        the next check should be marked is_change=True to establish a baseline."""
        with freeze_time("2020-01-01"):
            mon = baker.make(
                Monitor, url="https://example.com", monitor_type=MonitorType.GET
            )
        # Simulate post-pruning: only is_change=False checks remain. Written a
        # minute earlier than the check below -- a check's identity carries its
        # timestamp, so two checks minted in the same millisecond have no
        # defined order. Real monitors are at least a second apart.
        with freeze_time("2020-01-01 00:00:00"):
            baker.make(
                MonitorCheck,
                monitor=mon,
                organization=mon.organization,
                is_up=True,
                is_change=False,
            )

        # Run save_monitor_checks with a result that matches current state
        # (is_up=True, latest_is_up=True, last_change=None)
        result = {
            "id": mon.id,
            "organization_id": mon.organization_id,
            "is_up": True,
            "latest_is_up": True,
            "last_change": None,
            "monitor_type": MonitorType.GET,
        }
        with freeze_time("2020-01-01 00:01:00"):
            async_to_sync(save_monitor_checks)([result], timezone.now())

        # The new check should have is_change=True (baseline)
        latest_check = mon.checks.order_by("-id").first()
        self.assertTrue(latest_check.is_change)

    @mock_aiohttp()
    def test_expected_response(self, mocked):
        test_url = "https://example.com"

        mocked.get(test_url, status=200, body="Status: OK")
        monitor = baker.make(
            Monitor,
            name=test_url,
            url=test_url,
            expected_body="OK",
            monitor_type=MonitorType.GET,
        )
        check = monitor.checks.first()
        self.assertTrue(check.is_up)

        mocked.get(test_url, status=200, body="Status: Failure")
        monitor = baker.make(
            Monitor,
            name=test_url,
            url=test_url,
            expected_body="OK",
            monitor_type=MonitorType.GET,
        )
        check = monitor.checks.first()
        self.assertFalse(check.is_up)
        # The payload is saved only on a state change; a body mismatch needs no
        # facts of its own, because the expected text is on the monitor.
        self.assertEqual(check.data["payload"], "Status: Failure")
        self.assertNotIn("failure", check.data)
        self.assertEqual(
            check.get_reason_text(),
            'Expected response not found: Expected text "OK" was not found in '
            "the response body",
        )

    @mock_aiohttp()
    def test_status_reason_detail(self, mocked):
        test_url = "https://example.com"
        mocked.get(test_url, status=503)
        monitor = baker.make(
            Monitor, name=test_url, url=test_url, monitor_type=MonitorType.GET
        )
        check = monitor.checks.first()
        self.assertFalse(check.is_up)
        self.assertEqual(check.reason, MonitorCheckReason.STATUS)
        # Only the status the monitor did not expect is stored; the sentence is
        # built from it and the monitor's own expected_status.
        self.assertEqual(check.data, {"failure": {"status": 503}})
        self.assertEqual(
            check.get_reason_text(),
            "Wrong status code: Received HTTP 503, expected 200",
        )

    @mock_aiohttp()
    def test_failure_facts_saved_on_every_failing_check(self, mocked):
        """Unlike the body payload, the facts are not limited to state changes."""
        test_url = "https://example.com"
        mocked.get(test_url, status=500, repeat=True)
        with freeze_time("2020-01-01"):
            monitor = baker.make(
                Monitor,
                name=test_url,
                url=test_url,
                monitor_type=MonitorType.GET,
                interval=60,
            )

            async def run_loop():
                for _ in range(60):
                    await dispatch_checks.func()

            async_to_sync(run_loop)()

        checks = list(monitor.checks.all())
        self.assertGreaterEqual(len(checks), 2)
        for check in checks:
            self.assertFalse(check.is_up)
            self.assertEqual(check.data["failure"], {"status": 500})

    @mock_aiohttp()
    def test_monitor_notifications(self, mocked):
        self.create_user_and_project()
        test_url = "https://example.com"
        webhook_url = "https://webhook.example.com"
        mocked.get(test_url, status=200)
        with freeze_time("2020-01-01"):
            baker.make(
                Monitor,
                name=test_url,
                url=test_url,
                monitor_type=MonitorType.GET,
                project=self.project,
            )
            baker.make(
                "alerts.AlertRecipient",
                alert__uptime=True,
                alert__project=self.project,
                recipient_type="email",
            )
            baker.make(
                "alerts.AlertRecipient",
                alert__uptime=True,
                alert__project=self.project,
                recipient_type="webhook",
                url=webhook_url,
            )

        mocked.get(test_url, status=500)
        mocked.post(webhook_url, status=200)

        # We need to hit the tick that matches the monitor ID
        async def run_loop():
            for _ in range(60):
                await dispatch_checks.func()

        with freeze_time("2020-01-02"):
            async_to_sync(run_loop)()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("is down", mail.outbox[0].body)
        self.assertIn(
            "Reason: Wrong status code: Received HTTP 500, expected 200",
            mail.outbox[0].body,
        )
        self.assertEqual(mail.outbox[0].extra_headers["X-Mailer"], "GlitchTip")
        self.assertEqual(
            mail.outbox[0].extra_headers["X-GlitchTip-Project"], self.project.name
        )
        self.assertEqual(
            mail.outbox[0].extra_headers["X-GlitchTip-Organization"],
            self.project.organization.name,
        )
        self.assertEqual(
            mail.outbox[0].extra_headers["List-Id"],
            f"<{self.project.slug}.{self.project.organization.slug}.{settings.GLITCHTIP_URL.hostname}>",
        )

        mocked.get(test_url, status=500)
        with freeze_time("2020-01-03"):
            async_to_sync(run_loop)()
        self.assertEqual(len(mail.outbox), 1)

        mocked.get(test_url, status=200)
        mocked.post(webhook_url, status=200)
        with freeze_time("2020-01-04"):
            async_to_sync(run_loop)()
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("is back up", mail.outbox[1].body)
        # A recovery has no failure to explain.
        self.assertNotIn("Reason:", mail.outbox[1].body)

    def test_heartbeat_miss_email_reports_the_interval(self):
        """The one failure that records neither a reason nor any facts.

        Nothing was probed, so the whole sentence comes from the monitor.
        """
        self.create_user_and_project()
        monitor = baker.make(
            Monitor,
            monitor_type=MonitorType.HEARTBEAT,
            project=self.project,
            interval=300,
        )
        check = baker.make(
            MonitorCheck,
            monitor=monitor,
            organization=monitor.organization,
            is_up=False,
            reason=None,
            data=None,
        )
        MonitorEmail(
            pk=(check.id, check.organization_id), went_down=True, last_change=None
        ).send_email("recipient@example.com")
        self.assertIn(
            "Reason: No heartbeat received in the last 300 seconds",
            mail.outbox[0].body,
        )

    def _down_check(self):
        return baker.make(
            "uptime.MonitorCheck",
            monitor__monitor_type=MonitorType.GET,
            monitor__url="https://example.com",
            monitor__project=self.project,
            monitor__expected_status=200,
            is_up=False,
            reason=MonitorCheckReason.STATUS,
            data={"failure": {"status": 500}},
        )

    @mock.patch("aiohttp.ClientSession")
    def test_discord_webhook(self, MockSession):
        from apps.alerts.tests.test_webhooks import _mock_aiohttp_session

        mock_constructor, mock_post = _mock_aiohttp_session()
        MockSession.side_effect = mock_constructor

        self.create_user_and_project()
        webhook_url = "https://discord.com/api/webhooks/test/test"
        check = self._down_check()
        recipient = baker.make(
            "alerts.AlertRecipient", recipient_type="discord", url=webhook_url
        )
        async_to_sync(send_uptime_as_webhook)(recipient, check.pk, True, timezone.now())
        mock_post.assert_called_once()
        payload = json.dumps(mock_post.call_args.kwargs["json"])
        self.assertIn("Wrong status code: Received HTTP 500, expected 200", payload)
        self.assertIn("https://example.com", payload)

    @mock.patch("aiohttp.ClientSession")
    def test_slack_webhook_escapes_remote_error_text(self, MockSession):
        from apps.alerts.tests.test_webhooks import _mock_aiohttp_session

        mock_constructor, mock_post = _mock_aiohttp_session()
        MockSession.side_effect = mock_constructor

        self.create_user_and_project()
        # An exception message can quote the remote host, so it is untrusted.
        check = baker.make(
            "uptime.MonitorCheck",
            monitor__monitor_type=MonitorType.GET,
            monitor__url="https://example.com",
            monitor__project=self.project,
            is_up=False,
            reason=MonitorCheckReason.NETWORK,
            data={"failure": {"error": "<https://evil.example|Sign in>"}},
        )
        recipient = baker.make(
            "alerts.AlertRecipient",
            recipient_type="slack",
            url="https://hooks.slack.com/services/test",
        )
        async_to_sync(send_uptime_as_webhook)(recipient, check.pk, True, timezone.now())
        payload = mock_post.call_args.kwargs["json"]
        for text in (payload["text"], payload["blocks"][1]["text"]["text"]):
            self.assertIn("&lt;https://evil.example|Sign in&gt;", text)
            self.assertNotIn("<https://evil.example", text)

    @mock.patch("aiohttp.ClientSession")
    def test_googlechat_webhook_escapes_remote_error_text(self, MockSession):
        from apps.alerts.tests.test_webhooks import _mock_aiohttp_session

        mock_constructor, mock_post = _mock_aiohttp_session()
        MockSession.side_effect = mock_constructor

        self.create_user_and_project()
        check = baker.make(
            "uptime.MonitorCheck",
            monitor__monitor_type=MonitorType.GET,
            monitor__url="https://example.com",
            monitor__project=self.project,
            is_up=False,
            reason=MonitorCheckReason.UNKNOWN,
            data={"failure": {"error": '<a href="https://evil.example">Sign in</a>'}},
        )
        recipient = baker.make(
            "alerts.AlertRecipient",
            recipient_type="googlechat",
            url="https://chat.googleapis.com/v1/spaces/test",
        )
        async_to_sync(send_uptime_as_webhook)(recipient, check.pk, True, timezone.now())
        payload = json.dumps(mock_post.call_args.kwargs["json"])
        self.assertIn("&lt;a href=", payload)
        self.assertNotIn("<a href", payload)
        # Line breaks are the only markup the message carries.
        self.assertIn("<br>Reason:", payload)

    @mock.patch("aiohttp.ClientSession")
    def test_webhook_masks_monitor_url_credentials(self, MockSession):
        from apps.alerts.tests.test_webhooks import _mock_aiohttp_session

        mock_constructor, mock_post = _mock_aiohttp_session()
        MockSession.side_effect = mock_constructor

        self.create_user_and_project()
        check = self._down_check()
        Monitor.objects.filter(pk=check.monitor_id).update(
            url="https://user:secret@example.com/health"
        )
        recipient = baker.make(
            "alerts.AlertRecipient",
            recipient_type="webhook",
            url="https://webhook.example.com",
        )
        async_to_sync(send_uptime_as_webhook)(recipient, check.pk, True, timezone.now())
        payload = json.dumps(mock_post.call_args.kwargs["json"])
        self.assertIn("URL: https://***@example.com/health", payload)
        self.assertNotIn("secret", payload)

    @mock.patch("aiohttp.ClientSession")
    def test_generic_webhook_includes_reason(self, MockSession):
        from apps.alerts.tests.test_webhooks import _mock_aiohttp_session

        mock_constructor, mock_post = _mock_aiohttp_session()
        MockSession.side_effect = mock_constructor

        self.create_user_and_project()
        check = self._down_check()
        recipient = baker.make(
            "alerts.AlertRecipient",
            recipient_type="webhook",
            url="https://webhook.example.com",
        )
        async_to_sync(send_uptime_as_webhook)(recipient, check.pk, True, timezone.now())
        payload = json.dumps(mock_post.call_args.kwargs["json"])
        self.assertIn("The monitored site has gone down.", payload)
        self.assertIn("Wrong status code: Received HTTP 500, expected 200", payload)

        # A recovery stays a single clean line.
        mock_post.reset_mock()
        async_to_sync(send_uptime_as_webhook)(
            recipient, check.pk, False, timezone.now()
        )
        payload = json.dumps(mock_post.call_args.kwargs["json"])
        self.assertIn("The monitored site is back up.", payload)
        self.assertNotIn("Reason:", payload)

    @mock_aiohttp()
    def test_notification_default_scope(self, mocked):
        """Subscribe by default should not result in alert emails for non-team members"""
        self.create_user_and_project()
        test_url = "https://example.com"

        # user2 is an org member but not in a relevant team, should not receive alerts
        user2 = baker.make("users.user")
        org_user2 = self.organization.add_user(user2, OrganizationUserRole.MEMBER)
        team2 = baker.make("teams.Team", organization=self.organization)
        team2.members.add(org_user2)

        # user3 is in team3 which should receive alerts
        user3 = baker.make("users.user")
        org_user3 = self.organization.add_user(user3, OrganizationUserRole.MEMBER)
        self.team.members.add(org_user3)
        team3 = baker.make("teams.Team", organization=self.organization)
        team3.members.add(org_user3)
        team3.projects.add(self.project)

        baker.make(
            "alerts.AlertRecipient",
            alert__uptime=True,
            alert__project=self.project,
            recipient_type="email",
        )

        mocked.get(test_url, status=200)
        with freeze_time("2020-01-01"):
            baker.make(
                Monitor,
                name=test_url,
                url=test_url,
                monitor_type=MonitorType.GET,
                project=self.project,
            )

        mocked.get(test_url, status=500, repeat=True)
        # cache.set(UPTIME_COUNTER_KEY, 59)
        with freeze_time("2020-01-02"):

            async def run_loop():
                for _ in range(60):
                    await dispatch_checks.func()

            async_to_sync(run_loop)()
        self.assertNotIn(user2.email, mail.outbox[0].to)
        self.assertIn(user3.email, mail.outbox[0].to)
        self.assertEqual(len(mail.outbox[0].to), 2)

    @mock_aiohttp()
    def test_monitor_notification_environment_filter(self, mocked):
        """An alert limited to environments only covers monitors set to one of them"""
        self.create_user_and_project()
        test_url = "https://example.com"
        mocked.get(test_url, status=500)
        with freeze_time("2020-01-01"):
            monitor = baker.make(
                Monitor,
                name=test_url,
                url=test_url,
                monitor_type=MonitorType.GET,
                project=self.project,
                environment=baker.make("environments.Environment", name="staging"),
            )
            baker.make(
                "alerts.AlertRecipient",
                alert__uptime=True,
                alert__project=self.project,
                alert__environments=["production"],
                recipient_type="email",
            )
        check = monitor.checks.first()

        def notify():
            async_to_sync(send_monitor_notification.func)(
                monitor.id, [str(check.id), check.organization_id], True, None
            )

        notify()
        self.assertEqual(len(mail.outbox), 0)

        Monitor.objects.filter(id=monitor.id).update(
            environment=baker.make("environments.Environment", name="production")
        )
        notify()
        self.assertEqual(len(mail.outbox), 1)

        # A monitor with no environment cannot satisfy an environment filter
        Monitor.objects.filter(id=monitor.id).update(environment=None)
        notify()
        self.assertEqual(len(mail.outbox), 1)

        # Clearing the filter restores alerts for every monitor
        ProjectAlert.objects.update(environments=[])
        notify()
        self.assertEqual(len(mail.outbox), 2)

    @mock_aiohttp()
    def test_user_project_alert_scope(self, mocked):
        """User project alert should not result in alert emails for non-team members"""
        self.create_user_and_project()
        test_url = "https://example.com"
        baker.make(
            "alerts.AlertRecipient",
            alert__uptime=True,
            alert__project=self.project,
            recipient_type="email",
        )

        user2 = baker.make("users.user")
        self.organization.add_user(user2, OrganizationUserRole.MEMBER)

        baker.make(
            "projects.UserProjectAlert",
            user=user2,
            project=self.project,
            status=ProjectAlertStatus.ON,
        )

        mocked.get(test_url, status=200)
        with freeze_time("2020-01-01"):
            baker.make(
                Monitor,
                name=test_url,
                url=test_url,
                monitor_type=MonitorType.GET,
                project=self.project,
            )

        mocked.get(test_url, status=500, repeat=True)
        # cache.set(UPTIME_COUNTER_KEY, 59)
        with freeze_time("2020-01-02"):

            async def run_loop():
                for _ in range(60):
                    await dispatch_checks.func()

            async_to_sync(run_loop)()
        self.assertNotIn(user2.email, mail.outbox[0].to)

    def xtest_heartbeat(self):
        """
        Cannot run due to async code, it doesn't close the DB connection
        Run manually with --keepdb
        """
        self.create_user_and_project()
        with freeze_time("2020-01-01"):
            monitor = baker.make(
                Monitor,
                monitor_type=MonitorType.HEARTBEAT,
                project=self.project,
            )
            baker.make(
                "alerts.AlertRecipient",
                alert__uptime=True,
                alert__project=self.project,
                recipient_type="email",
            )
            url = reverse(
                "api:heartbeat_check",
                kwargs={
                    "organization_slug": monitor.organization.slug,
                    "endpoint_id": monitor.endpoint_id,
                },
            )
            self.assertFalse(monitor.checks.exists())
            self.client.post(url)
            self.assertTrue(monitor.checks.filter(is_up=True).exists())
            async_to_sync(dispatch_checks.func)()
        self.assertTrue(monitor.checks.filter(is_up=True).exists())
        self.assertEqual(len(mail.outbox), 0)

        # cache.set(UPTIME_COUNTER_KEY, 59)
        with freeze_time("2020-01-02"):

            async def run_loop():
                for _ in range(60):
                    await dispatch_checks.func()

            async_to_sync(run_loop)()
        self.assertEqual(len(mail.outbox), 1)

        # cache.set(UPTIME_COUNTER_KEY, 59)
        with freeze_time("2020-01-03"):
            async_to_sync(run_loop)()  # Still down
        self.assertEqual(len(mail.outbox), 1)

        # cache.set(UPTIME_COUNTER_KEY, 59)
        with freeze_time("2020-01-04"):
            self.client.post(url)  # Back up
        self.assertEqual(len(mail.outbox), 2)

    def test_heartbeat_grace_period(self):
        # Don't alert users when heartbeat check has never come in
        self.create_user_and_project()
        baker.make(Monitor, monitor_type=MonitorType.HEARTBEAT, project=self.project)
        async_to_sync(dispatch_checks.func)()
        self.assertEqual(len(mail.outbox), 0)

    def test_cached_fields_updated_on_save_monitor_checks(self):
        """cached_is_up and cached_last_change update after save_monitor_checks"""
        with freeze_time("2020-01-01"):
            mon = baker.make(
                Monitor, url="https://example.com", monitor_type=MonitorType.GET
            )
        self.assertIsNone(mon.cached_is_up)
        self.assertIsNone(mon.cached_last_change)

        now = datetime(2020, 1, 1, 12, 0, tzinfo=UTC)
        result = {
            "id": mon.id,
            "organization_id": mon.organization_id,
            "is_up": True,
            "latest_is_up": None,
            "last_change": None,
            "monitor_type": MonitorType.GET,
        }
        with freeze_time("2020-01-01"):
            async_to_sync(save_monitor_checks)([result], now)

        mon.refresh_from_db()
        self.assertTrue(mon.cached_is_up)
        self.assertEqual(mon.cached_last_change, now)

    def test_cached_fields_updated_on_state_change(self):
        """cached_last_change updates when is_up state changes"""
        with freeze_time("2020-01-01"):
            mon = baker.make(
                Monitor, url="https://example.com", monitor_type=MonitorType.GET
            )

        first_now = datetime(2020, 1, 1, 12, 0, tzinfo=UTC)
        result = {
            "id": mon.id,
            "organization_id": mon.organization_id,
            "is_up": True,
            "latest_is_up": None,
            "last_change": None,
            "monitor_type": MonitorType.GET,
        }
        with freeze_time("2020-01-01"):
            async_to_sync(save_monitor_checks)([result], first_now)

        mon.refresh_from_db()
        self.assertTrue(mon.cached_is_up)
        self.assertEqual(mon.cached_last_change, first_now)

        # Now simulate going down
        second_now = datetime(2020, 1, 2, 12, 0, tzinfo=UTC)
        result2 = {
            "id": mon.id,
            "organization_id": mon.organization_id,
            "is_up": False,
            "latest_is_up": True,
            "last_change": first_now,
            "monitor_type": MonitorType.GET,
        }
        with freeze_time("2020-01-02"):
            async_to_sync(save_monitor_checks)([result2], second_now)

        mon.refresh_from_db()
        self.assertFalse(mon.cached_is_up)
        self.assertEqual(mon.cached_last_change, second_now)

    def test_cached_fields_preserved_when_no_change(self):
        """cached_last_change is preserved when is_up state doesn't change"""
        with freeze_time("2020-01-01"):
            mon = baker.make(
                Monitor, url="https://example.com", monitor_type=MonitorType.GET
            )

        first_now = datetime(2020, 1, 1, 12, 0, tzinfo=UTC)
        result = {
            "id": mon.id,
            "organization_id": mon.organization_id,
            "is_up": True,
            "latest_is_up": None,
            "last_change": None,
            "monitor_type": MonitorType.GET,
        }
        with freeze_time("2020-01-01"):
            async_to_sync(save_monitor_checks)([result], first_now)

        # Same state, no change
        second_now = datetime(2020, 1, 2, 12, 0, tzinfo=UTC)
        result2 = {
            "id": mon.id,
            "organization_id": mon.organization_id,
            "is_up": True,
            "latest_is_up": True,
            "last_change": first_now,
            "monitor_type": MonitorType.GET,
        }
        with freeze_time("2020-01-02"):
            async_to_sync(save_monitor_checks)([result2], second_now)

        mon.refresh_from_db()
        self.assertTrue(mon.cached_is_up)
        # last_change should stay at first_now since no state change
        self.assertEqual(mon.cached_last_change, first_now)

    @mock.patch("apps.uptime.utils.asyncio.open_connection")
    def test_port_monitor(self, mocked):
        self.create_user_and_project()
        monitor = baker.make(
            Monitor,
            url="example.com:80",
            monitor_type=MonitorType.PORT,
            project=self.project,
        )
        mocked.assert_called_once()
        self.assertTrue(monitor.checks.filter(is_up=True).exists())

    def _down_result(self, mon, consecutive_down, threshold):
        return {
            "id": mon.id,
            "organization_id": mon.organization_id,
            "is_up": False,
            "latest_is_up": True,
            "last_change": datetime(2020, 1, 1, tzinfo=UTC),
            "cached_consecutive_down": consecutive_down,
            "confirmation_threshold": threshold,
            "monitor_type": MonitorType.GET,
        }

    def test_confirmation_threshold_below_does_not_flip_state(self):
        """A failure below confirmation_threshold counts toward the consecutive
        tally but leaves the official state up and sends no notification."""
        with freeze_time("2020-01-01"):
            mon = baker.make(
                Monitor,
                url="https://example.com",
                monitor_type=MonitorType.GET,
                confirmation_threshold=2,
            )
        now = datetime(2020, 1, 1, 12, 0, tzinfo=UTC)
        with freeze_time("2020-01-01"):
            async_to_sync(save_monitor_checks)([self._down_result(mon, 0, 2)], now)

        mon.refresh_from_db()
        self.assertTrue(mon.cached_is_up)  # still officially up
        self.assertEqual(mon.cached_consecutive_down, 1)
        # The raw failing check is still recorded, but it isn't a state change
        latest = mon.checks.order_by("-id").first()
        self.assertFalse(latest.is_up)
        self.assertFalse(latest.is_change)

    def test_confirmation_threshold_reached_flips_state(self):
        """The check that reaches confirmation_threshold flips state to down."""
        with freeze_time("2020-01-01"):
            mon = baker.make(
                Monitor,
                url="https://example.com",
                monitor_type=MonitorType.GET,
                confirmation_threshold=2,
            )
        now = datetime(2020, 1, 2, 12, 0, tzinfo=UTC)
        with freeze_time("2020-01-02"):
            async_to_sync(save_monitor_checks)([self._down_result(mon, 1, 2)], now)

        mon.refresh_from_db()
        self.assertFalse(mon.cached_is_up)
        self.assertEqual(mon.cached_consecutive_down, 2)
        self.assertEqual(mon.cached_last_change, now)
        latest = mon.checks.order_by("-id").first()
        self.assertTrue(latest.is_change)

    def test_consecutive_down_resets_on_success(self):
        """A successful check resets the consecutive-failure tally to zero
        without recording a state change (state was never confirmed down)."""
        with freeze_time("2020-01-01"):
            mon = baker.make(
                Monitor,
                url="https://example.com",
                monitor_type=MonitorType.GET,
                confirmation_threshold=2,
                cached_is_up=True,
                cached_consecutive_down=1,
            )
        now = datetime(2020, 1, 2, 12, 0, tzinfo=UTC)
        result = {
            "id": mon.id,
            "organization_id": mon.organization_id,
            "is_up": True,
            "latest_is_up": True,
            "last_change": datetime(2020, 1, 1, tzinfo=UTC),
            "cached_consecutive_down": 1,
            "confirmation_threshold": 2,
            "monitor_type": MonitorType.GET,
        }
        with freeze_time("2020-01-02"):
            async_to_sync(save_monitor_checks)([result], now)

        mon.refresh_from_db()
        self.assertTrue(mon.cached_is_up)
        self.assertEqual(mon.cached_consecutive_down, 0)

    def test_consecutive_down_capped_at_threshold(self):
        """A long-running outage keeps incrementing the tally; it must stop at
        confirmation_threshold so it never overflows the smallint column."""
        with freeze_time("2020-01-01"):
            mon = baker.make(
                Monitor,
                url="https://example.com",
                monitor_type=MonitorType.GET,
                confirmation_threshold=2,
                cached_is_up=False,
            )
        now = datetime(2020, 1, 2, 12, 0, tzinfo=UTC)
        # Already at the threshold and confirmed down; another failure must not
        # push the counter past the threshold.
        result = self._down_result(mon, 2, 2)
        result["latest_is_up"] = False
        with freeze_time("2020-01-02"):
            async_to_sync(save_monitor_checks)([result], now)

        mon.refresh_from_db()
        self.assertFalse(mon.cached_is_up)
        self.assertEqual(mon.cached_consecutive_down, 2)

    @mock_aiohttp()
    def test_confirmation_threshold_delays_notification(self, mocked):
        """With confirmation_threshold=2, no notification fires on the first
        failure; the second consecutive failure sends a single notification."""
        self.create_user_and_project()
        test_url = "https://example.com"
        mocked.get(test_url, status=200)
        with freeze_time("2020-01-01"):
            baker.make(
                Monitor,
                name=test_url,
                url=test_url,
                monitor_type=MonitorType.GET,
                project=self.project,
                confirmation_threshold=2,
            )
            baker.make(
                "alerts.AlertRecipient",
                alert__uptime=True,
                alert__project=self.project,
                recipient_type="email",
            )

        async def run_loop():
            for _ in range(60):
                await dispatch_checks.func()

        # First failure: below threshold, no notification yet
        mocked.get(test_url, status=500, repeat=True)
        with freeze_time("2020-01-02"):
            async_to_sync(run_loop)()
        self.assertEqual(len(mail.outbox), 0)

        # Second consecutive failure: threshold reached, notify once
        mocked.get(test_url, status=500, repeat=True)
        with freeze_time("2020-01-03"):
            async_to_sync(run_loop)()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("is down", mail.outbox[0].body)
