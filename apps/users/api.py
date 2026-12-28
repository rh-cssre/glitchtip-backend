from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.utils import encrypt
from allauth_async.account.internal.flows.email_verification import asend_confirmation
from allauth_async.mfa.recovery_codes.internal.auth import AsyncRecoveryCodes
from django.core.cache import cache
from django.db.models import Exists, OuterRef
from django.db.utils import IntegrityError
from django.http import Http404, HttpResponse
from django.shortcuts import aget_object_or_404
from ninja import Router, Status
from ninja.errors import HttpError
from ninja.pagination import paginate

from apps.organizations_ext.models import OrganizationOwner
from apps.organizations_ext.utils import is_member_guard_violation
from apps.shared.types import MeID
from glitchtip.api.authentication import (
    AuthHttpRequest,
    SessionAuth,
    SessionOnlyAuth,
    TokenAuth,
)

from .models import User
from .schema import (
    EmailAddressIn,
    EmailAddressSchema,
    RecoveryCodeSchema,
    RecoveryCodesSchema,
    UserDetailSchema,
    UserIn,
    UserNotificationsSchema,
    UserSchema,
)

router = Router(auth=SessionOnlyAuth())
# API clients read the current user with a token; only changes need a session.
READ_AUTH = [TokenAuth(), SessionAuth()]


"""
Sentry OSS does not document any of these, but they exist
GET /users/
GET /users/<me_id>/
DELETE /users/<me_id>/
PUT /users/<me_id>/
GET /organizations/burke-software/users/ (Not implemented)
GET /users/<me_id>/emails/
POST /users/<me_id>/emails/
PUT /users/<me_id>/emails/ (Set as primary)
DELETE /users/<me_id>/emails/
GET /users/<me_id>/notifications/
PUT /users/<me_id>/notifications/
"""


def generate_user_seed_key(user_id: int):
    return f"users:recovery-seed:{user_id}"


def get_user_queryset(user_id: int, add_details=False):
    qs = User.objects.filter(id=user_id)
    if add_details:
        qs = qs.prefetch_related("socialaccount_set")
    return qs


def get_email_queryset(user_id: int, verified: bool = False):
    qs = EmailAddress.objects.filter(user_id=user_id)
    if verified:
        qs = qs.filter(verified=verified)
    return qs


@router.get("/users/", response=list[UserSchema], by_alias=True, auth=READ_AUTH)
@paginate
async def list_users(request: AuthHttpRequest, response: HttpResponse):
    """
    Exists in Sentry OSS, unsure what the use case is
    We make it only list the current user
    """
    return get_user_queryset(user_id=request.auth.user_id, add_details=True)


@router.get(
    "/users/{slug:user_id}/",
    response=UserDetailSchema,
    by_alias=True,
    auth=READ_AUTH,
)
async def get_user(request: AuthHttpRequest, user_id: MeID):
    user_id = request.auth.user_id
    return await aget_object_or_404(get_user_queryset(user_id, add_details=True))


@router.delete("/users/{slug:user_id}/", response={204: None})
async def delete_user(request: AuthHttpRequest, user_id: MeID):
    # Can only delete self
    if user_id != request.auth.user_id and user_id != "me":
        raise Http404
    user_id = request.auth.user_id
    queryset = get_user_queryset(user_id=user_id)
    # Owners of a live org may not delete their account. Soft-deleted orgs
    # don't count: the org is gone to the user even while the async cleanup
    # task, which can take a while, hasn't hard-deleted it yet.
    # Exists, not id__in: a NOT IN over a subquery that yields a NULL (an owner
    # row pointing at a pending invite) excludes every user.
    owns_live_org = Exists(
        OrganizationOwner.objects.filter(
            organization_user__user_id=OuterRef("pk"),
            organization__is_deleted=False,
        )
    )
    try:
        result, _ = await queryset.exclude(owns_live_org).adelete()
    except IntegrityError as err:
        if is_member_guard_violation(err):
            raise HttpError(
                400,
                "User is the only member of an organization. "
                "Delete the organization or add another member first.",
            )
        raise
    if result:
        return Status(204, None)
    if await queryset.aexists():
        raise HttpError(
            400,
            "User is organization owner. Delete organization or transfer ownership first.",
        )
    raise Http404


@router.put(
    "/users/{slug:user_id}/",
    response=UserSchema,
    by_alias=True,
)
async def update_user(request: AuthHttpRequest, user_id: MeID, payload: UserIn):
    if user_id != request.auth.user_id and user_id != "me":
        raise Http404
    user_id = request.auth.user_id
    user = await aget_object_or_404(get_user_queryset(user_id, add_details=True))

    for attr, value in payload.dict().items():
        setattr(user, attr, value)
    await user.asave()

    return user


@router.get(
    "/users/{slug:user_id}/emails/",
    response=list[EmailAddressSchema],
    by_alias=True,
    auth=READ_AUTH,
)
async def list_emails(request: AuthHttpRequest, user_id: MeID):
    if user_id != request.auth.user_id and user_id != "me":
        raise Http404
    user_id = request.auth.user_id
    # No pagination, thus sanity check limit
    return [email async for email in get_email_queryset(user_id=user_id)[:200]]


@router.post(
    "/users/{slug:user_id}/emails/", response={201: EmailAddressSchema}, by_alias=True
)
async def create_email(
    request: AuthHttpRequest, user_id: MeID, payload: EmailAddressIn
):
    """
    Create a new unverified email address. Will return 400 if the email already exists
    and is verified.
    """
    if user_id != request.auth.user_id and user_id != "me":
        raise Http404
    user_id = request.auth.user_id
    if await EmailAddress.objects.filter(email=payload.email, verified=True).aexists():
        raise HttpError(
            400,
            "Email already exists",
        )
    try:
        email_address = await EmailAddress.objects.acreate(
            email=payload.email, user_id=user_id
        )
    except IntegrityError:
        raise HttpError(
            400,
            "Email already exists",
        )
    await asend_confirmation(request, email_address, signup=False)
    return Status(201, email_address)


@router.put("/users/{slug:user_id}/emails/", response=EmailAddressSchema, by_alias=True)
async def set_email_as_primary(
    request: AuthHttpRequest, user_id: MeID, payload: EmailAddressIn
):
    if user_id != request.auth.user_id and user_id != "me":
        raise Http404
    user_id = request.auth.user_id

    queryset = get_email_queryset(user_id)
    email_address = await aget_object_or_404(
        queryset, verified=True, email=payload.email
    )
    await queryset.aupdate(primary=False)
    email_address.primary = True
    await email_address.asave(update_fields=["primary"])
    return email_address


@router.delete("/users/{slug:user_id}/emails/", response={204: None})
async def delete_email(
    request: AuthHttpRequest, user_id: MeID, payload: EmailAddressIn
):
    if user_id != request.auth.user_id and user_id != "me":
        raise Http404
    user_id = request.auth.user_id

    queryset = get_email_queryset(user_id)
    result, _ = await queryset.filter(email=payload.email, primary=False).adelete()
    if result:
        return Status(204, None)
    raise Http404


@router.post("/users/{slug:user_id}/emails/confirm/", response={204: None})
async def send_confirm_email(
    request: AuthHttpRequest, user_id: MeID, payload: EmailAddressIn
):
    user_id = request.auth.user_id
    email_address = await aget_object_or_404(
        get_email_queryset(user_id, verified=False), email=payload.email
    )
    await asend_confirmation(request, email_address)
    return Status(204, None)


@router.get(
    "/users/{slug:user_id}/notifications/",
    response=UserNotificationsSchema,
    by_alias=True,
    auth=READ_AUTH,
)
async def get_notifications(request: AuthHttpRequest, user_id: MeID):
    user_id = request.auth.user_id
    return await aget_object_or_404(get_user_queryset(user_id))


@router.put(
    "/users/{slug:user_id}/notifications/",
    response=UserNotificationsSchema,
    by_alias=True,
)
async def update_notifications(
    request: AuthHttpRequest, user_id: MeID, payload: UserNotificationsSchema
):
    user_id = request.auth.user_id
    user = await aget_object_or_404(get_user_queryset(user_id))
    for attr, value in payload.dict().items():
        setattr(user, attr, value)
    await user.asave()
    return user


def _preview_recovery_codes(seed: str) -> list[str]:
    # Pure preview, nothing saved. The seed is stored encrypt()-ed on real
    # authenticators, so the preview must encrypt too (see the
    # preview-then-confirm walkthrough in allauth_async's recovery-codes
    # module) -- otherwise the previewed codes only match the persisted ones
    # when MFA_KEY_DERIVATION is the default identity function.
    authenticator = Authenticator(data={"seed": encrypt(seed), "used_mask": 0})
    return RecoveryCodes(authenticator).generate_codes()


@router.get("/generate-recovery-codes/", response=RecoveryCodesSchema)
async def generate_recovery_codes(request: AuthHttpRequest):
    """
    Extension of django-allauth headless API to pre-generate recovery codes before saving
    """
    seed = RecoveryCodes.generate_seed()
    await cache.aset(generate_user_seed_key(request.auth.user_id), seed)
    return {
        "codes": _preview_recovery_codes(seed),
    }


@router.post("/generate-recovery-codes/", response={204: None})
async def set_recovery_codes(request: AuthHttpRequest, payload: RecoveryCodeSchema):
    """
    Extension of django-allauth headless API to set recovery codes
    """
    user_id = request.auth.user_id
    seed = await cache.aget(generate_user_seed_key(user_id))
    if not seed:
        raise HttpError(400, "No recovery codes set, use GET first")
    if payload.code not in _preview_recovery_codes(seed):
        raise HttpError(400, "Invalid code")
    user = await aget_object_or_404(User, id=user_id)
    await Authenticator.objects.filter(
        type=Authenticator.Type.RECOVERY_CODES, user_id=user_id
    ).adelete()
    try:
        await AsyncRecoveryCodes.aactivate(user, seed=seed)
    except (IntegrityError, ValueError):
        # A concurrent confirm won the delete/activate race (IntegrityError on
        # the unique-type insert, or ValueError from aactivate spotting the
        # winner's row); the codes the user holds are live either way.
        raise HttpError(400, "Recovery codes were already set, use GET first")
    await cache.adelete(generate_user_seed_key(user_id))
    return Status(204, None)
