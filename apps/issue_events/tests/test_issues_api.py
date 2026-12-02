import asyncio
import datetime
import logging
import re
import uuid
from copy import deepcopy
from timeit import default_timer as timer
from unittest.mock import AsyncMock, patch

from django.conf import settings
from django.contrib.postgres.search import SearchVector
from django.db.models import QuerySet, Value
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from model_bakery import baker

from apps.organizations_ext.constants import OrganizationUserRole
from apps.projects.models import Project
from glitchtip.test_utils.issue import amake_issue, arefresh_issue, make_issue
from glitchtip.test_utils.test_case import (
    APIPermissionTestCase,
    GlitchTestCase,
)

from ..constants import EventStatus, LogLevel
from ..models import Issue, IssueEvent, IssueIndex
from ..services import filter_issue_list
from ..tasks import update_issues_task

logger = logging.getLogger(__name__)


def get_issue_url(issue_id: int) -> str:
    return reverse("api:get_issue", kwargs={"issue_id": issue_id})


def get_organization_issue_url(organization_slug: str, issue_id: int) -> str:
    return reverse(
        "api:update_organization_issue",
        kwargs={"organization_id_or_slug": organization_slug, "issue_id": issue_id},
    )


class IssueAPITestCase(GlitchTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.create_user()
        cls.list_url = reverse(
            "api:list_issues", kwargs={"organization_id_or_slug": cls.organization.slug}
        )

    def setUp(self):
        self.client.force_login(self.user)
        self.async_client.force_login(self.user)

    async def test_retrieve(self):
        issue = await amake_issue(project=self.project, short_id=1)
        event = await baker.amake("issue_events.IssueEvent", issue=issue)
        await baker.amake(
            "issue_events.UserReport",
            project=self.project,
            issue=issue,
            event_id=event.id.hex,
            _quantity=1,
        )
        await baker.amake("issue_events.Comment", issue=issue, _quantity=3)
        url = reverse(
            "api:get_issue",
            kwargs={"issue_id": issue.id},
        )

        res = await self.async_client.get(url)
        data = res.json()

        self.assertEqual(
            data.get("shortId"), f"{self.project.slug.upper()}-{issue.short_id}"
        )
        self.assertEqual(data.get("count"), str(issue.count))
        self.assertEqual(data.get("userReportCount"), 1)
        self.assertEqual(data.get("numComments"), 3)
        expected_permalink = f"{settings.GLITCHTIP_URL.geturl()}/{self.organization.slug}/issues/{issue.id}"
        self.assertNotEqual(self.organization.slug, self.project.slug)
        self.assertEqual(data.get("permalink"), expected_permalink)

        res = await self.async_client.get(self.list_url)
        self.assertEqual(res.json()[0]["permalink"], expected_permalink)

    async def test_retrieve_with_first_release(self):
        release = await baker.amake(
            "releases.Release",
            organization=self.project.organization,
            version="1.0.0",
        )
        await release.projects.aadd(self.project)
        issue = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            short_id=1,
            first_release=release,
        )
        url = reverse("api:get_issue", kwargs={"issue_id": issue.id})
        res = await self.async_client.get(url)
        data = res.json()
        self.assertIsNotNone(data.get("firstRelease"))
        self.assertEqual(data["firstRelease"]["version"], "1.0.0")
        self.assertEqual(data["firstRelease"]["shortVersion"], "1.0.0")
        self.assertIn("dateCreated", data["firstRelease"])

    async def test_retrieve_without_first_release(self):
        issue = await baker.amake(
            "issue_events.Issue", project=self.project, short_id=1
        )
        url = reverse("api:get_issue", kwargs={"issue_id": issue.id})
        res = await self.async_client.get(url)
        data = res.json()
        self.assertIsNone(data.get("firstRelease"))

    async def test_list(self):
        res = await self.async_client.get(self.list_url)
        self.assertEqual(res.status_code, 200)

        not_my_issue = await baker.amake("issue_events.Issue")
        issue = await baker.amake(
            "issue_events.Issue", project=self.project, short_id=1
        )
        await baker.amake("issue_events.IssueEvent", issue=issue)
        res = await self.async_client.get(self.list_url)
        self.assertContains(res, issue.title)
        self.assertNotContains(res, not_my_issue.title)
        self.assertEqual(len(res.json()), 1)

    async def test_project_issue_list(self):
        not_my_project = await baker.amake(
            "projects.Project", organization=self.organization
        )
        not_my_issue = await baker.amake("issue_events.Issue", project=not_my_project)
        issue = await baker.amake(
            "issue_events.Issue", project=self.project, short_id=1
        )
        await baker.amake("issue_events.IssueEvent", issue=issue)

        url = reverse(
            "api:list_project_issues",
            kwargs={
                "organization_id_or_slug": self.organization.slug,
                "project_slug": self.project.slug,
            },
        )
        res = await self.async_client.get(url)
        self.assertContains(res, issue.title)
        self.assertNotContains(res, not_my_issue.title)
        self.assertEqual(len(res.json()), 1)

    async def test_filter_by_date(self):
        """
        A user should be able to filter by start and end datetimes.
        In the future, this should filter events, not first_seen.
        """
        issue1 = await baker.amake(
            "issue_events.Issue",
            first_seen=timezone.make_aware(timezone.datetime(1999, 1, 1)),
            project=self.project,
        )
        issue2 = await baker.amake(
            "issue_events.Issue",
            first_seen=timezone.make_aware(timezone.datetime(2010, 1, 1)),
            project=self.project,
        )
        issue3 = await baker.amake(
            "issue_events.Issue",
            first_seen=timezone.make_aware(timezone.datetime(2020, 1, 1)),
            project=self.project,
        )
        res = await self.async_client.get(
            self.list_url
            + "?start=2000-01-01T05:00:00.000Z&end=2019-01-01T05:00:00.000Z"
        )
        self.assertContains(res, issue2.title)
        self.assertNotContains(res, issue1.title)
        self.assertNotContains(res, issue3.title)

    async def test_sort(self):
        issue1 = await baker.amake("issue_events.Issue", project=self.project)
        issue2 = await baker.amake("issue_events.Issue", project=self.project)
        await IssueIndex.objects.filter(issue=issue2).aupdate(count=2)
        issue3 = await baker.amake("issue_events.Issue", project=self.project)

        res = await self.async_client.get(self.list_url)
        self.assertEqual(res.json()[0]["id"], str(issue3.id))

        res = await self.async_client.get(self.list_url + "?sort=-count")
        self.assertEqual(res.json()[0]["id"], str(issue2.id))

        res = await self.async_client.get(self.list_url + "?sort=priority")
        self.assertEqual(res.json()[0]["id"], str(issue1.id))

        res = await self.async_client.get(self.list_url + "?sort=-priority")
        self.assertEqual(res.json()[0]["id"], str(issue2.id))

    async def test_priority_environment(self):
        await baker.amake("issue_events.Issue", project=self.project)
        res = await self.async_client.get(
            self.list_url + "?sort=-priority&environment=env"
        )
        self.assertEqual(res.status_code, 200)

    async def test_paginated_list_sorted_by_index_field(self):
        """The list sorts by count/last_seen, which live on the IssueIndex leaf
        (``index__count`` / ``index__last_seen``). The cursor paginator builds
        the next-page position from the last row on the page, so a result set
        spanning more than one page must resolve the ordering value through the
        relation rather than 500ing on a flat getattr.
        """
        # Distinct count/last_seen so the ordering (and the cursor position
        # filter) is unambiguous: issues[0] is oldest/smallest, issues[2] newest.
        base = timezone.make_aware(timezone.datetime(2020, 1, 1))
        issues = [
            await baker.amake("issue_events.Issue", project=self.project)
            for _ in range(3)
        ]
        for i, issue in enumerate(issues):
            await IssueIndex.objects.filter(issue=issue).aupdate(
                count=i + 1, last_seen=base + datetime.timedelta(hours=i)
            )

        # limit=2 forces a second page from 3 issues, exercising the next-page
        # cursor position extraction off the joined index field (the regression:
        # this 500'd on a flat getattr of "index__last_seen"/"index__count").
        # Default sort is -last_seen, so the newest two land on the first page.
        for sort, expected_first_page in (
            ("", [issues[2].id, issues[1].id]),
            ("&sort=last_seen", [issues[0].id, issues[1].id]),
            ("&sort=-count", [issues[2].id, issues[1].id]),
        ):
            res = await self.async_client.get(self.list_url + f"?limit=2{sort}")
            self.assertEqual(res.status_code, 200, msg=f"sort={sort!r}: {res.content}")
            page1 = [item["id"] for item in res.json()]
            self.assertEqual(page1, [str(i) for i in expected_first_page])
            self.assertIn('rel="next"; results="true"', res["Link"])

            # Follow the next link and assert the two pages together cover every
            # issue exactly once (no row dropped or duplicated across the cursor).
            next_url = re.search(r'<([^>]+)>; rel="next"', res["Link"]).group(1)
            res2 = await self.async_client.get(next_url)
            self.assertEqual(res2.status_code, 200)
            page2 = [item["id"] for item in res2.json()]
            self.assertEqual(sorted(page1 + page2), sorted(str(i.id) for i in issues))

    async def test_priority_sort_paginated_count(self):
        """Sorting the issue list by ``priority`` while the result spans more
        than one page must not 500 on the X-Hits count.

        ``priority`` is a non-aggregate annotation
        (LOG(10, index.count) + index.last_seen epoch / 300000), added on top of
        the list's ``num_comments`` Count aggregate. Having a following page
        triggers ``_aitems_count``, which wraps the sliced queryset in
        ``SELECT COUNT(*) FROM (...)``. That subquery used to keep the priority
        expression in its SELECT while ``index.count`` was absent from the
        aggregate-forced GROUP BY, so Postgres rejected it with a 42803
        ("must appear in the GROUP BY clause") error.
        """
        for _ in range(3):
            await baker.amake("issue_events.Issue", project=self.project)

        for sort in ("priority", "-priority"):
            res = await self.async_client.get(self.list_url + f"?limit=2&sort={sort}")
            self.assertEqual(res.status_code, 200, msg=f"sort={sort!r}: {res.content}")
            # A following page is what makes the paginator run the count query.
            self.assertIn('rel="next"; results="true"', res["Link"])
            # X-Hits is the total match count produced by _aitems_count.
            self.assertEqual(res["X-Hits"], "3", msg=f"sort={sort!r}")

            # The next page must also load (the count runs again there).
            next_url = re.search(r'<([^>]+)>; rel="next"', res["Link"]).group(1)
            res2 = await self.async_client.get(next_url)
            self.assertEqual(
                res2.status_code, 200, msg=f"sort={sort!r}: {res2.content}"
            )

    async def _set_search_document(self, issue, text):
        """Populate an issue's IssueIndex row (the full-text store).

        Two steps: the SearchVector expression is applied via update() (it does
        not resolve through Model.save()).
        """
        await IssueIndex.objects.aget_or_create(
            issue=issue, organization_id=self.organization.id
        )
        await IssueIndex.objects.filter(issue=issue).aupdate(
            fts_document=SearchVector(Value(text))
        )

    async def test_search(self):
        issue = await baker.amake("issue_events.Issue", project=self.project)
        await self._set_search_document(issue, "apple sauce")
        event = await baker.amake("issue_events.IssueEvent", issue=issue)
        other_issue = await baker.amake("issue_events.Issue", project=self.project)

        res = await self.async_client.get(
            self.list_url + "?query=is:unresolved apple+sauce"
        )
        self.assertContains(res, issue.title)
        self.assertNotContains(res, other_issue.title)
        # Not sure how to do this in Ninja without always removing None field values
        # self.assertNotContains(res, "matchingEventId")
        self.assertNotIn("X-Sentry-Direct-Hit", res.headers)

        res = await self.async_client.get(
            self.list_url + "?query=is:unresolved apple sauce"
        )
        self.assertContains(res, issue.title)
        self.assertNotContains(res, other_issue.title)

        res = await self.async_client.get(
            self.list_url + '?query=is:unresolved "apple sauce"'
        )
        self.assertContains(res, issue.title)
        self.assertNotContains(res, other_issue.title)

        res = await self.async_client.get(self.list_url + "?query=" + event.id.hex)
        self.assertContains(res, issue.title)
        self.assertNotContains(res, other_issue.title)
        self.assertContains(res, "matchingEventId")
        self.assertContains(res, event.id.hex)
        self.assertEqual(res.headers.get("X-Sentry-Direct-Hit"), "1")

        # Search by client-provided sentry SDK event_id (UUIDv4)
        sentry_event_id = uuid.uuid4()
        await baker.amake(
            "issue_events.IssueEvent",
            issue=issue,
            event_id=sentry_event_id,
            organization=self.organization,
        )
        res = await self.async_client.get(
            self.list_url + "?query=" + sentry_event_id.hex
        )
        self.assertContains(res, issue.title)
        self.assertNotContains(res, other_issue.title)
        self.assertContains(res, "matchingEventId")
        self.assertEqual(res.headers.get("X-Sentry-Direct-Hit"), "1")

        event3 = await baker.amake(
            "issue_events.IssueEvent", issue=issue, data={"name": "plum sauce"}
        )
        # A later event extends the issue's search document (same as ingest's
        # append path appending to fts_document).
        await self._set_search_document(issue, "apple sauce plum sauce")
        res = await self.async_client.get(
            self.list_url + '?query=is:unresolved "plum sauce"'
        )
        self.assertContains(res, event3.issue.title)
        res = await self.async_client.get(
            self.list_url + '?query=is:unresolved "apple sauce"'
        )
        self.assertContains(res, event.issue.title)

    async def test_search_via_decoupled_index(self):
        """
        Search resolves through IssueIndex.fts_document, the sole
        full-text store now that Issue.search_vector is dropped. Guards
        against the index being populated with a corrupted (re-tokenized)
        tsvector and against the org-scoped partition-pruning join.
        """
        issue = await baker.amake("issue_events.Issue", project=self.project)
        # The post_save signal already created the leaf row; just set the vector.
        await IssueIndex.objects.filter(issue=issue).aupdate(
            fts_document=SearchVector(Value("kangaroo marsupial"))
        )
        other_issue = await baker.amake("issue_events.Issue", project=self.project)

        async def ids(query):
            res = await self.async_client.get(self.list_url + "?query=" + query)
            self.assertEqual(res.status_code, 200)
            return {int(row["id"]) for row in res.json()}

        self.assertEqual(await ids("is:unresolved kangaroo"), {issue.id})
        self.assertNotIn(other_issue.id, await ids("is:unresolved kangaroo"))
        self.assertEqual(await ids('is:unresolved "kangaroo marsupial"'), {issue.id})

    async def test_search_unmatched_quote(self):
        """Queries with unmatched quotes should not raise ValueError"""
        await baker.amake("issue_events.Issue", project=self.project)
        res = await self.async_client.get(
            self.list_url + "?query=SMTPAuthenticationError: (534, b'5.7.8"
        )
        self.assertEqual(res.status_code, 200)

    async def test_search_wildcard(self):
        issue_str = "The foo want to the bar"
        issue = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            title=issue_str,
        )
        await self._set_search_document(issue, issue_str)
        res = await self.async_client.get(self.list_url + "?query=is:unresolved f*o")
        self.assertContains(res, issue.title)
        res = await self.async_client.get(self.list_url + "?query=is:unresolved f*x")
        self.assertNotContains(res, issue.title)

    async def test_list_relative_datetime_filter(self):
        now = timezone.now()
        last_minute = now - datetime.timedelta(minutes=1)
        with freeze_time(last_minute):
            await baker.amake("issue_events.IssueEvent", issue__project=self.project)

        two_minutes_ago = now - datetime.timedelta(minutes=2)
        with freeze_time(two_minutes_ago):
            await baker.amake("issue_events.IssueEvent", issue__project=self.project)

        yesterday = now - datetime.timedelta(days=1)
        with freeze_time(yesterday):
            await baker.amake("issue_events.IssueEvent", issue__project=self.project)

        url = self.list_url
        with freeze_time(now):
            res = await self.async_client.get(url, {"start": "now-1m"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()), 1)

        with freeze_time(now):
            res = await self.async_client.get(url, {"start": "now-2m"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()), 2)

        with freeze_time(now):
            res = await self.async_client.get(url, {"start": "now-24h", "end": "now"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()), 3)

        with freeze_time(now):
            res = await self.async_client.get(url, {"end": "now-3m"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()), 1)

    async def test_tag_space(self):
        tag_name = "os.name"
        tag_value = "Linux Vista"
        event = await baker.amake(
            "issue_events.IssueEvent",
            issue__project=self.project,
            tags={tag_name: tag_value, "foo": "bar"},
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=event.issue,
            tag_key__key=tag_name,
            tag_value__value=tag_value,
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=event.issue,
            tag_key__key="foo",
            tag_value__value="bar",
        )
        event2 = await baker.amake(
            "issue_events.IssueEvent",
            issue__project=self.project,
            tags={tag_name: "BananaOS 7"},
        )

        res = await self.async_client.get(
            self.list_url + f'?query={tag_name}:"Linux+Vista" foo:bar'
        )
        self.assertContains(res, event.issue.title)
        self.assertNotContains(res, event2.issue.title)

    async def test_filter_by_tag(self):
        tag_browser = "browser.name"
        tag_value_firefox = "Firefox"
        tag_value_chrome = "Chrome"
        tag_value_cthulhu = "Cthulhu"
        tag_mythic_animal = "mythic_animal"

        key_browser = await baker.amake("issue_events.TagKey", key=tag_browser)
        key_mythic_animal = await baker.amake(
            "issue_events.TagKey", key=tag_mythic_animal
        )
        value_firefox = await baker.amake(
            "issue_events.TagValue", value=tag_value_firefox
        )
        value_chrome = await baker.amake(
            "issue_events.TagValue", value=tag_value_chrome
        )
        value_cthulhu = await baker.amake(
            "issue_events.TagValue", value=tag_value_cthulhu
        )

        event_only_firefox = await baker.amake(
            "issue_events.IssueEvent",
            issue__project=self.project,
            tags={tag_browser: tag_value_firefox},
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=event_only_firefox.issue,
            tag_key=key_browser,
            tag_value=value_firefox,
        )

        event_only_firefox2 = await baker.amake(
            "issue_events.IssueEvent",
            issue=event_only_firefox.issue,
            tags={tag_mythic_animal: tag_value_cthulhu},
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=event_only_firefox2.issue,
            tag_key=key_mythic_animal,
            tag_value=value_cthulhu,
        )

        event_firefox_chrome = await baker.amake(
            "issue_events.IssueEvent",
            issue__project=self.project,
            tags={tag_browser: tag_value_firefox},
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=event_firefox_chrome.issue,
            tag_key=key_browser,
            tag_value=value_firefox,
        )

        event_firefox_chrome2 = await baker.amake(
            "issue_events.IssueEvent",
            issue=event_firefox_chrome.issue,
            tags={tag_browser: tag_value_chrome},
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=event_firefox_chrome2.issue,
            tag_key=key_browser,
            tag_value=value_chrome,
        )

        event_no_tags = await baker.amake(
            "issue_events.IssueEvent", issue__project=self.project
        )

        event_browser_chrome_mythic_animal_firefox = await baker.amake(
            "issue_events.IssueEvent",
            issue__project=self.project,
            tags={tag_mythic_animal: tag_value_firefox, tag_browser: tag_value_chrome},
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=event_browser_chrome_mythic_animal_firefox.issue,
            tag_key=key_mythic_animal,
            tag_value=value_firefox,
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=event_browser_chrome_mythic_animal_firefox.issue,
            tag_key=key_browser,
            tag_value=value_chrome,
        )

        url = self.list_url
        res = await self.async_client.get(
            url + f'?query={tag_browser}:"{tag_value_firefox}"'
        )
        self.assertContains(res, event_only_firefox.issue.title)
        self.assertContains(res, event_firefox_chrome.issue.title)
        self.assertNotContains(res, event_no_tags.issue.title)
        self.assertNotContains(
            res, event_browser_chrome_mythic_animal_firefox.issue.title
        )

        # Browser is Firefox AND Chrome
        res = await self.async_client.get(
            url
            + f"?query={tag_browser}:{tag_value_firefox} {tag_browser}:{tag_value_chrome}"
        )
        self.assertNotContains(res, event_only_firefox.issue.title)
        self.assertContains(res, event_firefox_chrome.issue.title)
        self.assertNotContains(res, event_no_tags.issue.title)
        self.assertNotContains(
            res, event_browser_chrome_mythic_animal_firefox.issue.title
        )

        # Browser mythic_animal is Firefox
        res = await self.async_client.get(
            url + f"?query={tag_mythic_animal}:{tag_value_firefox}"
        )
        self.assertNotContains(res, event_only_firefox.issue.title)
        self.assertNotContains(res, event_firefox_chrome.issue.title)
        self.assertNotContains(res, event_no_tags.issue.title)
        self.assertContains(res, event_browser_chrome_mythic_animal_firefox.issue.title)

        # Browser is Chrome AND mythic_animal is Firefox
        res = await self.async_client.get(
            url
            + f"?query={tag_browser}:{tag_value_chrome} {tag_mythic_animal}:{tag_value_firefox}"
        )
        self.assertNotContains(res, event_only_firefox.issue.title)
        self.assertNotContains(res, event_firefox_chrome.issue.title)
        self.assertNotContains(res, event_no_tags.issue.title)
        self.assertContains(res, event_browser_chrome_mythic_animal_firefox.issue.title)

        # Browser is Firefox AND mythic_animal is Firefox
        res = await self.async_client.get(
            url
            + f"?query={tag_browser}:{tag_value_firefox} {tag_mythic_animal}:{tag_value_firefox}"
        )
        self.assertNotContains(res, event_only_firefox.issue.title)
        self.assertNotContains(res, event_firefox_chrome.issue.title)
        self.assertNotContains(res, event_no_tags.issue.title)
        self.assertNotContains(
            res, event_browser_chrome_mythic_animal_firefox.issue.title
        )

    async def test_filter_by_tag_distinct(self):
        tag_browser = "browser.name"
        tag_value = "Firefox"
        tag_value2 = "Chrome"

        key_browser = await baker.amake("issue_events.TagKey", key=tag_browser)
        value = await baker.amake("issue_events.TagValue", value=tag_value)
        value2 = await baker.amake("issue_events.TagValue", value=tag_value2)

        event = await baker.amake(
            "issue_events.IssueEvent",
            issue__project=self.project,
            tags={tag_browser: tag_value},
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=event.issue,
            tag_key=key_browser,
            tag_value=value,
        )
        await baker.amake(
            "issue_events.IssueEvent",
            issue=event.issue,
            tags={tag_browser: tag_value},
            _quantity=2,
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=event.issue,
            tag_key=key_browser,
            tag_value=value,
        )
        await baker.amake(
            "issue_events.IssueEvent",
            issue=event.issue,
            tags={tag_browser: tag_value},
            _quantity=5,
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=event.issue,
            tag_key=key_browser,
            tag_value=value,
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=event.issue,
            tag_key=key_browser,
            tag_value=value2,
        )
        await baker.amake(
            "issue_events.IssueEvent",
            issue=event.issue,
            tags={tag_browser: tag_value2},
            _quantity=5,
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=event.issue,
            tag_key=key_browser,
            tag_value=value2,
        )

        res = await self.async_client.get(
            self.list_url + f'?query={tag_browser}:"{tag_value}"'
        )
        self.assertEqual(len(res.json()), 1)

    async def test_filter_environment(self):
        environment1_name = "prod"
        environment2_name = "staging"

        key_environment = await baker.amake("issue_events.TagKey", key="environment")
        environment1_value = await baker.amake(
            "issue_events.TagValue", value=environment1_name
        )
        environment2_value = await baker.amake(
            "issue_events.TagValue", value=environment2_name
        )
        environment3_value = await baker.amake("issue_events.TagValue", value="dev")
        issue1 = await baker.amake(
            "issue_events.Issue",
            project=self.project,
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=issue1,
            tag_key=key_environment,
            tag_value=environment1_value,
        )
        issue2 = await baker.amake(
            "issue_events.Issue",
            project=self.project,
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=issue2,
            tag_key=key_environment,
            tag_value=environment2_value,
        )
        issue3 = await baker.amake("issue_events.Issue", project=self.project)
        await baker.amake(
            "issue_events.IssueTag",
            issue=issue3,
            tag_key=key_environment,
            tag_value=environment3_value,
        )
        res = await self.async_client.get(
            self.list_url
            + f"?environment={environment1_name}&environment={environment2_name}"
        )
        data = res.json()
        self.assertEqual(len(data), 2)
        self.assertNotIn(str(issue3.id), [data[0]["id"], data[1]["id"]])

    async def test_filter_by_level(self):
        """
        A user should be able to filter by issue levels.
        """
        level_warning = LogLevel.WARNING
        level_fatal = LogLevel.FATAL

        issue1 = await baker.amake("issue_events.Issue", project=self.project)
        await IssueIndex.objects.filter(issue=issue1).aupdate(level=level_warning)
        issue2 = await baker.amake("issue_events.Issue", project=self.project)
        await IssueIndex.objects.filter(issue=issue2).aupdate(level=level_fatal)
        await baker.amake("issue_events.Issue", project=self.project)

        res = await self.async_client.get(
            self.list_url + f"?query=level:{level_warning.label}"
        )
        data = res.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["id"], str(issue1.id))

        res = await self.async_client.get(
            self.list_url + f"?query=level:{level_fatal.label}"
        )
        data = res.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["id"], str(issue2.id))

        res = await self.async_client.get(self.list_url)
        self.assertEqual(len(res.json()), 3)

    async def test_filter_by_assignee(self):
        """assigned: takes me, my_teams, none, #team-slug or an email."""
        teammate = await baker.amake("users.User", email="Teammate@Acme.test")
        teammate_org_user = await baker.amake(
            "organizations_ext.OrganizationUser",
            organization=self.organization,
            user=teammate,
        )
        other_team = await baker.amake("teams.Team", organization=self.organization)
        mine = await amake_issue(
            project=self.project, assigned_to_org_user=self.org_user
        )
        theirs = await amake_issue(
            project=self.project, assigned_to_org_user=teammate_org_user
        )
        my_team = await amake_issue(project=self.project, assigned_to_team=self.team)
        other = await amake_issue(project=self.project, assigned_to_team=other_team)
        nobody = await amake_issue(project=self.project)

        async def ids(query: str) -> set[str]:
            res = await self.async_client.get(self.list_url, {"query": query})
            self.assertEqual(res.status_code, 200)
            return {issue["id"] for issue in res.json()}

        await IssueIndex.objects.filter(issue=mine).aupdate(status=EventStatus.RESOLVED)
        for query, expected in (
            ("assigned:me", {mine}),
            ("assigned:my_teams", {my_team}),
            ("assigned:none", {nobody}),
            (f"assigned:#{other_team.slug}", {other}),
            # Email matching ignores case.
            ("assigned:teammate@acme.test", {theirs}),
            ("assigned:#no-such-team", set()),
            # Combines with other terms.
            ("is:resolved assigned:me", {mine}),
            ("is:unresolved assigned:me", set()),
        ):
            with self.subTest(query=query):
                self.assertEqual(
                    await ids(query), {str(issue.id) for issue in expected}
                )

    async def test_assigned_me_without_a_user_matches_nothing(self):
        await amake_issue(project=self.project, assigned_to_org_user=self.org_user)
        await amake_issue(project=self.project, assigned_to_team=self.team)
        for term in ("assigned:me", "assigned:my_teams"):
            qs = filter_issue_list(
                Issue.objects.filter(project=self.project), {"query": term}
            )
            self.assertEqual(await qs.acount(), 0, term)

    async def test_my_teams_without_a_team_matches_nothing(self):
        await self.team.members.aremove(self.org_user)
        await amake_issue(project=self.project, assigned_to_team=self.team)
        res = await self.async_client.get(self.list_url, {"query": "assigned:my_teams"})
        self.assertEqual(res.json(), [])

    async def test_bulk_delete_by_assigned_me(self):
        mine = await amake_issue(
            project=self.project, assigned_to_org_user=self.org_user
        )
        nobody = await amake_issue(project=self.project)
        await self.async_client.delete(f"{self.list_url}?query=assigned:me")
        self.assertFalse(await Issue.objects.filter(id=mine.id).aexists())
        self.assertTrue(await Issue.objects.filter(id=nobody.id).aexists())

    async def test_filter_by_assignee_keywords_ignore_case(self):
        mine = await amake_issue(
            project=self.project, assigned_to_org_user=self.org_user
        )
        res = await self.async_client.get(self.list_url, {"query": "assigned:Me"})
        self.assertEqual([issue["id"] for issue in res.json()], [str(mine.id)])

    async def test_filter_by_assignee_stays_in_the_organization(self):
        """A same-named team or same email in another org never matches."""
        other_org = await baker.amake("organizations_ext.Organization")
        other_project = await baker.amake("projects.Project", organization=other_org)
        twin_team = await baker.amake(
            "teams.Team", organization=other_org, slug=self.team.slug
        )
        twin_member = await baker.amake(
            "organizations_ext.OrganizationUser",
            organization=other_org,
            user=self.user,
        )
        await twin_team.members.aadd(twin_member)
        await amake_issue(project=other_project, assigned_to_team=twin_team)
        await amake_issue(project=other_project, assigned_to_org_user=twin_member)
        ours = await amake_issue(project=self.project, assigned_to_team=self.team)

        for query, expected in (
            (f"assigned:#{self.team.slug}", {str(ours.id)}),
            (f"assigned:{self.user.email}", set()),
            ("assigned:me", set()),
            # Membership of the twin team elsewhere doesn't count here.
            ("assigned:my_teams", {str(ours.id)}),
        ):
            res = await self.async_client.get(self.list_url, {"query": query})
            self.assertEqual({issue["id"] for issue in res.json()}, expected, query)

    async def test_bulk_update_background_task_filters_by_assigned_me(self):
        mine = await amake_issue(
            project=self.project, assigned_to_org_user=self.org_user
        )
        nobody = await amake_issue(project=self.project)
        await asyncio.wait_for(
            update_issues_task.func(
                organization_slug=self.organization.slug,
                user_id=self.user.id,
                filter_params={"query": "assigned:me"},
                update_params={"status": "resolved"},
                exclude_ids=[],
                max_id=max(mine.id, nobody.id),
            ),
            timeout=30,
        )
        self.assertEqual(
            (await IssueIndex.objects.aget(issue=mine)).status, EventStatus.RESOLVED
        )
        self.assertEqual(
            (await IssueIndex.objects.aget(issue=nobody)).status,
            EventStatus.UNRESOLVED,
        )

    async def test_issue_update(self):
        issue = await baker.amake("issue_events.Issue", project=self.project)
        data = {"status": "resolved"}
        res = await self.async_client.put(
            get_issue_url(issue.pk),
            data,
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        await arefresh_issue(issue)
        self.assertEqual(issue.status, EventStatus.RESOLVED)

    async def test_resolve_with_status_details_in_release(self):
        """PUT with statusDetails.inRelease sets resolved_in_release"""
        release = await baker.amake(
            "releases.Release",
            organization=self.project.organization,
            version="1.0.0",
        )
        await release.projects.aadd(self.project)
        issue = await baker.amake("issue_events.Issue", project=self.project)
        data = {"status": "resolved", "statusDetails": {"inRelease": "1.0.0"}}
        res = await self.async_client.put(
            get_issue_url(issue.pk),
            data,
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        await arefresh_issue(issue)
        self.assertEqual(issue.status, EventStatus.RESOLVED)
        self.assertEqual(issue.resolved_in_release_id, release.id)

    async def test_resolve_with_status_details_in_next_release(self):
        """PUT with statusDetails.inNextRelease sets resolved_in_release to latest release"""
        older_release = await baker.amake(
            "releases.Release",
            organization=self.project.organization,
            version="0.9.0",
        )
        await older_release.projects.aadd(self.project)
        latest_release = await baker.amake(
            "releases.Release",
            organization=self.project.organization,
            version="1.0.0",
        )
        await latest_release.projects.aadd(self.project)
        issue = await baker.amake("issue_events.Issue", project=self.project)
        data = {"status": "resolved", "statusDetails": {"inNextRelease": True}}
        res = await self.async_client.put(
            get_issue_url(issue.pk),
            data,
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        await arefresh_issue(issue)
        self.assertEqual(issue.status, EventStatus.RESOLVED)
        self.assertEqual(issue.resolved_in_release_id, latest_release.id)

    async def test_status_details_in_response(self):
        """Resolved issue with resolved_in_release shows statusDetails.inRelease in GET"""
        release = await baker.amake(
            "releases.Release",
            organization=self.project.organization,
            version="1.0.0",
        )
        await release.projects.aadd(self.project)
        issue = await amake_issue(
            project=self.project,
            short_id=1,
            status=EventStatus.RESOLVED,
            resolved_in_release=release,
        )
        url = reverse("api:get_issue", kwargs={"issue_id": issue.id})
        res = await self.async_client.get(url)
        data = res.json()
        self.assertEqual(data["statusDetails"], {"inRelease": "1.0.0"})

    async def test_last_release_in_response(self):
        """Issue with last_release shows lastRelease object in GET"""
        release = await baker.amake(
            "releases.Release",
            organization=self.project.organization,
            version="2.0.0",
        )
        await release.projects.aadd(self.project)
        issue = await amake_issue(
            project=self.project,
            short_id=1,
            last_release=release,
        )
        url = reverse("api:get_issue", kwargs={"issue_id": issue.id})
        res = await self.async_client.get(url)
        data = res.json()
        self.assertIsNotNone(data.get("lastRelease"))
        self.assertEqual(data["lastRelease"]["version"], "2.0.0")
        self.assertEqual(data["lastRelease"]["shortVersion"], "2.0.0")

    async def test_unresolve_clears_resolved_in_release(self):
        """Un-resolving an issue should clear resolved_in_release"""
        release = await baker.amake(
            "releases.Release",
            organization=self.project.organization,
            version="1.0.0",
        )
        issue = await amake_issue(
            project=self.project,
            status=EventStatus.RESOLVED,
            resolved_in_release=release,
        )
        data = {"status": "unresolved"}
        res = await self.async_client.put(
            get_issue_url(issue.pk),
            data,
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        await arefresh_issue(issue)
        self.assertEqual(issue.status, EventStatus.UNRESOLVED)
        self.assertIsNone(issue.resolved_in_release_id)

    async def test_issue_delete(self):
        issue = await baker.amake("issue_events.Issue", project=self.project)
        not_my_issue = await baker.amake("issue_events.Issue")

        res = await self.async_client.delete(get_issue_url(issue.id))
        self.assertEqual(res.status_code, 204)

        res = await self.async_client.delete(get_issue_url(not_my_issue.id))
        self.assertEqual(res.status_code, 404)

    async def test_organizations_issue_update(self):
        issue = await amake_issue(project=self.project)
        self.assertEqual(issue.status, EventStatus.UNRESOLVED)
        data = {"status": "resolved"}
        res = await self.async_client.put(
            get_organization_issue_url(self.organization.slug, issue.pk),
            data,
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        await arefresh_issue(issue)
        self.assertEqual(issue.status, EventStatus.RESOLVED)

    async def test_bulk_update(self):
        """Bulk update only supports Issue status"""
        issues = await baker.amake(
            "issue_events.Issue", project=self.project, _quantity=2
        )
        url = f"{self.list_url}?id={issues[0].id}&id={issues[1].id}"
        status_to_set = EventStatus.RESOLVED
        data = {"status": status_to_set.label}
        res = await self.async_client.put(url, data, content_type="application/json")
        self.assertContains(res, status_to_set.label)
        async for issue in Issue.objects.all():
            index = await IssueIndex.objects.aget(issue_id=issue.pk)
            self.assertEqual(index.status, status_to_set)

    async def test_bulk_delete_via_ids(self):
        """Bulk delete Issues with ids"""
        issues = await baker.amake(
            "issue_events.Issue", project=self.project, _quantity=2
        )
        url = f"{self.list_url}?id={issues[0].id}&id={issues[1].id}"
        await self.async_client.delete(url)
        issues = await Issue.objects.acount()
        self.assertEqual(issues, 0)

    async def test_issue_merge(self):
        issue_event_count = 2
        issues = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            _quantity=2,
        )
        # count lives on the IssueIndex leaf; set it to the number of
        # events we create per issue.
        await IssueIndex.objects.filter(issue__in=issues).aupdate(
            count=issue_event_count
        )
        await baker.amake(
            "issue_events.IssueEvent",
            issue=issues[0],
            organization=self.organization,
            _quantity=issue_event_count,
        )
        await baker.amake(
            "issue_events.IssueEvent",
            issue=issues[1],
            organization=self.organization,
            _quantity=issue_event_count,
        )
        url = f"{self.list_url}?id={issues[0].id}&id={issues[1].id}"
        data = {"merge": 1}
        res = await self.async_client.put(
            url,
            data,
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(await Issue.objects.filter(is_deleted=False).acount(), 1)
        merged = await Issue.objects.aget(is_deleted=False)
        merged_index = await IssueIndex.objects.aget(issue_id=merged.pk)
        self.assertEqual(merged_index.count, 2 * issue_event_count)

    async def test_issue_merge_background_task_keeps_id_filter(self):
        unrelated_issue = await baker.amake("issue_events.Issue", project=self.project)
        selected_issues = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            _quantity=51,
        )
        selected_ids = [issue.id for issue in selected_issues]
        query = "&".join(f"id={issue_id}" for issue_id in selected_ids)
        queued_tasks = []

        async def capture_task(**kwargs):
            queued_tasks.append(deepcopy(kwargs))

        enqueue = AsyncMock(side_effect=capture_task)
        with patch("apps.issue_events.api.issues.update_issues_task", aenqueue=enqueue):
            response = await self.async_client.put(
                f"{self.list_url}?{query}",
                {"merge": 1, "status": EventStatus.RESOLVED.label},
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(enqueue.await_count, 1)
        for task_kwargs in queued_tasks:
            self.assertCountEqual(task_kwargs["filter_params"]["id"], selected_ids)
            self.assertNotIn("id__in", task_kwargs["filter_params"])
            self.assertEqual(task_kwargs["update_params"]["merge"], max(selected_ids))
        task_kwargs = queued_tasks[0]

        await asyncio.wait_for(update_issues_task.func(**task_kwargs), timeout=30)

        self.assertEqual(
            await Issue.objects.filter(id__in=selected_ids, is_deleted=False).acount(),
            1,
        )
        await unrelated_issue.arefresh_from_db()
        self.assertFalse(unrelated_issue.is_deleted)

    async def test_issue_merge_background_task_drains_all_events(self):
        source, target = await baker.amake(
            "issue_events.Issue", project=self.project, _quantity=2
        )
        await IssueIndex.objects.filter(issue_id=source.id).aupdate(count=7)
        await IssueIndex.objects.filter(issue_id=target.id).aupdate(count=0)
        await baker.amake(
            "issue_events.IssueEvent",
            issue=source,
            organization=self.organization,
            _quantity=7,
        )

        enqueue = AsyncMock()
        with (
            patch("apps.issue_events.api.issues.CHUNK_SIZE", 2),
            patch("apps.issue_events.api.issues.update_issues_task", aenqueue=enqueue),
        ):
            response = await self.async_client.put(
                f"{self.list_url}?id={source.id}&id={target.id}",
                {"merge": 1},
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200)
        enqueue.assert_awaited_once()
        await source.arefresh_from_db()
        self.assertFalse(source.is_deleted)
        self.assertEqual(await IssueEvent.objects.filter(issue=source).acount(), 5)
        with patch("apps.issue_events.tasks.CHUNK_SIZE", 2):
            await asyncio.wait_for(
                update_issues_task.func(**enqueue.await_args.kwargs), timeout=30
            )

        self.assertEqual(await IssueEvent.objects.filter(issue=source).acount(), 0)
        self.assertEqual(await IssueEvent.objects.filter(issue=target).acount(), 7)
        target_index = await IssueIndex.objects.aget(issue_id=target.id)
        self.assertEqual(target_index.count, 7)
        await source.arefresh_from_db()
        self.assertTrue(source.is_deleted)

    async def test_issue_merge_keeps_source_visible_when_enqueue_fails(self):
        source, target = await baker.amake(
            "issue_events.Issue", project=self.project, _quantity=2
        )
        await baker.amake(
            "issue_events.IssueEvent",
            issue=source,
            organization=self.organization,
            _quantity=3,
        )
        enqueue = AsyncMock(side_effect=RuntimeError("queue unavailable"))
        with (
            patch("apps.issue_events.api.issues.CHUNK_SIZE", 2),
            patch("apps.issue_events.api.issues.update_issues_task", aenqueue=enqueue),
            self.assertRaisesRegex(RuntimeError, "queue unavailable"),
        ):
            await self.async_client.put(
                f"{self.list_url}?id={source.id}&id={target.id}",
                {"merge": 1},
                content_type="application/json",
            )

        enqueue.assert_awaited_once()
        await source.arefresh_from_db()
        self.assertFalse(source.is_deleted)
        self.assertEqual(await IssueEvent.objects.filter(issue=source).acount(), 1)

    async def test_issue_merge_keeps_source_visible_when_drain_fails(self):
        source, target = await baker.amake(
            "issue_events.Issue", project=self.project, _quantity=2
        )
        await IssueIndex.objects.filter(issue=target).aupdate(count=0)
        await baker.amake(
            "issue_events.IssueEvent",
            issue=source,
            organization=self.organization,
            _quantity=5,
        )
        original_update = QuerySet.aupdate
        event_updates = 0

        async def fail_second_event_update(qs, **kwargs):
            nonlocal event_updates
            if qs.model is IssueEvent:
                event_updates += 1
                if event_updates == 2:
                    raise RuntimeError("event update failed")
            return await original_update(qs, **kwargs)

        task_kwargs = {
            "organization_slug": self.organization.slug,
            "user_id": self.user.id,
            "filter_params": {"id": [source.id, target.id]},
            "update_params": {"merge": target.id},
            "exclude_ids": [],
            "max_id": target.id,
        }
        with (
            patch("apps.issue_events.tasks.CHUNK_SIZE", 2),
            patch.object(QuerySet, "aupdate", fail_second_event_update),
            self.assertRaisesRegex(RuntimeError, "event update failed"),
        ):
            await update_issues_task.func(**task_kwargs)

        await source.arefresh_from_db()
        self.assertFalse(source.is_deleted)
        self.assertEqual(await IssueEvent.objects.filter(issue=source).acount(), 3)
        target_index = await IssueIndex.objects.aget(issue=target)
        self.assertEqual(target_index.count, 2)

        with patch("apps.issue_events.tasks.CHUNK_SIZE", 2):
            await update_issues_task.func(**task_kwargs)
        await source.arefresh_from_db()
        self.assertTrue(source.is_deleted)
        self.assertEqual(await IssueEvent.objects.filter(issue=target).acount(), 5)
        await target_index.arefresh_from_db()
        self.assertEqual(target_index.count, 5)

    async def test_issue_merge_stops_when_event_update_makes_no_progress(self):
        source, target = await baker.amake(
            "issue_events.Issue", project=self.project, _quantity=2
        )
        await IssueIndex.objects.filter(issue=target).aupdate(count=0)
        await baker.amake(
            "issue_events.IssueEvent", issue=source, organization=self.organization
        )
        original_update = QuerySet.aupdate
        event_update = AsyncMock(return_value=0)

        async def skip_event_update(qs, **kwargs):
            if qs.model is IssueEvent:
                return await event_update(**kwargs)
            return await original_update(qs, **kwargs)

        with patch.object(QuerySet, "aupdate", skip_event_update):
            await asyncio.wait_for(
                update_issues_task.func(
                    organization_slug=self.organization.slug,
                    user_id=self.user.id,
                    filter_params={"id": [source.id, target.id]},
                    update_params={"merge": target.id},
                    exclude_ids=[],
                    max_id=target.id,
                ),
                timeout=5,
            )

        event_update.assert_awaited_once()
        await source.arefresh_from_db()
        self.assertFalse(source.is_deleted)
        self.assertEqual(await IssueEvent.objects.filter(issue=source).acount(), 1)
        target_index = await IssueIndex.objects.aget(issue=target)
        self.assertEqual(target_index.count, 0)

    async def test_issue_merge_background_task_pins_source_project(self):
        other_project = await baker.amake(
            "projects.Project", organization=self.organization
        )
        unrelated = await baker.amake("issue_events.Issue", project=other_project)
        source, target = await baker.amake(
            "issue_events.Issue", project=self.project, _quantity=2
        )
        fingerprints = []
        events = []
        for issue, project in ((unrelated, other_project), (source, self.project)):
            fingerprints.append(
                await baker.amake(
                    "issue_events.IssueHash", issue=issue, project=project
                )
            )
            events.append(
                await baker.amake(
                    "issue_events.IssueEvent",
                    issue=issue,
                    organization=self.organization,
                )
            )

        await update_issues_task.func(
            organization_slug=self.organization.slug,
            user_id=self.user.id,
            filter_params={"id": [unrelated.id, source.id, target.id]},
            update_params={"merge": target.id},
            exclude_ids=[],
            max_id=target.id,
        )

        await unrelated.arefresh_from_db()
        await source.arefresh_from_db()
        self.assertFalse(unrelated.is_deleted)
        self.assertTrue(source.is_deleted)
        for fingerprint, event, owner in zip(fingerprints, events, (unrelated, target)):
            await fingerprint.arefresh_from_db()
            await event.arefresh_from_db()
            self.assertEqual(fingerprint.issue_id, owner.id)
            self.assertEqual(event.issue_id, owner.id)

    async def test_issue_merge_background_task_advances_source_cursor(self):
        issues = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            _quantity=4,
        )
        source_ids = [issue.id for issue in issues[:-1]]
        target = issues[-1]
        await Issue.objects.filter(id__in=source_ids).aupdate(is_deleted=True)
        await IssueIndex.objects.filter(issue_id=target.id).aupdate(count=0)
        for source in issues[:-1]:
            await baker.amake(
                "issue_events.IssueEvent",
                issue=source,
                organization=self.organization,
            )
        task_kwargs = {
            "organization_slug": self.organization.slug,
            "user_id": self.user.id,
            "filter_params": {"id": [issue.id for issue in issues]},
            "update_params": {"merge": target.id},
            "exclude_ids": source_ids,
            "max_id": target.id,
        }

        with patch("apps.issue_events.tasks.CHUNK_SIZE", 2):
            await asyncio.wait_for(update_issues_task.func(**task_kwargs), timeout=30)

        self.assertEqual(
            await Issue.objects.filter(id__in=source_ids, is_deleted=True).acount(),
            len(source_ids),
        )
        self.assertEqual(
            await IssueEvent.objects.filter(issue_id=target.id).acount(),
            len(source_ids),
        )
        target_index = await IssueIndex.objects.aget(issue_id=target.id)
        self.assertEqual(target_index.count, len(source_ids))
        await target.arefresh_from_db()
        self.assertFalse(target.is_deleted)

    async def test_issue_status_background_task_does_not_revisit_reopened_issue(self):
        issues = await baker.amake(
            "issue_events.Issue", project=self.project, _quantity=3
        )
        issue_ids = sorted(issue.id for issue in issues)
        await IssueIndex.objects.filter(issue_id__in=issue_ids).aupdate(
            status=EventStatus.UNRESOLVED
        )
        original_update = QuerySet.aupdate
        updated_ids = []

        async def update_and_reopen(qs, **kwargs):
            batch_ids = [
                issue_id async for issue_id in qs.values_list("issue_id", flat=True)
            ]
            result = await original_update(qs, **kwargs)
            if not updated_ids:
                await original_update(
                    IssueIndex.objects.filter(issue_id=issue_ids[0]),
                    status=EventStatus.UNRESOLVED,
                )
            updated_ids.extend(batch_ids)
            return result

        with (
            patch("apps.issue_events.tasks.CHUNK_SIZE", 2),
            patch.object(QuerySet, "aupdate", update_and_reopen),
        ):
            await asyncio.wait_for(
                update_issues_task.func(
                    organization_slug=self.organization.slug,
                    user_id=self.user.id,
                    filter_params={"id": issue_ids},
                    update_params={"status": EventStatus.RESOLVED.label},
                    exclude_ids=[],
                    max_id=max(issue_ids),
                ),
                timeout=30,
            )

        self.assertCountEqual(updated_ids, issue_ids)
        reopened = await IssueIndex.objects.aget(issue_id=issue_ids[0])
        self.assertEqual(reopened.status, EventStatus.UNRESOLVED)

    async def test_issue_assignment_background_task_advances_cursor(self):
        unrelated_issue = await baker.amake("issue_events.Issue", project=self.project)
        selected_issues = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            _quantity=3,
        )
        selected_ids = [issue.id for issue in selected_issues]

        with patch("apps.issue_events.tasks.CHUNK_SIZE", 2):
            await asyncio.wait_for(
                update_issues_task.func(
                    organization_slug=self.organization.slug,
                    user_id=self.user.id,
                    filter_params={"id": selected_ids},
                    update_params={
                        "assigned_to_org_user_id": self.org_user.id,
                        "assigned_to_team_id": None,
                    },
                    exclude_ids=[],
                    max_id=max(selected_ids),
                ),
                timeout=30,
            )

        self.assertEqual(
            await Issue.objects.filter(
                id__in=selected_ids,
                assigned_to_org_user_id=self.org_user.id,
            ).acount(),
            len(selected_ids),
        )
        await unrelated_issue.arefresh_from_db()
        self.assertIsNone(unrelated_issue.assigned_to_org_user_id)

    async def test_issue_merge_background_task_rejects_foreign_target(self):
        source = await baker.amake("issue_events.Issue", project=self.project)
        foreign_project = await baker.amake("projects.Project")
        target = await baker.amake("issue_events.Issue", project=foreign_project)
        fingerprint = await baker.amake(
            "issue_events.IssueHash", issue=source, project=self.project
        )
        event = await baker.amake(
            "issue_events.IssueEvent",
            issue=source,
            organization=self.organization,
        )

        await asyncio.wait_for(
            update_issues_task.func(
                organization_slug=self.organization.slug,
                user_id=self.user.id,
                filter_params={},
                update_params={"merge": target.id},
                exclude_ids=[],
                max_id=target.id,
            ),
            timeout=30,
        )

        self.assertNotEqual(foreign_project.organization_id, self.organization.id)
        await source.arefresh_from_db()
        await fingerprint.arefresh_from_db()
        await event.arefresh_from_db()
        self.assertFalse(source.is_deleted)
        self.assertEqual(fingerprint.issue_id, source.id)
        self.assertEqual(event.issue_id, source.id)

    async def test_issue_merge_background_task_skips_deleted_target(self):
        source, target = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            _quantity=2,
        )
        await Issue.objects.filter(id=target.id).aupdate(is_deleted=True)
        event = await baker.amake(
            "issue_events.IssueEvent",
            issue=source,
            organization=self.organization,
        )

        await update_issues_task.func(
            organization_slug=self.organization.slug,
            user_id=self.user.id,
            filter_params={"id": [source.id, target.id]},
            update_params={"merge": target.id},
            exclude_ids=[],
            max_id=target.id,
        )

        await source.arefresh_from_db()
        await event.arefresh_from_db()
        self.assertFalse(source.is_deleted)
        self.assertEqual(event.issue_id, source.id)

    async def test_issue_merge_background_task_skips_predeleted_source(self):
        source, target = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            _quantity=2,
        )
        await Issue.objects.filter(id=source.id).aupdate(is_deleted=True)
        event = await baker.amake(
            "issue_events.IssueEvent",
            issue=source,
            organization=self.organization,
        )

        await update_issues_task.func(
            organization_slug=self.organization.slug,
            user_id=self.user.id,
            filter_params={"id": [source.id, target.id]},
            update_params={"merge": target.id},
            exclude_ids=[],
            max_id=target.id,
        )

        await event.arefresh_from_db()
        self.assertEqual(event.issue_id, source.id)

    async def test_issue_merge_rejects_multiple_projects(self):
        other_project = await baker.amake(
            "projects.Project", organization=self.organization
        )
        await other_project.teams.aadd(self.team)
        issue = await baker.amake("issue_events.Issue", project=self.project)
        other_issue = await baker.amake("issue_events.Issue", project=other_project)

        response = await self.async_client.put(
            f"{self.list_url}?id={issue.id}&id={other_issue.id}",
            {"merge": 1},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        await issue.arefresh_from_db()
        await other_issue.arefresh_from_db()
        self.assertFalse(issue.is_deleted)
        self.assertFalse(other_issue.is_deleted)

    async def test_bulk_delete_via_search(self):
        """Bulk delete Issues via search string"""
        project2 = await baker.amake("projects.Project", organization=self.organization)
        await project2.teams.aadd(self.team)
        issue1 = await baker.amake(Issue, project=self.project)
        issue2 = await baker.amake(Issue, project=project2)
        url = f"{self.list_url}?query=is:unresolved&project={self.project.id}"
        await self.async_client.delete(url)
        self.assertFalse(await Issue.objects.filter(id=issue1.id).aexists())
        self.assertTrue(await Issue.objects.filter(id=issue2.id).aexists())

    async def test_bulk_update_query(self):
        """Bulk update only supports Issue status"""
        project2 = await baker.amake("projects.Project", organization=self.organization)
        await project2.teams.aadd(self.team)
        issue1 = await baker.amake(Issue, project=self.project)
        issue2 = await baker.amake(Issue, project=project2)
        url = f"{self.list_url}?query=is:unresolved&project={self.project.id}"
        status_to_set = EventStatus.RESOLVED
        data = {"status": status_to_set.label}
        res = await self.async_client.put(url, data, content_type="application/json")
        self.assertContains(res, status_to_set.label)
        await arefresh_issue(issue1)
        await arefresh_issue(issue2)
        self.assertEqual(issue1.status, status_to_set)
        self.assertEqual(issue2.status, EventStatus.UNRESOLVED)

    async def test_assign_to_user_by_id(self):
        issue = await baker.amake("issue_events.Issue", project=self.project)
        data = {"assignedTo": f"user:{self.user.id}"}
        res = await self.async_client.put(
            get_issue_url(issue.pk), data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 200)
        await issue.arefresh_from_db()
        self.assertEqual(issue.assigned_to_org_user_id, self.org_user.id)
        self.assertIsNone(issue.assigned_to_team_id)
        body = res.json()
        self.assertEqual(body["assignedTo"]["type"], "user")
        self.assertEqual(body["assignedTo"]["id"], str(self.user.id))
        self.assertEqual(body["assignedTo"]["email"], self.user.email)

    async def test_assign_to_user_by_email(self):
        issue = await baker.amake("issue_events.Issue", project=self.project)
        data = {"assignedTo": self.user.email}
        res = await self.async_client.put(
            get_issue_url(issue.pk), data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 200)
        await issue.arefresh_from_db()
        self.assertEqual(issue.assigned_to_org_user_id, self.org_user.id)

    async def test_assign_to_team(self):
        issue = await baker.amake("issue_events.Issue", project=self.project)
        data = {"assignedTo": f"team:{self.team.slug}"}
        res = await self.async_client.put(
            get_issue_url(issue.pk), data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 200)
        await issue.arefresh_from_db()
        self.assertIsNone(issue.assigned_to_org_user_id)
        self.assertEqual(issue.assigned_to_team_id, self.team.id)
        body = res.json()
        self.assertEqual(body["assignedTo"]["type"], "team")
        self.assertEqual(body["assignedTo"]["slug"], self.team.slug)

    async def test_unassign(self):
        issue = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            assigned_to_org_user=self.org_user,
        )
        data = {"assignedTo": None}
        res = await self.async_client.put(
            get_issue_url(issue.pk), data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 200)
        await issue.arefresh_from_db()
        self.assertIsNone(issue.assigned_to_org_user_id)
        self.assertIsNone(issue.assigned_to_team_id)
        self.assertIsNone(res.json()["assignedTo"])

    async def test_assign_switches_team_to_user(self):
        issue = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            assigned_to_team=self.team,
        )
        data = {"assignedTo": f"user:{self.user.id}"}
        res = await self.async_client.put(
            get_issue_url(issue.pk), data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 200)
        await issue.arefresh_from_db()
        self.assertEqual(issue.assigned_to_org_user_id, self.org_user.id)
        self.assertIsNone(issue.assigned_to_team_id)

    async def test_assign_unassigns_when_membership_removed(self):
        """Removing an OrganizationUser SET_NULLs their issue assignments."""
        other_user = await baker.amake("users.user")
        other_org_user = await self.organization.aadd_user(other_user)
        issue = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            assigned_to_org_user=other_org_user,
        )
        await other_org_user.adelete()
        await issue.arefresh_from_db()
        self.assertIsNone(issue.assigned_to_org_user_id)

    async def test_assign_user_not_in_org_is_not_found(self):
        other_user = await baker.amake("users.user")
        issue = await baker.amake("issue_events.Issue", project=self.project)
        data = {"assignedTo": f"user:{other_user.id}"}
        res = await self.async_client.put(
            get_issue_url(issue.pk), data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 404)
        await issue.arefresh_from_db()
        self.assertIsNone(issue.assigned_to_org_user_id)

    async def test_assign_team_from_other_org_is_not_found(self):
        other_team = await baker.amake("teams.Team")
        issue = await baker.amake("issue_events.Issue", project=self.project)
        data = {"assignedTo": f"team:{other_team.slug}"}
        res = await self.async_client.put(
            get_issue_url(issue.pk), data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 404)

    async def test_assign_unknown_user_is_not_found(self):
        issue = await baker.amake("issue_events.Issue", project=self.project)
        data = {"assignedTo": "nobody@nowhere.invalid"}
        res = await self.async_client.put(
            get_issue_url(issue.pk), data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 404)

    async def test_assign_pending_invite_is_not_found(self):
        """Pending invites (OrganizationUser.user is None) are not assignable."""
        pending = await baker.amake(
            "organizations_ext.OrganizationUser",
            organization=self.organization,
            user=None,
            email="pending@example.com",
        )
        issue = await baker.amake("issue_events.Issue", project=self.project)
        data = {"assignedTo": pending.email}
        res = await self.async_client.put(
            get_issue_url(issue.pk), data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 404)

    async def test_assign_bad_user_id_format(self):
        issue = await baker.amake("issue_events.Issue", project=self.project)
        data = {"assignedTo": "user:notanumber"}
        res = await self.async_client.put(
            get_issue_url(issue.pk), data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 400)

    async def test_assign_without_status_keeps_status(self):
        issue = await amake_issue(
            project=self.project,
            status=EventStatus.RESOLVED,
        )
        data = {"assignedTo": f"user:{self.user.id}"}
        res = await self.async_client.put(
            get_issue_url(issue.pk), data, content_type="application/json"
        )
        self.assertEqual(res.status_code, 200)
        await arefresh_issue(issue)
        self.assertEqual(issue.status, EventStatus.RESOLVED)
        self.assertEqual(issue.assigned_to_org_user_id, self.org_user.id)

    async def test_bulk_assign(self):
        issues = await baker.amake(
            "issue_events.Issue", project=self.project, _quantity=2
        )
        url = f"{self.list_url}?id={issues[0].id}&id={issues[1].id}"
        data = {"assignedTo": f"user:{self.user.id}"}
        res = await self.async_client.put(url, data, content_type="application/json")
        self.assertEqual(res.status_code, 200)
        async for issue in Issue.objects.filter(id__in=[i.id for i in issues]):
            self.assertEqual(issue.assigned_to_org_user_id, self.org_user.id)

    # Kept synchronous: uses transaction.atomic() to contain the IntegrityError,
    # which is a sync-only context manager.
    def test_db_constraint_rejects_both_user_and_team(self):
        from django.db import IntegrityError, transaction

        with self.assertRaises(IntegrityError), transaction.atomic():
            baker.make(
                "issue_events.Issue",
                project=self.project,
                assigned_to_org_user=self.org_user,
                assigned_to_team=self.team,
            )

    @freeze_time("2025-06-19T17:47:00Z")
    async def test_issue_stats_endpoint(self):
        """
        Test retrieving 24-hour statistics for a set of issues.
        """
        now = timezone.now()

        # Issue with stats both inside and outside the 24h window
        issue_with_stats = await amake_issue(project=self.project, count=100)
        # This stat is recent and should be in the response
        recent_stat = await baker.amake(
            "issue_events.IssueAggregate",
            issue=issue_with_stats,
            date=now - datetime.timedelta(hours=2),
            count=5,
        )
        # This stat is old and should be filtered out
        await baker.amake(
            "issue_events.IssueAggregate",
            issue=issue_with_stats,
            date=now - datetime.timedelta(hours=25),
            count=20,
        )

        # Issue with no recent statistics
        issue_without_stats = await amake_issue(project=self.project, count=50)

        # Issue belonging to another organization that should not appear
        await baker.amake("issue_events.Issue")

        # Make the API request
        # Construct the URL and query parameters
        url = reverse(
            "api:issue_stats",  # Adjust the name based on your URL resolver
            kwargs={"organization_id_or_slug": self.organization.slug},
        )
        query_params = f"?groups={issue_with_stats.id}&groups={issue_without_stats.id}"

        res = await self.async_client.get(url + query_params)

        # Assertions
        self.assertEqual(res.status_code, 200)
        response_data = res.json()
        self.assertEqual(len(response_data), 2)

        # Convert list to a dict keyed by ID for easier assertions
        results_by_id = {item["id"]: item for item in response_data}

        # --- Assertions for the issue WITH stats ---
        self.assertIn(str(issue_with_stats.id), results_by_id)
        stats_data = results_by_id[str(issue_with_stats.id)]

        self.assertEqual(stats_data["count"], str(issue_with_stats.count))
        self.assertEqual(len(stats_data["stats"]["24h"]), 1)

        # Check the content of the stat point
        stat_point = stats_data["stats"]["24h"][0]
        self.assertEqual(stat_point[0], int(recent_stat.date.timestamp()))
        self.assertEqual(stat_point[1], recent_stat.count)

        # --- Assertions for the issue WITHOUT stats ---
        self.assertIn(str(issue_without_stats.id), results_by_id)
        no_stats_data = results_by_id[str(issue_without_stats.id)]

        self.assertEqual(no_stats_data["count"], str(issue_without_stats.count))
        self.assertEqual(
            len(no_stats_data["stats"]["24h"]), 0
        )  # Should be an empty list

    @freeze_time("2025-06-19T17:47:00Z")
    async def test_issue_stats_endpoint_14d(self):
        """
        Test retrieving 14-day statistics, ensuring data is grouped by day.
        """
        now = timezone.now()

        # Create an issue to test against
        issue = await amake_issue(project=self.project, count=250)

        # Stat from 2 days ago (should be included)
        await baker.amake(
            "issue_events.IssueAggregate",
            issue=issue,
            date=now - datetime.timedelta(days=2, hours=5),
            count=10,
        )

        # Two stats from 5 days ago (should be aggregated into one point)
        await baker.amake(
            "issue_events.IssueAggregate",
            issue=issue,
            date=now - datetime.timedelta(days=5, hours=8),
            count=20,
        )
        await baker.amake(
            "issue_events.IssueAggregate",
            issue=issue,
            date=now - datetime.timedelta(days=5, hours=12),
            count=15,
        )  # Total for this day should be 35

        # Stat from 15 days ago (should be excluded from the result)
        await baker.amake(
            "issue_events.IssueAggregate",
            issue=issue,
            date=now - datetime.timedelta(days=15),
            count=100,
        )

        url = reverse(
            "api:issue_stats",
            kwargs={"organization_id_or_slug": self.organization.slug},
        )
        query_params = f"?groups={issue.id}&statsPeriod=14d"

        res = await self.async_client.get(url + query_params)

        self.assertEqual(res.status_code, 200)
        response_data = res.json()
        self.assertEqual(len(response_data), 1)

        stats_data = response_data[0]
        self.assertEqual(stats_data["id"], str(issue.id))
        self.assertEqual(stats_data["count"], str(issue.count))

        # The key should be "14d" for the daily stats
        self.assertIn("14d", stats_data["stats"])
        daily_stats = stats_data["stats"]["14d"]

        # Expecting 2 data points: one for 2 days ago, one for 5 days ago
        self.assertEqual(len(daily_stats), 2)

        # Sort results by timestamp to ensure consistent order for assertions
        daily_stats.sort(key=lambda x: x[0])

        # --- Assertions for the data point from 5 days ago ---
        day_minus_5_stat = daily_stats[0]
        expected_day_5_ts = (now - datetime.timedelta(days=5)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        self.assertEqual(day_minus_5_stat[0], int(expected_day_5_ts.timestamp()))
        self.assertEqual(day_minus_5_stat[1], 35)  # 20 + 15

        # --- Assertions for the data point from 2 days ago ---
        day_minus_2_stat = daily_stats[1]
        expected_day_2_ts = (now - datetime.timedelta(days=2)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        self.assertEqual(day_minus_2_stat[0], int(expected_day_2_ts.timestamp()))
        self.assertEqual(day_minus_2_stat[1], 10)


class IssueCommitsAPITestCase(GlitchTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.create_user()

    def setUp(self):
        self.client.force_login(self.user)
        self.async_client.force_login(self.user)

    async def test_list_issue_commits_no_release(self):
        issue = await baker.amake(
            "issue_events.Issue", project=self.project, short_id=1
        )
        url = reverse("api:list_issue_commits", kwargs={"issue_id": issue.id})
        res = await self.async_client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), [])

    async def test_list_issue_commits_release_no_commits(self):
        release = await baker.amake(
            "releases.Release", organization=self.organization, data={}
        )
        issue = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            short_id=1,
            first_release=release,
        )
        url = reverse("api:list_issue_commits", kwargs={"issue_id": issue.id})
        res = await self.async_client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), [])

    async def test_list_issue_commits(self):
        commits = [
            {
                "id": "abc123",
                "message": "fix: login bug",
                "authorName": "Alice",
                "authorEmail": "alice@example.com",
            },
            {
                "id": "def456",
                "message": "feat: add logout",
                "authorName": "",
                "authorEmail": "",
            },
        ]
        release = await baker.amake(
            "releases.Release",
            organization=self.organization,
            data={"commits": commits},
        )
        issue = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            short_id=1,
            first_release=release,
        )
        url = reverse("api:list_issue_commits", kwargs={"issue_id": issue.id})
        res = await self.async_client.get(url)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(len(data), 2)
        self.assertEqual(data[0]["id"], "abc123")
        self.assertEqual(data[0]["message"], "fix: login bug")
        self.assertEqual(data[0]["authorName"], "Alice")
        self.assertEqual(data[1]["id"], "def456")

    async def test_list_issue_commits_not_found(self):
        url = reverse("api:list_issue_commits", kwargs={"issue_id": 99999})
        res = await self.async_client.get(url)
        self.assertEqual(res.status_code, 404)


class IssueEventAPIPermissionTestCase(APIPermissionTestCase):
    def setUp(self):
        self.create_org_team_project()
        self.set_client_credentials(self.auth_token.token)
        self.issue = baker.make("issue_events.Issue", project=self.project)

        self.list_url = reverse(
            "api:list_issues",
            kwargs={"organization_id_or_slug": self.organization.slug},
        )

    def test_list(self):
        self.assertGetReqStatusCode(self.list_url, 403)
        self.auth_token.add_permission("event:read")
        self.assertGetReqStatusCode(self.list_url, 200)


class IssueEventTagsAPITestCase(GlitchTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.create_user()

    def setUp(self):
        self.client.force_login(self.user)
        self.async_client.force_login(self.user)

    def get_url(self, issue_id: int) -> str:
        return reverse("api:list_issue_tags", kwargs={"issue_id": issue_id})

    async def test_issue_tags(self):
        issue = await baker.amake("issue_events.Issue", project=self.project)

        key_foo = await baker.amake("issue_events.TagKey", key="foo")
        key_animal = await baker.amake("issue_events.TagKey", key="animal")
        value_bar = await baker.amake("issue_events.TagValue", value="bar")
        value_cat = await baker.amake("issue_events.TagValue", value="cat")
        value_dog = await baker.amake("issue_events.TagValue", value="dog")

        await baker.amake(
            "issue_events.IssueTag",
            issue=issue,
            organization=self.organization,
            tag_key=key_foo,
            tag_value=value_bar,
            count=2,
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=issue,
            organization=self.organization,
            tag_key=key_foo,
            tag_value=value_bar,
            count=1,
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=issue,
            organization=self.organization,
            tag_key=key_animal,
            tag_value=value_cat,
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=issue,
            organization=self.organization,
            tag_key=key_animal,
            tag_value=value_dog,
            count=4,
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=issue,
            organization=self.organization,
            tag_key=key_foo,
            tag_value=value_cat,
            count=4,
        )

        url = self.get_url(issue.id)
        res = await self.async_client.get(url)
        data = res.json()

        # Order is random
        if data[0]["name"] == "animal":
            animal = data[0]
            foo = data[1]
        else:
            animal = data[1]
            foo = data[0]

        self.assertEqual(animal["totalValues"], 5)
        self.assertEqual(animal["topValues"][0]["value"], "dog")
        self.assertEqual(animal["topValues"][0]["count"], 4)
        self.assertEqual(animal["uniqueValues"], 2)

        self.assertEqual(foo["totalValues"], 7)
        self.assertEqual(foo["topValues"][0]["value"], "cat")
        self.assertEqual(foo["topValues"][0]["count"], 4)
        self.assertEqual(foo["uniqueValues"], 2)

    async def test_issue_tags_filter(self):
        issue = await baker.amake("issue_events.Issue", project=self.project)
        value_bar = await baker.amake("issue_events.TagValue", value="bar")
        await baker.amake(
            "issue_events.IssueTag",
            issue=issue,
            organization=self.organization,
            tag_key__key="foo",
            tag_value=value_bar,
        )
        await baker.amake(
            "issue_events.IssueTag",
            issue=issue,
            organization=self.organization,
            tag_key__key="lol",
            tag_value=value_bar,
        )
        await baker.amake(
            "issue_events.IssueEvent", issue=issue, tags={"foo": "bar", "lol": "bar"}
        )
        url = self.get_url(issue.id)
        res = await self.async_client.get(url + "?key=foo")
        self.assertEqual(len(res.json()), 1)

    # Kept synchronous: assertNumQueries cannot observe queries issued on the
    # async DB connection used by the async test client.
    def test_issue_tags_performance(self):
        issue = baker.make("issue_events.Issue", project=self.project)
        key_foo = baker.make("issue_events.TagKey", key="foo")
        key_animal = baker.make("issue_events.TagKey", key="animal")
        value_bar = baker.make("issue_events.TagValue", value="bar")
        value_cat = baker.make("issue_events.TagValue", value="cat")
        value_dog = baker.make("issue_events.TagValue", value="dog")
        quantity = 2

        baker.make(
            "issue_events.IssueTag",
            issue=issue,
            tag_key=key_foo,
            tag_value=value_bar,
            count=5,
            _quantity=quantity,
            _bulk_create=True,
        )
        baker.make(
            "issue_events.IssueTag",
            tag_key=key_foo,
            tag_value=value_bar,
            _quantity=quantity,
            _bulk_create=True,
        )
        baker.make(
            "issue_events.IssueTag",
            issue=issue,
            tag_key=key_animal,
            tag_value=value_cat,
            count=5,
            _quantity=quantity,
            _bulk_create=True,
        )
        baker.make(
            "issue_events.IssueTag",
            _quantity=quantity,
            _bulk_create=True,
        )
        baker.make(
            "issue_events.IssueTag",
            issue=issue,
            tag_key=key_animal,
            tag_value=value_dog,
            count=5,
            _quantity=quantity,
            _bulk_create=True,
        )

        url = self.get_url(issue.id)
        with self.assertNumQueries(2):  # Includes many auth related queries
            start = timer()
            self.client.get(url)
            end = timer()
        logger.info(end - start)


class OrganizationScopedIssueAPITestCase(GlitchTestCase):
    """Org-scoped twins of the bare ``/issues/{id}/`` routes.

    Each twin must scope on the slug in the path, not merely on membership.
    ``other_organization`` is one the user *is* a member of, so a result
    leaking through it proves the slug is being ignored rather than merely
    proving that membership filtering works.
    """

    @classmethod
    def setUpTestData(cls):
        cls.create_user()
        cls.other_organization = baker.make("organizations_ext.Organization")
        cls.other_organization.add_user(cls.user, OrganizationUserRole.ADMIN)

    def setUp(self):
        self.async_client.force_login(self.user)

    def detail_url(self, organization_slug: str, issue_id: int) -> str:
        return reverse(
            "api:get_organization_issue",
            kwargs={"organization_id_or_slug": organization_slug, "issue_id": issue_id},
        )

    def commits_url(self, organization_slug: str, issue_id: int) -> str:
        return reverse(
            "api:list_organization_issue_commits",
            kwargs={"organization_id_or_slug": organization_slug, "issue_id": issue_id},
        )

    def delete_url(self, organization_slug: str, issue_id: int) -> str:
        return reverse(
            "api:delete_organization_issue",
            kwargs={"organization_id_or_slug": organization_slug, "issue_id": issue_id},
        )

    def tags_url(self, organization_slug: str, issue_id: int) -> str:
        return reverse(
            "api:list_organization_issue_tags",
            kwargs={"organization_id_or_slug": organization_slug, "issue_id": issue_id},
        )

    async def test_retrieve(self):
        issue = await amake_issue(project=self.project, short_id=1)
        res = await self.async_client.get(
            self.detail_url(self.organization.slug, issue.id)
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["id"], str(issue.id))

    async def test_retrieve_wrong_organization(self):
        issue = await amake_issue(project=self.project, short_id=1)
        res = await self.async_client.get(
            self.detail_url(self.other_organization.slug, issue.id)
        )
        self.assertEqual(res.status_code, 404)

    async def test_retrieve_unaffiliated_organization(self):
        issue = await amake_issue(project=self.project, short_id=1)
        unaffiliated = await baker.amake("organizations_ext.Organization")
        res = await self.async_client.get(self.detail_url(unaffiliated.slug, issue.id))
        self.assertEqual(res.status_code, 404)

    async def test_retrieve_not_my_issue(self):
        not_my_issue = await amake_issue()
        res = await self.async_client.get(
            self.detail_url(self.organization.slug, not_my_issue.id)
        )
        self.assertEqual(res.status_code, 404)

    async def test_list_commits(self):
        release = await baker.amake(
            "releases.Release",
            organization=self.organization,
            data={"commits": [{"id": "abc123", "message": "fix: login bug"}]},
        )
        issue = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            short_id=1,
            first_release=release,
        )
        res = await self.async_client.get(
            self.commits_url(self.organization.slug, issue.id)
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["id"], "abc123")

    async def test_list_commits_wrong_organization(self):
        release = await baker.amake(
            "releases.Release",
            organization=self.organization,
            data={"commits": [{"id": "abc123", "message": "fix: login bug"}]},
        )
        issue = await baker.amake(
            "issue_events.Issue",
            project=self.project,
            short_id=1,
            first_release=release,
        )
        res = await self.async_client.get(
            self.commits_url(self.other_organization.slug, issue.id)
        )
        self.assertEqual(res.status_code, 404)

    async def test_delete(self):
        issue = await baker.amake("issue_events.Issue", project=self.project)
        res = await self.async_client.delete(
            self.delete_url(self.organization.slug, issue.id)
        )
        self.assertEqual(res.status_code, 204)

    async def test_delete_wrong_organization(self):
        """A mismatched slug must 404 *and* leave the issue intact."""
        issue = await baker.amake("issue_events.Issue", project=self.project)
        res = await self.async_client.delete(
            self.delete_url(self.other_organization.slug, issue.id)
        )
        self.assertEqual(res.status_code, 404)
        await issue.arefresh_from_db()
        self.assertFalse(issue.is_deleted)

    async def test_tags(self):
        issue = await baker.amake("issue_events.Issue", project=self.project)
        key_foo = await baker.amake("issue_events.TagKey", key="foo")
        value_bar = await baker.amake("issue_events.TagValue", value="bar")
        await baker.amake(
            "issue_events.IssueTag",
            issue=issue,
            organization=self.organization,
            tag_key=key_foo,
            tag_value=value_bar,
            count=2,
        )
        res = await self.async_client.get(
            self.tags_url(self.organization.slug, issue.id)
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["key"], "foo")
        self.assertEqual(data[0]["totalValues"], 2)

    async def test_tags_wrong_organization(self):
        issue = await baker.amake("issue_events.Issue", project=self.project)
        key_foo = await baker.amake("issue_events.TagKey", key="foo")
        value_bar = await baker.amake("issue_events.TagValue", value="bar")
        await baker.amake(
            "issue_events.IssueTag",
            issue=issue,
            tag_key=key_foo,
            tag_value=value_bar,
            count=2,
        )
        res = await self.async_client.get(
            self.tags_url(self.other_organization.slug, issue.id)
        )
        self.assertEqual(res.status_code, 404)


class ShortIdAPITestCase(GlitchTestCase):
    """Short IDs like ``MY-APP-1A`` resolve to issues within the path's org.

    The user is a member of ``other_organization`` too, so a hit leaking from
    it means the org slug is ignored, not merely that membership is checked.
    """

    @classmethod
    def setUpTestData(cls):
        cls.create_user()
        cls.other_organization = baker.make("organizations_ext.Organization")
        cls.other_organization.add_user(cls.user, OrganizationUserRole.ADMIN)
        # Hyphenated slug: the code is whatever follows the last hyphen
        cls.app_project = baker.make(
            "projects.Project", organization=cls.organization, name="My App"
        )
        cls.other_org_project = baker.make(
            "projects.Project", organization=cls.other_organization, name="My App"
        )

    def setUp(self):
        self.async_client.force_login(self.user)

    def lookup_url(self, short_id: str, organization_id_or_slug=None):
        return reverse(
            "api:get_issue_by_short_id",
            kwargs={
                "organization_id_or_slug": organization_id_or_slug
                or self.organization.slug,
                "short_id": short_id,
            },
        )

    async def test_lookup(self):
        self.assertEqual(self.app_project.slug, "my-app")
        issue = await amake_issue(project=self.app_project, short_id=42)
        await amake_issue(project=self.app_project, short_id=43, is_deleted=True)
        await amake_issue(project=self.other_org_project, short_id=44)

        for short_id in ["MY-APP-1A", "my-app-1a"]:
            with self.subTest(short_id=short_id):
                res = await self.async_client.get(self.lookup_url(short_id))
                self.assertEqual(res.status_code, 200)
                data = res.json()
                self.assertEqual(data["organizationSlug"], self.organization.slug)
                self.assertEqual(data["projectSlug"], "my-app")
                self.assertEqual(data["groupId"], str(issue.id))
                self.assertEqual(data["group"]["id"], str(issue.id))
                self.assertEqual(data["shortId"], "MY-APP-1A")

        for short_id in [
            "MY-APP-1B",  # deleted
            "MY-APP-1C",  # exists only in another org the user belongs to
            "MY-APP-1D",  # no such issue
            "APP-1A",  # wrong project slug
            "MY-APP-ZZ",  # not base32
            "MYAPP",  # no hyphen
            "MY-APP-" + "V" * 7,  # overflows the column
        ]:
            with self.subTest(short_id=short_id):
                res = await self.async_client.get(self.lookup_url(short_id))
                self.assertEqual(res.status_code, 404)

        res = await self.async_client.get(
            self.lookup_url("MY-APP-1C", self.other_organization.slug)
        )
        self.assertEqual(res.status_code, 200)

    async def test_lookup_by_org_id(self):
        """The path may hold the org id; the output still names the org slug."""
        issue = await amake_issue(project=self.app_project, short_id=42)

        res = await self.async_client.get(
            self.lookup_url("MY-APP-1A", self.organization.id)
        )

        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["organizationSlug"], self.organization.slug)
        self.assertEqual(data["groupId"], str(issue.id))

    async def test_lookup_non_member(self):
        stranger_org = await baker.amake("organizations_ext.Organization")
        stranger_project = await baker.amake(
            "projects.Project", organization=stranger_org, name="My App"
        )
        await amake_issue(project=stranger_project, short_id=42)

        for org in [stranger_org.slug, stranger_org.id]:
            with self.subTest(org=org):
                res = await self.async_client.get(self.lookup_url("MY-APP-1A", org))
                self.assertEqual(res.status_code, 404)

    async def test_lookup_deleted_project(self):
        await amake_issue(project=self.app_project, short_id=42)
        await Project.objects.filter(id=self.app_project.id).aupdate(is_deleted=True)

        res = await self.async_client.get(self.lookup_url("MY-APP-1A"))

        self.assertEqual(res.status_code, 404)

    # Kept synchronous: assertNumQueries cannot observe queries issued on the
    # async DB connection used by the async test client.
    def test_lookup_query_count(self):
        """Membership, role and the org slug all ride on the one issue query."""
        make_issue(project=self.app_project, short_id=42)
        self.client.force_login(self.user)

        with self.assertNumQueries(1):
            res = self.client.get(self.lookup_url("MY-APP-1A", self.organization.id))
        self.assertEqual(res.status_code, 200)

        with self.assertNumQueries(2):  # + the slug lookup
            res = self.client.get(self.lookup_url("MY-APP-1A"))
        self.assertEqual(res.status_code, 200)

    async def test_list_direct_hit_ignores_other_orgs(self):
        """Another org's project with the same slug and short ID, created first
        so it would win an unscoped lookup, must not hide this org's issue."""
        await amake_issue(project=self.other_org_project, short_id=42)
        issue = await amake_issue(project=self.app_project, short_id=42)
        url = reverse(
            "api:list_issues",
            kwargs={"organization_id_or_slug": self.organization.slug},
        )

        res = await self.async_client.get(url + "?query=MY-APP-1A&shortIdLookup=1")

        self.assertEqual(res.headers.get("X-Sentry-Direct-Hit"), "1")
        self.assertEqual([row["id"] for row in res.json()], [str(issue.id)])

    async def test_list_direct_hit(self):
        issue = await amake_issue(project=self.app_project, short_id=42)
        # Text search alone would return this one too
        decoy = await amake_issue(project=self.app_project, short_id=1)
        await IssueIndex.objects.filter(issue=decoy).aupdate(
            fts_document=SearchVector(Value("my-app-1a my-app-1b"))
        )
        org_url = reverse(
            "api:list_issues",
            kwargs={"organization_id_or_slug": self.organization.slug},
        )
        project_url = reverse(
            "api:list_project_issues",
            kwargs={
                "organization_id_or_slug": self.organization.slug,
                "project_slug": self.app_project.slug,
            },
        )
        other_project = await baker.amake(
            "projects.Project", organization=self.organization, name="Other"
        )
        for url in [org_url, project_url]:
            with self.subTest(url=url):
                res = await self.async_client.get(
                    url + "?query=my-app-1a&shortIdLookup=1"
                )
                self.assertEqual([i["id"] for i in res.json()], [str(issue.id)])
                self.assertEqual(res.headers.get("X-Sentry-Direct-Hit"), "1")

                # Opt-in: without the flag it is a plain text search
                res = await self.async_client.get(url + "?query=my-app-1a")
                self.assertEqual([i["id"] for i in res.json()], [str(decoy.id)])
                self.assertNotIn("X-Sentry-Direct-Hit", res.headers)

        # A hit ignores the other filters
        res = await self.async_client.get(
            org_url + f"?query=my-app-1a&shortIdLookup=1&project={other_project.id}"
        )
        self.assertEqual([i["id"] for i in res.json()], [str(issue.id)])

        # The Kelvin sign case-folds to "k" but is not base32
        res = await self.async_client.get(
            org_url + "?query=my-app-%E2%84%AA&shortIdLookup=1"
        )
        self.assertEqual(res.status_code, 200)

        # A short ID with no match falls back to text search
        res = await self.async_client.get(org_url + "?query=my-app-1b&shortIdLookup=1")
        self.assertEqual([i["id"] for i in res.json()], [str(decoy.id)])
        self.assertNotIn("X-Sentry-Direct-Hit", res.headers)

        # The project list only direct-hits its own project's short IDs
        other_project_url = reverse(
            "api:list_project_issues",
            kwargs={
                "organization_id_or_slug": self.organization.slug,
                "project_slug": other_project.slug,
            },
        )
        res = await self.async_client.get(
            other_project_url + "?query=MY-APP-1A&shortIdLookup=1"
        )
        self.assertEqual(res.json(), [])
        self.assertNotIn("X-Sentry-Direct-Hit", res.headers)


class ProjectBulkUpdateAPITestCase(GlitchTestCase):
    """PUT /projects/{org}/{project}/issues/, the bulk update sentry-cli uses"""

    @classmethod
    def setUpTestData(cls):
        cls.create_user()
        cls.url = reverse(
            "api:list_project_issues",
            kwargs={
                "organization_id_or_slug": cls.organization.slug,
                "project_slug": cls.project.slug,
            },
        )

    def setUp(self):
        self.async_client.force_login(self.user)

    async def put(self, query: str, data: dict):
        return await self.async_client.put(
            f"{self.url}?{query}", data, content_type="application/json"
        )

    async def statuses(self, issues) -> list[int]:
        return [
            status
            async for status in IssueIndex.objects.filter(issue__in=issues)
            .order_by("issue_id")
            .values_list("status", flat=True)
        ]

    async def put_and_run_task(self, query: str, data: dict):
        """PUT, then run the queued background task for issues past the first 50"""
        queued_tasks = []

        async def capture_task(**kwargs):
            queued_tasks.append(deepcopy(kwargs))

        enqueue = AsyncMock(side_effect=capture_task)
        with patch("apps.issue_events.api.issues.update_issues_task", aenqueue=enqueue):
            res = await self.put(query, data)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(queued_tasks), 1)
        await asyncio.wait_for(update_issues_task.func(**queued_tasks[0]), timeout=30)

    async def test_status_filter_applies_to_background_batches(self):
        """An ignored ?status= filter would update every issue in the project"""
        resolved = [
            await amake_issue(project=self.project, status=EventStatus.RESOLVED)
            for _ in range(51)
        ]
        unresolved = await amake_issue(project=self.project)

        await self.put_and_run_task("status=resolved", {"status": "ignored"})

        self.assertEqual(
            await self.statuses(resolved), [EventStatus.IGNORED] * len(resolved)
        )
        self.assertEqual(await self.statuses([unresolved]), [EventStatus.UNRESOLVED])

    async def test_by_org_id(self):
        """The path may name the org by id; the background batches still get
        the org's real slug, which the task resolves the org from."""
        issues = [await amake_issue(project=self.project) for _ in range(51)]
        self.url = reverse(
            "api:list_project_issues",
            args=[str(self.organization.id), self.project.slug],
        )

        await self.put_and_run_task("", {"status": "resolved"})

        self.assertEqual(
            await self.statuses(issues), [EventStatus.RESOLVED] * len(issues)
        )

    async def test_every_change_reaches_background_batches(self):
        """Status, assignment and release apply to all issues, not just the first
        50, even when the status change takes issues out of the ?status= filter"""
        release = await baker.amake("releases.Release", organization=self.organization)
        await release.projects.aadd(self.project)
        issues = [await amake_issue(project=self.project) for _ in range(51)]

        ids = "&".join(f"id={issue.id}" for issue in issues)
        await self.put_and_run_task(
            f"{ids}&status=unresolved",
            {"status": "resolvedInNextRelease", "assignedTo": f"user:{self.user.id}"},
        )

        self.assertEqual(
            await self.statuses(issues), [EventStatus.RESOLVED] * len(issues)
        )
        changed = Issue.objects.filter(
            id__in=[i.id for i in issues],
            resolved_in_release=release,
            assigned_to_org_user__user=self.user,
        )
        self.assertEqual(await changed.acount(), len(issues))

        # Any other status clears the release
        await self.put_and_run_task("status=resolved", {"status": "unresolved"})
        self.assertFalse(
            await Issue.objects.filter(resolved_in_release__isnull=False).aexists()
        )

    async def test_selection(self):
        other_project = await baker.amake(
            "projects.Project", organization=self.organization
        )
        unresolved = await amake_issue(project=self.project)
        resolved = await amake_issue(project=self.project, status=EventStatus.RESOLVED)
        other = await amake_issue(project=other_project)

        # No id and no status: unresolved issues of this project only.
        # "muted" is sentry-cli's name for ignored.
        res = await self.put("", {"status": "muted"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            await self.statuses([unresolved, resolved, other]),
            [EventStatus.IGNORED, EventStatus.RESOLVED, EventStatus.UNRESOLVED],
        )

        # An id from another project is not updated
        res = await self.put(
            f"id={resolved.id}&id={other.id}", {"status": "resolvedInNextRelease"}
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(await self.statuses([other]), [EventStatus.UNRESOLVED])

        res = await self.put(f"id={unresolved.id}", {"status": "resolvedInNextRelease"})
        self.assertEqual(await self.statuses([unresolved]), [EventStatus.RESOLVED])

    async def test_rejected(self):
        issue = await amake_issue(project=self.project)
        for query, data in [
            ("", {"assignedTo": None}),  # non-status change needs id
            ("", {"merge": 1}),
            ("status=bogus", {"status": "resolved"}),
        ]:
            with self.subTest(query=query, data=data):
                res = await self.put(query, data)
                self.assertEqual(res.status_code, 400)
        self.assertEqual(await self.statuses([issue]), [EventStatus.UNRESOLVED])

        other_org_url = reverse(
            "api:list_project_issues",
            kwargs={
                "organization_id_or_slug": "not-a-member",
                "project_slug": self.project.slug,
            },
        )
        res = await self.async_client.put(
            other_org_url, {"status": "resolved"}, content_type="application/json"
        )
        self.assertEqual(res.status_code, 404)
