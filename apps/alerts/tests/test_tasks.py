import json
from datetime import timedelta

from django.conf import settings
from django.core import mail
from django.tasks import task_backends
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from model_bakery import baker

from apps.issue_events.models import EventStatus, Issue, IssueIndex
from apps.organizations_ext.constants import OrganizationUserRole
from apps.projects.models import ProjectAlertStatus
from glitchtip.test_utils.test_case import (
    GlitchTipTestCase,
    GlitchTipTransactionTestCase,
)

from ..models import Notification
from ..tasks import process_event_alerts


def make_events(issue, **kwargs):
    """Make events for issue, moving its last_seen forward as ingest does."""
    baker.make(
        "issue_events.IssueEvent",
        issue=issue,
        organization=issue.project.organization,
        **kwargs,
    )
    IssueIndex.objects.filter(issue=issue).update(last_seen=timezone.now())


class AlertTestCase(GlitchTipTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.create_user_and_project()
        self.now = timezone.now()

    def test_alerts(self):
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=10,
            quantity=10,
        )

        issue = baker.make("issue_events.Issue", project=self.project)
        baker.make(
            "issue_events.IssueEvent",
            issue=issue,
            organization=issue.project.organization,
        )

        # Not sufficient events to create alert
        process_event_alerts.call()
        self.assertEqual(Notification.objects.count(), 0)

        baker.make(
            "issue_events.IssueEvent",
            issue=issue,
            organization=issue.project.organization,
            _quantity=9,
        )

        process_event_alerts.call()
        self.assertEqual(Notification.objects.count(), 1)

        # Notifications have a cooldown time equal to alert timespan
        process_event_alerts.call()
        self.assertEqual(Notification.objects.count(), 1)

        # Notifications should not happen again for same issue
        with freeze_time(self.now + timedelta(minutes=11)):
            baker.make(
                "issue_events.IssueEvent",
                issue=issue,
                organization=issue.project.organization,
                _quantity=10,
            )
            process_event_alerts.call()
        self.assertEqual(Notification.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_alerts_environment_filter(self):
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=10,
            quantity=2,
            environments=["production"],
        )
        issue = baker.make("issue_events.Issue", project=self.project)

        # Events from other environments must not count towards the quantity,
        # even in numbers that would trip the alert on their own.
        baker.make(
            "issue_events.IssueEvent",
            issue=issue,
            organization=issue.project.organization,
            tags={"environment": "development"},
            _quantity=5,
        )
        # Neither may events that carry no environment tag at all.
        baker.make(
            "issue_events.IssueEvent",
            issue=issue,
            organization=issue.project.organization,
            tags={},
            _quantity=5,
        )
        process_event_alerts.call()
        self.assertEqual(Notification.objects.count(), 0)

        baker.make(
            "issue_events.IssueEvent",
            issue=issue,
            organization=issue.project.organization,
            tags={"environment": "production"},
            _quantity=2,
        )
        process_event_alerts.call()
        self.assertEqual(Notification.objects.count(), 1)

    def test_alerts_multiple_environments(self):
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=10,
            quantity=2,
            environments=["production", "staging"],
        )
        issue = baker.make("issue_events.Issue", project=self.project)

        # One event in each selected environment adds up to the quantity
        for environment in ["production", "staging"]:
            baker.make(
                "issue_events.IssueEvent",
                issue=issue,
                organization=issue.project.organization,
                tags={"environment": environment},
            )
        process_event_alerts.call()
        self.assertEqual(Notification.objects.count(), 1)

    def test_alerts_empty_environments_matches_all(self):
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=10,
            quantity=2,
            environments=[],
        )
        issue = baker.make("issue_events.Issue", project=self.project)
        for environment in ["development", "production"]:
            baker.make(
                "issue_events.IssueEvent",
                issue=issue,
                organization=issue.project.organization,
                tags={"environment": environment},
            )
        process_event_alerts.call()
        self.assertEqual(Notification.objects.count(), 1)

    def test_multiple_alerts(self):
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=10,
            quantity=1,
        )
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=10,
            quantity=2,
        )

        issue1 = baker.make("issue_events.Issue", project=self.project)
        baker.make(
            "issue_events.IssueEvent",
            issue=issue1,
            organization=issue1.project.organization,
        )

        process_event_alerts.call()
        self.assertEqual(Notification.objects.count(), 1)

        issue2 = baker.make("issue_events.Issue", project=self.project)
        baker.make(
            "issue_events.IssueEvent",
            issue=issue2,
            organization=issue2.project.organization,
            _quantity=2,
        )

        process_event_alerts.call()
        # Trigger both alerts, as both meet criteria, total of 3
        self.assertEqual(Notification.objects.count(), 3)

    def test_alert_timing(self):
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=10,
            quantity=10,
        )
        issue = baker.make("issue_events.Issue", project=self.project)

        # time 0: 4 events
        # time 5: 4 more events (8 total)
        # time 11: 4 more events (12 total)
        make_events(issue, _quantity=4)
        with freeze_time(self.now + timedelta(minutes=5)):
            make_events(issue, _quantity=4)
            process_event_alerts.call()
        with freeze_time(self.now + timedelta(minutes=11)):
            make_events(issue, _quantity=4)
            process_event_alerts.call()

        # Not sufficient rate of events to trigger alert.
        self.assertEqual(Notification.objects.count(), 0)

        # time 12: 4 more events (16 total, 12 in past 10 minutes)
        with freeze_time(self.now + timedelta(minutes=12)):
            make_events(issue, _quantity=4)
            process_event_alerts.call()
        self.assertEqual(Notification.objects.count(), 1)

    def test_alert_window_ends_at_newest_event(self):
        """However late a run is, it judges the events in the timespan that ends
        at the issue's newest event."""
        cases = [
            # (event times, run time, quantity, alerts). Seconds after a run.
            ([0.3], 60.8, 1, 1),  # Next run is 60.5 s after the event
            ([0, 30], 150, 2, 1),  # Run is late
            ([0, 90], 150, 2, 0),  # Events are further apart than the timespan
        ]
        for event_times, run_time, quantity, alerts in cases:
            with self.subTest(event_times=event_times, run_time=run_time):
                project = baker.make("projects.Project", organization=self.organization)
                baker.make(
                    "alerts.ProjectAlert",
                    project=project,
                    timespan_minutes=1,
                    quantity=quantity,
                )
                issue = baker.make("issue_events.Issue", project=project)
                with freeze_time(self.now):
                    process_event_alerts.call()
                for event_time in event_times:
                    with freeze_time(self.now + timedelta(seconds=event_time)):
                        make_events(issue)
                with freeze_time(self.now + timedelta(seconds=run_time)):
                    process_event_alerts.call()
                self.assertEqual(
                    Notification.objects.filter(project_alert__project=project).count(),
                    alerts,
                )

    def test_alert_window_is_per_issue(self):
        """Each issue's window ends at its own newest event, not the oldest
        candidate's."""
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=1,
            quantity=2,
        )
        quiet_issue, issue = baker.make(
            "issue_events.Issue", project=self.project, _quantity=2
        )
        for event_issue, event_time in [(quiet_issue, 0), (issue, 10), (issue, 100)]:
            with freeze_time(self.now + timedelta(seconds=event_time)):
                make_events(event_issue)
        # issue's window is [40, 100]: its event at 10 doesn't count
        with freeze_time(self.now + timedelta(seconds=100.5)):
            process_event_alerts.call()
        self.assertEqual(Notification.objects.count(), 0)

    def test_alert_one_event(self):
        """Use same logic to send alert for every new issue"""
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=1,
            quantity=1,
        )
        issue = baker.make("issue_events.Issue", project=self.project)
        baker.make(
            "issue_events.IssueEvent",
            issue=issue,
            organization=issue.project.organization,
        )
        process_event_alerts.call()
        self.assertEqual(Notification.objects.count(), 1)

    def test_alert_on_regression(self):
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=1,
            quantity=1,
        )

        # Make event
        with open(
            "events/test_data/incoming_events/very_small_event.json"
        ) as json_file:
            data = json.load(json_file)
        projectkey = self.project.projectkey_set.first()
        params = f"?sentry_key={projectkey.public_key}"
        url = reverse("api:event_store", args=[self.project.id]) + params
        self.client.post(url, data, content_type="application/json")
        task_backends["default"].flush_batches()

        # First alert
        process_event_alerts.call()
        self.assertEqual(len(mail.outbox), 1)

        # Mark resolved
        issue = Issue.objects.first()
        IssueIndex.objects.filter(issue=issue).update(status=EventStatus.RESOLVED)

        # Send a second event
        data["event_id"] = "cf536c31b68a473f97e579507ce155e4"
        self.client.post(url, data, content_type="application/json")
        task_backends["default"].flush_batches()
        process_event_alerts.call()
        self.assertEqual(len(mail.outbox), 2)

    def test_ignored_issue_does_not_alert(self):
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=1,
            quantity=1,
        )
        ignored, unresolved = baker.make(
            "issue_events.Issue", project=self.project, _quantity=2
        )
        IssueIndex.objects.filter(issue=ignored).update(status=EventStatus.IGNORED)
        for issue in (ignored, unresolved):
            baker.make(
                "issue_events.IssueEvent",
                issue=issue,
                organization=self.organization,
            )

        process_event_alerts.call()
        notification = Notification.objects.get()
        self.assertQuerySetEqual(notification.issues.all(), [unresolved])

    def test_alert_subscription_default_scope(self):
        """Subscribe by default should not result in alert emails for non-team members"""
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=1,
            quantity=1,
        )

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
            "issue_events.IssueEvent",
            issue__project=self.project,
            organization=self.organization,
        )
        process_event_alerts.call()
        self.assertNotIn(user2.email, mail.outbox[0].to)
        self.assertIn(user3.email, mail.outbox[0].to)
        self.assertEqual(len(mail.outbox[0].to), 2)  # Ensure no duplicate emails

    def test_alert_queries(self):
        project2 = baker.make("projects.Project", organization=self.organization)
        project2.teams.add(self.team)
        project3 = baker.make("projects.Project", organization=self.organization)
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=1,
            quantity=1,
        )
        baker.make(
            "alerts.ProjectAlert",
            project=project2,
            timespan_minutes=1,
            quantity=1,
        )
        baker.make(
            "alerts.ProjectAlert",
            project=project2,
            timespan_minutes=1,
            quantity=2,
        )
        baker.make(
            "alerts.ProjectAlert",
            project=project3,
            timespan_minutes=1,
            quantity=1,
        )
        with self.assertNumQueries(5):
            process_event_alerts.call()

    def test_email_headers(self):
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=1,
            quantity=1,
        )
        issue = baker.make("issue_events.Issue", project=self.project)
        baker.make(
            "issue_events.IssueEvent",
            issue=issue,
            organization=issue.project.organization,
        )
        process_event_alerts.call()

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]

        self.assertEqual(email.extra_headers["X-Mailer"], "GlitchTip")
        self.assertEqual(email.extra_headers["X-GlitchTip-Project"], self.project.name)
        self.assertEqual(
            email.extra_headers["X-GlitchTip-Organization"],
            self.project.organization.name,
        )
        self.assertEqual(
            email.extra_headers["List-Id"],
            f"<{self.project.slug}.{self.project.organization.slug}.{settings.GLITCHTIP_URL.hostname}>",
        )


class AlertWithUserProjectAlert(GlitchTipTestCase):
    def setUp(self):
        self.create_user_and_project()
        self.now = timezone.now()

    def test_alert_enabled_user_project_alert_disabled(self):
        """A user should be able to disable their own notifications"""
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=1,
            quantity=1,
        )
        baker.make(
            "projects.UserProjectAlert",
            user=self.user,
            project=self.project,
            status=ProjectAlertStatus.OFF,
        )

        user2 = baker.make("users.user")
        org_user2 = self.organization.add_user(user2, OrganizationUserRole.ADMIN)
        self.team.members.add(org_user2)
        baker.make(
            "projects.UserProjectAlert",
            user=user2,
            status=ProjectAlertStatus.ON,
        )

        user3 = baker.make("users.user")
        org_user3 = self.organization.add_user(user3, OrganizationUserRole.ADMIN)
        self.team.members.add(org_user3)
        baker.make(
            "projects.UserProjectAlert",
            user=user3,
            project=self.project,
            status=ProjectAlertStatus.ON,
        )

        baker.make(
            "issue_events.IssueEvent",
            issue__project=self.project,
            organization=self.organization,
        )
        process_event_alerts.call()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(len(mail.outbox[0].merge_metadata), 2)

    def test_alert_enabled_subscribe_by_default(self):
        self.user.subscribe_by_default = False
        self.user.save()
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=1,
            quantity=1,
        )

        baker.make(
            "issue_events.IssueEvent",
            issue__project=self.project,
            organization=self.organization,
        )
        process_event_alerts.call()
        self.assertEqual(len(mail.outbox), 0)

    def test_alert_enabled_subscribe_by_default_override_false(self):
        self.user.subscribe_by_default = False
        self.user.save()
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=1,
            quantity=1,
        )
        baker.make(
            "projects.UserProjectAlert",
            user=self.user,
            project=self.project,
            status=ProjectAlertStatus.ON,
        )
        baker.make(
            "issue_events.IssueEvent",
            issue__project=self.project,
            organization=self.organization,
        )
        process_event_alerts.call()
        self.assertEqual(len(mail.outbox), 1)

    def test_user_project_alert_scope(self):
        """User project alert should not result in alert emails for non-team members"""
        baker.make(
            "alerts.ProjectAlert",
            project=self.project,
            timespan_minutes=1,
            quantity=1,
        )

        user2 = baker.make("users.user")
        self.organization.add_user(user2, OrganizationUserRole.MEMBER)

        baker.make(
            "projects.UserProjectAlert",
            user=user2,
            project=self.project,
            status=ProjectAlertStatus.ON,
        )
        baker.make(
            "issue_events.IssueEvent",
            issue__project=self.project,
            organization=self.organization,
        )
        process_event_alerts.call()
        self.assertNotIn(user2.email, mail.outbox[0].to)
