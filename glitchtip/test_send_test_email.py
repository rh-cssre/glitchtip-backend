from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, override_settings

SMTP_BACKEND = "django.core.mail.backends.smtp.EmailBackend"


class SendTestEmailTests(SimpleTestCase):
    def run_command(self, *args):
        out = StringIO()
        call_command("send_test_email", *args, stdout=out)
        return out.getvalue()

    @override_settings(EMAIL_ENABLED=True)
    def test_sends_to_recipient(self):
        out = self.run_command("to@example.com")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["to@example.com"])
        self.assertIn("Sent test email to to@example.com", out)
        self.assertNotIn("EMAIL_HOST:", out)

    @override_settings(EMAIL_ENABLED=False)
    def test_disabled_email_sends_nothing(self):
        with self.assertRaisesMessage(CommandError, "Email is disabled"):
            self.run_command("to@example.com")
        self.assertEqual(mail.outbox, [])

    @override_settings(
        EMAIL_ENABLED=True,
        EMAIL_BACKEND=SMTP_BACKEND,
        EMAIL_HOST="smtp.example.com",
        EMAIL_TIMEOUT=10,
    )
    def test_smtp_failure_shows_settings_and_error(self):
        out = StringIO()
        with (
            mock.patch(
                "glitchtip.management.commands.send_test_email.send_mail",
                side_effect=TimeoutError("timed out"),
            ),
            self.assertRaisesMessage(CommandError, "TimeoutError: timed out"),
        ):
            call_command("send_test_email", "to@example.com", stdout=out)
        self.assertIn("EMAIL_HOST: smtp.example.com", out.getvalue())
        self.assertIn("EMAIL_TIMEOUT: 10", out.getvalue())
