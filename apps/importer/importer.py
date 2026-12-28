import json
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import tablib
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db.models import Q
from django.db.models.functions import Lower
from django.urls import reverse
from import_export.resources import ModelResource

from apps.organizations_ext.constants import OrganizationUserRole
from apps.organizations_ext.models import OrganizationUser
from apps.organizations_ext.resources import (
    OrganizationResource,
    OrganizationUserResource,
)
from apps.projects.models import Project
from apps.projects.resources import ProjectKeyResource, ProjectResource
from apps.teams.models import Team
from apps.teams.resources import TeamResource
from apps.users.models import User
from apps.users.resources import UserResource
from glitchtip.ssrf_protection import (
    request_with_validated_redirects,
    safe_session,
)

from .exceptions import ImporterException

MAX_IMPORTER_PAGES = 100
# Decompressed bytes a web import may read. The list limit bounds memory: a list
# is held whole, and parsed JSON can take many times its size. The import limit
# bounds the work, since every team adds a list of its members.
MAX_WEB_LIST_BYTES = 10 * 1024 * 1024
MAX_WEB_IMPORT_BYTES = 50 * 1024 * 1024


# Web imports match rows inside the importing org and never take the remote's ids.
class ScopedOrganizationUserResource(OrganizationUserResource):
    class Meta(OrganizationUserResource.Meta):
        fields = ("user", "organization", "role", "email")


class ScopedProjectResource(ProjectResource):
    class Meta(ProjectResource.Meta):
        fields = ("created", "slug", "name", "organization", "platform")
        import_id_fields = ("organization", "slug")


class ScopedTeamResource(TeamResource):
    class Meta(TeamResource.Meta):
        fields = ("slug", "created", "organization", "projects", "members")
        import_id_fields = ("organization", "slug")


@dataclass(frozen=True)
class ImportResources:
    org_user: type[OrganizationUserResource]
    project: type[ProjectResource]
    team: type[TeamResource]
    scoped: bool


# A whole-instance migration keeps ids, so DSN project ids still work.
INSTANCE_RESOURCES = ImportResources(
    OrganizationUserResource, ProjectResource, TeamResource, scoped=False
)
SCOPED_RESOURCES = ImportResources(
    ScopedOrganizationUserResource,
    ScopedProjectResource,
    ScopedTeamResource,
    scoped=True,
)


def import_rows(resource: ModelResource, rows: list[dict]) -> None:
    """Import rows, reading every value by its key.

    Don't assign to ``Dataset.dict`` instead. It takes the headers from the first
    row and the values of later rows by position, so a remote that reorders a
    row's keys could put its own value under any column, organization included.
    """
    # A column no row has is left out: present but null would overwrite.
    columns = [
        field.column_name
        for field in resource.get_import_fields()
        if any(field.column_name in row for row in rows)
    ]
    dataset = tablib.Dataset(headers=columns)
    for row in rows:
        dataset.append([row.get(column) for column in columns])
    resource.import_data(dataset, raise_errors=True)


class GlitchTipImporter:
    """
    Generic importer tool to use with cli or web

    If used by a non server admin, it's important to assume all incoming
    JSON is hostile and not from a real GT server. Foreign Key ids could be
    faked and used to elevate privileges. Always confirm new data is associated with
    appropriate organization. Imported member roles are capped at max_role, the
    importing user's own role.

    create_users should be False unless running as superuser/management command
    """

    def __init__(
        self, url: str, auth_token: str, organization_slug: str, create_users=False
    ):
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {auth_token}"}
        self.create_users = create_users
        self.organization_slug = organization_slug
        self.organization_id = None
        self.resources = SCOPED_RESOURCES
        self.max_role = OrganizationUserRole.OWNER
        self.created_project_slugs: set[str] = set()
        self.import_bytes = 0
        self.list_bytes = 0
        self.organization_url = reverse(
            "api:get_organization", args=[self.organization_slug]
        )
        self.organization_users_url = reverse(
            "api:list_organization_members", args=[self.organization_slug]
        )
        self.projects_url = reverse(
            "api:list_organization_projects", args=[self.organization_slug]
        )
        self.teams_url = reverse("api:list_teams", args=[self.organization_slug])

    async def run(self, organization_id=None, max_role=OrganizationUserRole.OWNER):
        """Set organization_id to None to import (superuser only)"""
        self.max_role = max_role
        if organization_id is None:
            self.resources = INSTANCE_RESOURCES
            await self.import_organization()
        else:
            self.organization_id = organization_id
        await self.import_organization_users()
        await self.import_projects()
        await self.import_teams()

    async def read_json(self, res: aiohttp.ClientResponse):
        """Decode a response, without holding more of it than an import may read.

        ``res.json()`` reads the whole body first, and a small compressed body
        can expand to any size.
        """
        body = bytearray()
        while chunk := await res.content.read(64 * 1024):
            self.list_bytes += len(chunk)
            self.import_bytes += len(chunk)
            if self.resources.scoped and (
                self.list_bytes > MAX_WEB_LIST_BYTES
                or self.import_bytes > MAX_WEB_IMPORT_BYTES
            ):
                raise ImporterException(
                    "This organization is too large to import here. "
                    "Contact your server's administrator or support."
                )
            body += chunk
        try:
            return json.loads(body)
        except (ValueError, RecursionError) as err:
            raise ImporterException(
                f"The remote server answered {res.status} without valid JSON"
            ) from err

    async def get(self, url: str):
        data = []
        self.list_bytes = 0
        next_url = url
        seen_urls = {url}
        pages_fetched = 0
        allow_private = settings.GLITCHTIP_ALLOW_PRIVATE_IPS
        async with safe_session(allow_private) as session:
            while next_url:
                async with await request_with_validated_redirects(
                    session,
                    "GET",
                    next_url,
                    headers=self.headers,
                    allow_private=allow_private,
                ) as res:
                    response_data = await self.read_json(res)
                    if not isinstance(response_data, list):
                        if data:
                            raise ImporterException(
                                "Importer expected a list of results but got "
                                f"{type(response_data).__name__}"
                            )
                        return response_data
                    data.extend(response_data)
                    pages_fetched += 1
                    next_url = self.get_next_url(res, next_url)
                    if next_url:
                        if next_url in seen_urls:
                            # The remote is pointing back at a page already
                            # fetched. GlitchTip's own last page does exactly
                            # this, so treat a repeat as the end of the results
                            # rather than crawling until the page cap.
                            break
                        seen_urls.add(next_url)
                        if pages_fetched >= MAX_IMPORTER_PAGES:
                            raise ImporterException(
                                "Importer pagination exceeded "
                                f"{MAX_IMPORTER_PAGES} pages"
                            )
        return data

    @staticmethod
    def get_next_url(res: aiohttp.ClientResponse, current_url: str) -> str | None:
        link_header = res.headers.get("Link")
        if not link_header:
            return None

        for link in link_header.split(","):
            parts = [part.strip() for part in link.split(";")]
            if not parts or not parts[0].startswith("<") or not parts[0].endswith(">"):
                continue
            link_url = parts[0][1:-1]
            params = {}
            for part in parts[1:]:
                key, _, value = part.partition("=")
                params[key.lower()] = value.strip('"')
            # A remote that omits the flag entirely still gets followed; only an
            # explicit "false" means there is nothing after this page. The loop
            # guard in get() is what bounds a remote whose flag never flips.
            if params.get("rel") == "next" and params.get("results") != "false":
                return GlitchTipImporter.rebase_url(current_url, link_url)
        return None

    @staticmethod
    def rebase_url(current_url: str, link_url: str) -> str:
        """Re-anchor a pagination link onto the origin we are already reading.

        Pagination links are absolute, and a server builds them from whatever it
        believes its own public address to be rather than from the address the
        request arrived on -- a reverse proxy, a port-forward, or plain http in
        front of an https-configured install is enough to make the two differ.
        Following one verbatim would send the caller's auth token to a host the
        operator never named, so take only the path and query from it. The first
        page is fetched at the operator's own URL and every page after it is
        anchored to the page before, so the token cannot leave that origin --
        whether the difference was a misconfigured proxy or a hostile remote
        trying to collect the token.
        """
        current = urlsplit(current_url)
        link = urlsplit(link_url)
        # Not urljoin: it reads a path starting with "//" as another host.
        return urlunsplit((current.scheme, current.netloc, link.path, link.query, ""))

    async def import_organization(self):
        resource = OrganizationResource()
        data = await self.get(self.url + self.organization_url)
        self.organization_id = data["id"]  # TODO unsafe for web usage
        await sync_to_async(import_rows)(resource, [data])

    async def import_organization_users(self):
        resource = self.resources.org_user()
        org_users = await self.get(self.url + self.organization_users_url)
        if self.resources.scoped:
            org_users = await self.new_members(org_users)
        if not org_users:
            return
        if self.create_users:
            user_resource = UserResource()
            users_list = [
                org_user["user"] for org_user in org_users if org_user is not None
            ]
            users = [
                {k: v for k, v in user.items() if k in ["id", "email", "name"]}
                for user in users_list
            ]
            await sync_to_async(import_rows)(user_resource, users)
            # Resolve every imported user in one query. The rows were just
            # written above, so look them up by the email the remote reported
            # rather than trusting its primary keys.
            user_ids_by_email = {
                email: pk
                async for email, pk in User.objects.filter(
                    email__in=[user["email"] for user in users]
                ).values_list("email", "pk")
            }

        for org_user in org_users:
            org_user["organization"] = self.organization_id
            org_user["role"] = min(
                OrganizationUserRole.from_string(org_user["role"]), self.max_role
            )
            if self.create_users:
                org_user["user"] = user_ids_by_email.get(org_user["user"]["email"])
            else:
                org_user["user"] = None
        await sync_to_async(import_rows)(resource, org_users)

    def members_by_email(self, emails: list[str | None]):
        """This org's members whose invite or account email matches, ignoring case."""
        lowered = {email.lower() for email in emails if email}
        return (
            OrganizationUser.objects.filter(organization_id=self.organization_id)
            .annotate(email_lower=Lower("email"), user_email_lower=Lower("user__email"))
            .filter(Q(email_lower__in=lowered) | Q(user_email_lower__in=lowered))
        )

    async def new_members(self, org_users: list[dict]) -> list[dict]:
        """Drop rows for emails already in the org; an import never edits a member."""
        taken = {
            email
            async for pair in self.members_by_email(
                [org_user.get("email") for org_user in org_users]
            ).values_list("email_lower", "user_email_lower")
            for email in pair
        }
        new = []
        for org_user in org_users:
            email = (org_user.get("email") or "").lower()
            if email in taken:
                continue
            if email:
                taken.add(email)
            new.append(org_user)
        return new

    async def local_project_ids(self, slugs: list[str]) -> dict[str, int]:
        return {
            slug: pk
            async for slug, pk in Project.objects.filter(
                organization_id=self.organization_id, slug__in=slugs
            ).values_list("slug", "pk")
        }

    async def import_projects(self):
        projects = await self.get(self.url + self.projects_url)
        # import_id_fields other than "id" need headers, so an empty list raises.
        if not projects:
            return
        if self.resources.scoped:
            existing = {
                slug: is_deleted
                async for slug, is_deleted in Project.objects.filter(
                    organization_id=self.organization_id,
                    slug__in=[project["slug"] for project in projects],
                ).values_list("slug", "is_deleted")
            }
            if deleted := [slug for slug, is_deleted in existing.items() if is_deleted]:
                raise ImporterException(
                    "Deleted projects with these slugs are still being removed: "
                    f"{', '.join(deleted)}. Retry once they are gone."
                )
            # An import never edits a project, or links an imported team to one.
            projects = [p for p in projects if p["slug"] not in existing]
            if not projects:
                return
            self.created_project_slugs = {project["slug"] for project in projects}
        for project in projects:
            project["organization"] = self.organization_id
        await sync_to_async(import_rows)(self.resources.project(), projects)
        # Web-imported projects get new ids, so their DSNs change regardless;
        # each keeps the fresh key it was created with.
        if not self.resources.scoped:
            await self.import_project_keys([project["slug"] for project in projects])

    async def import_project_keys(self, slugs: list[str]):
        project_ids = await self.local_project_ids(slugs)
        project_keys = []
        for slug in slugs:
            if slug not in project_ids:
                continue
            keys = await self.get(
                self.url
                + reverse("api:list_project_keys", args=[self.organization_slug, slug])
            )
            for key in keys:
                key["project"] = project_ids[slug]
                key["public_key"] = key["public"]
                project_keys.append(key)
        if not project_keys:
            return
        await sync_to_async(import_rows)(ProjectKeyResource(), project_keys)

    async def import_teams(self):
        resource = self.resources.team()
        teams = await self.get(self.url + self.teams_url)
        if not teams:
            return
        if self.resources.scoped:
            existing = {
                slug
                async for slug in Team.objects.filter(
                    organization_id=self.organization_id,
                    slug__in=[team["slug"] for team in teams],
                ).values_list("slug", flat=True)
            }
            # An import never edits a team; its members and projects would be replaced.
            teams = [team for team in teams if team["slug"] not in existing]
            if not teams:
                return
        for team in teams:
            team["organization"] = self.organization_id
            slugs = [d["slug"] for d in team["projects"]]
            if self.resources.scoped:
                slugs = [slug for slug in slugs if slug in self.created_project_slugs]
            project_ids = await self.local_project_ids(slugs)
            team["projects"] = ",".join(map(str, project_ids.values()))
            team_members = await self.get(
                self.url
                + reverse(
                    "api:list_team_organization_members",
                    args=[self.organization_slug, team["slug"]],
                )
            )
            team["members"] = ",".join(
                [
                    str(i)
                    async for i in self.members_by_email(
                        [d["email"] for d in team_members]
                    ).values_list("pk", flat=True)
                ]
            )
        await sync_to_async(import_rows)(resource, teams)

    async def check_auth(self):
        allow_private = settings.GLITCHTIP_ALLOW_PRIVATE_IPS
        async with (
            safe_session(allow_private) as session,
            await request_with_validated_redirects(
                session,
                "GET",
                self.url + "/api/0/",
                headers=self.headers,
                allow_private=allow_private,
            ) as res,
        ):
            data = await self.read_json(res)
            if res.status != 200 or not isinstance(data, dict) or not data.get("user"):
                raise ImporterException("Bad auth token")
