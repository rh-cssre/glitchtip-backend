from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import aget_user
from django.core.cache import cache
from django.db.models import Exists, OuterRef, QuerySet
from django.db.utils import IntegrityError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import aget_object_or_404
from django.utils import timezone
from ninja import Router, Status
from ninja.errors import HttpError, Throttled, ValidationError
from ninja.pagination import paginate
from organizations.backends import invitation_backend

from apps.teams.models import Team
from apps.teams.schema import OrganizationDetailSchema
from apps.users.models import User
from apps.users.utils import ais_user_registration_open
from glitchtip.api.authentication import AuthHttpRequest
from glitchtip.api.permissions import (
    OrgScopedHttpRequest,
    has_permission,
    org_scoped,
    org_scoped_list,
)

from .constants import OrganizationUserRole
from .invitation_backend import InvitationTokenGenerator
from .models import Organization, OrganizationOwner, OrganizationUser
from .queryset_utils import (
    annotate_actor_role,
    get_organizations_queryset,
    prefetch_organization_details,
    select_organization_user_details,
)
from .schema import (
    AcceptInviteIn,
    AcceptInviteSchema,
    OrganizationInSchema,
    OrganizationSchema,
    OrganizationUserDetailSchema,
    OrganizationUserIn,
    OrganizationUserInviteSchema,
    OrganizationUserSchema,
    OrganizationUserUpdateSchema,
)
from .utils import is_member_guard_violation, is_organization_creation_open

router = Router()

"""
GET /api/0/organizations/
POST /api/0/organizations/ (Not in sentry)
GET /api/0/organizations/{organization_slug}/
PUT /api/0/organizations/{organization_slug}/
DELETE /api/0/organizations/{organization_slug}/ (Not in sentry)
GET /api/0/organizations/{organization_slug}/members/
GET /api/0/organizations/{organization_slug}/members/{member_id}/
POST /api/0/organizations/{organization_slug}/members/{member_id}/
DELETE /api/0/organizations/{organization_slug}/members/{member_id}/
GET /api/0/teams/{organization_slug}/{team_slug}/members/ (Not documented in sentry)
"""


@router.get("organizations/", response=list[OrganizationSchema], by_alias=True)
@paginate
@has_permission(["org:read", "org:write", "org:admin"])
async def list_organizations(
    request: AuthHttpRequest,
    response: HttpResponse,
    owner: bool | None = None,
    query: str | None = None,
    sortBy: str | None = None,
):
    """Return list of all organizations the user has access to."""
    return get_organizations_queryset(request.auth.user_id).order_by("name")


def organization_details(qs: QuerySet[Organization], user_id: int):
    return prefetch_organization_details(
        annotate_actor_role(qs, user_id, "pk"), user_id
    )


@router.get(
    "organizations/{slug:organization_id_or_slug}/",
    response=OrganizationDetailSchema,
    by_alias=True,
)
@org_scoped(["org:read", "org:write", "org:admin"], Organization)
async def get_organization(
    request: OrgScopedHttpRequest,
    qs: QuerySet[Organization],
    organization_id_or_slug: str,
):
    """Return Organization with project and team details."""
    return await aget_object_or_404(organization_details(qs, request.auth.user_id))


@router.post("organizations/", response={201: OrganizationDetailSchema}, by_alias=True)
@has_permission(["org:write", "org:admin"])
async def create_organization(request: AuthHttpRequest, payload: OrganizationInSchema):
    """
    Create new organization
    The first organization on a server is always allowed to be created.
    Afterwards, ENABLE_ORGANIZATION_CREATION is checked.
    Superusers are always allowed to create organizations.
    """
    user = await aget_object_or_404(User, id=request.auth.user_id)
    if not await is_organization_creation_open() and not user.is_superuser:
        raise HttpError(403, "Organization creation is not open")
    organization = await Organization.objects.acreate(**payload.dict())
    await organization.aadd_user(user)

    return Status(
        201,
        await get_organizations_queryset(user.id, add_details=True).aget(
            id=organization.id
        ),
    )


@router.put(
    "organizations/{slug:organization_id_or_slug}/",
    response=OrganizationDetailSchema,
    by_alias=True,
)
@org_scoped(["org:write", "org:admin"], Organization)
async def update_organization(
    request: OrgScopedHttpRequest,
    qs: QuerySet[Organization],
    organization_id_or_slug: str,
    payload: OrganizationInSchema,
):
    """Update an organization."""
    organization = await aget_object_or_404(
        organization_details(qs, request.auth.user_id)
    )
    for attr, value in payload.dict(exclude_unset=True).items():
        setattr(organization, attr, value)
    await organization.asave()
    return organization


@router.delete(
    "organizations/{slug:organization_id_or_slug}/",
    response={204: None},
)
@org_scoped(["org:admin"], Organization)
async def delete_organization(
    request: OrgScopedHttpRequest,
    qs: QuerySet[Organization],
    organization_id_or_slug: str,
):
    # Fetched, not qs.adelete(): Organization.delete() soft-deletes and
    # enqueues the cleanup task, which a queryset delete would skip.
    organization = await aget_object_or_404(qs)
    await organization.adelete()
    return Status(204, None)


@router.get(
    "organizations/{slug:organization_id_or_slug}/members/",
    response=list[OrganizationUserSchema],
    by_alias=True,
)
@org_scoped_list(["member:read", "member:write", "member:admin"], OrganizationUser)
async def list_organization_members(
    request: OrgScopedHttpRequest,
    response: HttpResponse,
    organization_id_or_slug: str,
):
    return select_organization_user_details(OrganizationUser.objects.all())


@router.get(
    "teams/{slug:organization_id_or_slug}/{slug:team_slug}/members/",
    response=list[OrganizationUserSchema],
    by_alias=True,
)
@org_scoped_list(["member:read", "member:write", "member:admin"], OrganizationUser)
async def list_team_organization_members(
    request: OrgScopedHttpRequest,
    response: HttpResponse,
    organization_id_or_slug: str,
    team_slug: str,
):
    return select_organization_user_details(
        OrganizationUser.objects.filter(teams__slug=team_slug)
    )


@router.get(
    "organizations/{slug:organization_id_or_slug}/members/{int:member_id}/",
    response=OrganizationUserDetailSchema,
    by_alias=True,
)
@org_scoped(["member:read", "member:write", "member:admin"], OrganizationUser)
async def get_organization_member(
    request: OrgScopedHttpRequest,
    qs: QuerySet[OrganizationUser],
    organization_id_or_slug: str,
    member_id: int,
):
    return await aget_object_or_404(
        select_organization_user_details(qs).prefetch_related("teams"), pk=member_id
    )


def check_role_ceiling(actor_role: int, *roles: int) -> None:
    """Refuse to grant a role above the caller's, or act on a member holding one."""
    if above := [role for role in roles if role > actor_role]:
        raise HttpError(
            403,
            f"Permission denied. Your role ({OrganizationUserRole(actor_role).label}) "
            f"can't grant or manage the {OrganizationUserRole(max(above)).label} role.",
        )


@router.post(
    "organizations/{slug:organization_id_or_slug}/members/",
    response={201: OrganizationUserInviteSchema},
    by_alias=True,
)
@org_scoped(["member:write", "member:admin"], Organization)
async def create_organization_member(
    request: OrgScopedHttpRequest,
    qs: QuerySet[Organization],
    organization_id_or_slug: str,
    payload: OrganizationUserIn,
):
    user = await User.objects.aget(id=request.auth.user_id)

    if (
        settings.EMAIL_ENABLED
        and settings.EMAIL_INVITE_REQUIRE_VERIFICATION
        and not await user.emailaddress_set.filter(verified=True).aexists()
    ):
        # No email transport means no email can ever be verified, so this gate
        # can't be satisfied. Skip it in disabled mode rather than blocking all
        # invites; acceptance is gated by the invite token instead.
        raise HttpError(403, "User must have a verified email address")

    organization = await aget_object_or_404(
        annotate_actor_role(qs, request.auth.user_id, "pk")
    )
    role = OrganizationUserRole.from_string(payload.org_role)
    check_role_ceiling(organization.actor_role, role)
    email = payload.email
    if (
        not await ais_user_registration_open()
        and not await User.objects.filter(email=email).aexists()
    ):
        raise HttpError(403, "Only existing users may be invited")
    if await organization.organization_users.filter(user__email=email).aexists():
        raise HttpError(
            409,
            f"The user {email} is already a member",
        )

    # Implement throttle using django cache
    count = settings.EMAIL_INVITE_THROTTLE_COUNT
    interval = settings.EMAIL_INVITE_THROTTLE_INTERVAL
    cache_key = f"email_invite_throttle_{user.id}"
    invite_attempts = await cache.aget(cache_key, 0)
    if invite_attempts >= count:
        raise Throttled(count)
    if invite_attempts == 0:
        await cache.aset(cache_key, 1, interval)
    else:
        await cache.aincr(cache_key)

    member, created = await OrganizationUser.objects.aget_or_create(
        email=email,
        organization=organization,
        defaults={"role": role},
    )
    if not created and not payload.reinvite:
        raise HttpError(
            409,
            f"The user {email} is already invited",
        )
    if not created:
        # A reinvite resends the pending invite at the role it already holds.
        check_role_ceiling(organization.actor_role, member.role)
    teams = [
        team
        async for team in Team.objects.filter(
            slug__in=[role.team_slug for role in payload.team_roles],
            organization=organization,
        ).values_list("pk", flat=True)
    ]
    if teams:
        await member.teams.aadd(*teams)

    await sync_to_async(invitation_backend().send_invitation)(member)
    member = await select_organization_user_details(OrganizationUser.objects).aget(
        id=member.id
    )
    return Status(201, member)


@router.delete(
    "organizations/{slug:organization_id_or_slug}/members/{int:member_id}/",
    response={204: None},
)
# Tokens need member:admin; the gate admits every role, because any member
# may remove themselves. Removing someone else is checked below.
@has_permission(["member:admin"])
@org_scoped(["member:read", "member:write", "member:admin"], OrganizationUser)
async def delete_organization_member(
    request: OrgScopedHttpRequest,
    qs: QuerySet[OrganizationUser],
    organization_id_or_slug: str,
    member_id: int,
):
    """Remove member (user) from organization"""
    user_id = request.auth.user_id
    org_user = await aget_object_or_404(
        annotate_actor_role(qs, user_id, "organization_id").annotate(
            is_owner=Exists(
                OrganizationOwner.objects.filter(organization_user=OuterRef("pk"))
            )
        ),
        id=member_id,
    )
    is_self = org_user.user_id == user_id
    if not is_self:
        if org_user.actor_role < OrganizationUserRole.MANAGER:
            raise HttpError(
                403, "Removing another member requires the manager role or above."
            )
        check_role_ceiling(org_user.actor_role, org_user.role)
    # Deleting the member would cascade to the OrganizationOwner record.
    if org_user.is_owner:
        raise HttpError(400, "User is organization owner. Transfer ownership first.")
    try:
        await org_user.adelete()
    except IntegrityError as err:
        if is_member_guard_violation(err):
            raise HttpError(
                400,
                "Cannot remove the last member of an organization. "
                "Delete the organization instead.",
            )
        raise

    return Status(204, None)


@router.put(
    "organizations/{slug:organization_id_or_slug}/members/{int:member_id}/",
    response=OrganizationUserDetailSchema,
    by_alias=True,
)
@org_scoped(["member:write", "member:admin"], OrganizationUser)
async def update_organization_member(
    request: OrgScopedHttpRequest,
    qs: QuerySet[OrganizationUser],
    organization_id_or_slug: str,
    member_id: int,
    payload: OrganizationUserUpdateSchema,
):
    """Update member role within organization"""
    member = await aget_object_or_404(
        annotate_actor_role(
            select_organization_user_details(qs).prefetch_related("teams"),
            request.auth.user_id,
            "organization_id",
        ),
        id=member_id,
    )
    role = OrganizationUserRole.from_string(payload.org_role)
    check_role_ceiling(member.actor_role, member.role, role)
    member.role = role
    # Disallow an ownerless organization
    if (
        member.role < OrganizationUserRole.OWNER
        and not await OrganizationUser.objects.exclude(id=member_id)
        .filter(
            organization_id=member.organization_id,
            role__gte=OrganizationUserRole.OWNER,
        )
        .aexists()
    ):
        raise ValidationError("Organization must have at least one owner")
    await member.asave()
    return member


@router.post(
    "organizations/{slug:organization_id_or_slug}/members/{int:member_id}/set_owner/",
    response=OrganizationUserDetailSchema,
    by_alias=True,
)
@org_scoped(["member:admin"], OrganizationUser)
async def set_organization_owner(
    request: OrgScopedHttpRequest,
    qs: QuerySet[OrganizationUser],
    organization_id_or_slug: str,
    member_id: int,
):
    """
    Set this team member as the one and only one Organization owner
    Only an existing Owner or user with the "org:admin" scope is able to perform this.
    GlitchTip specific API, no sentry api compatibility
    """
    user_id = request.auth.user_id
    new_owner = await aget_object_or_404(
        annotate_actor_role(
            select_organization_user_details(qs).prefetch_related("teams"),
            user_id,
            "organization_id",
        ).select_related("organization__owner__organization_user"),
        id=member_id,
    )
    organization = new_owner.organization
    old_owner = organization.owner.organization_user
    if not (
        old_owner.user_id == user_id
        or new_owner.actor_role == OrganizationUserRole.OWNER
    ):
        raise HttpError(403, "Only owner may set organization owner.")

    await organization.achange_owner(new_owner)
    # achange_owner saves a freshly loaded owner row; sync the cached
    # relation so resolve_is_owner reflects the change in the response.
    organization.owner.organization_user = new_owner
    return new_owner


async def validate_token(org_user_id: int, token: str) -> OrganizationUser:
    """Validate invite token and return org user"""
    org_user = await aget_object_or_404(
        OrganizationUser.objects.all()
        .select_related("organization__owner", "user")
        .prefetch_related("user__socialaccount_set"),
        pk=org_user_id,
    )
    if not InvitationTokenGenerator().check_token(org_user, token):
        raise HttpError(403, "Invalid invite token")
    if org_user.user_id is not None:
        raise HttpError(403, "This invite has already been accepted")
    return org_user


@router.get(
    "accept/{int:org_user_id}/{str:token}/",
    response=AcceptInviteSchema,
    by_alias=True,
    auth=None,
)
async def get_accept_invite(request: HttpRequest, org_user_id: int, token: str):
    """Return relevant organization data around an invite"""
    org_user = await validate_token(org_user_id, token)
    return {"accept_invite": False, "org_user": org_user}


@router.post(
    "accept/{int:org_user_id}/{str:token}/",
    response=AcceptInviteSchema,
    by_alias=True,
)
async def accept_invite(
    request: AuthHttpRequest, org_user_id: int, token: str, payload: AcceptInviteIn
):
    """Accepts invite to organization"""
    org_user = await validate_token(org_user_id, token)
    if payload.accept_invite:
        user = await aget_user(request)
        # Checked first so a member gets a clear error instead of the
        # (user, organization) unique constraint.
        if await OrganizationUser.objects.filter(
            organization_id=org_user.organization_id, user=user
        ).aexists():
            raise HttpError(409, "You are already a member of this organization")
        claimed = await OrganizationUser.objects.filter(
            pk=org_user.pk, user__isnull=True
        ).aupdate(user=user, email=None, modified=timezone.now())
        if not claimed:
            raise HttpError(403, "This invite has already been accepted")
    org_user = (
        await OrganizationUser.objects.filter(pk=org_user.pk)
        .select_related("organization__owner", "user")
        .prefetch_related("user__socialaccount_set")
        .aget()
    )
    return {"accept_invite": payload.accept_invite, "org_user": org_user}
