from django.conf import settings
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.utils.crypto import constant_time_compare
from django.utils.http import base36_to_int

REGISTRATION_TIMEOUT_DAYS = getattr(settings, "REGISTRATION_TIMEOUT_DAYS", 15)


class InvitationTokenGenerator(PasswordResetTokenGenerator):
    key_salt = "apps.organizations_ext.invites.InvitationTokenGenerator"

    def _make_hash_value(self, user, timestamp):
        # The separator matters: without it, invite 12 at time 3... and invite
        # 1 at time 23... sign the same text, so one link opens the other.
        return f"{user.pk}|{timestamp}"

    def check_token(self, user, token):
        """
        Check that a password reset token is correct for a given user.
        """
        # Parse the token
        try:
            ts_b36, _hash = token.split("-")
        except ValueError:
            return False

        try:
            ts = base36_to_int(ts_b36)
        except ValueError:
            return False

        # Check that the timestamp/uid has not been tampered with
        if not constant_time_compare(
            self._make_token_with_timestamp(user, ts, self.secret), token
        ):
            return False

        # Check the timestamp is within limit
        elapsed = self._num_seconds(self._now()) - ts
        return elapsed <= REGISTRATION_TIMEOUT_DAYS * 86400
