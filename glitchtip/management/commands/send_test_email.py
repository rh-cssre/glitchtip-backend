from django.conf import settings
from django.core.mail import send_mail
from django.core.management.base import BaseCommand, CommandError

SMTP_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
SMTP_SETTINGS = (
    "EMAIL_HOST",
    "EMAIL_PORT",
    "EMAIL_HOST_USER",
    "EMAIL_USE_TLS",
    "EMAIL_USE_SSL",
    "EMAIL_TIMEOUT",
)


class Command(BaseCommand):
    help = "Send a test email to verify the email settings"

    def add_arguments(self, parser):
        parser.add_argument("email", help="Address to send the test email to")

    def handle(self, *args, **options):
        if not settings.EMAIL_ENABLED:
            raise CommandError(
                "Email is disabled because no transport is configured. Set "
                "EMAIL_URL, the EMAIL_* settings or an Anymail provider, or set "
                "EMAIL_ENABLED=true."
            )

        recipient = options["email"]
        self.stdout.write(f"EMAIL_BACKEND: {settings.EMAIL_BACKEND}")
        if settings.EMAIL_BACKEND == SMTP_BACKEND:
            for name in SMTP_SETTINGS:
                self.stdout.write(f"{name}: {getattr(settings, name)}")
        self.stdout.write(f"DEFAULT_FROM_EMAIL: {settings.DEFAULT_FROM_EMAIL}")
        self.stdout.write(f"Sending test email to {recipient}...")

        try:
            send_mail(
                "GlitchTip Test Email",
                "This is a test email from GlitchTip to verify your email settings.",
                settings.DEFAULT_FROM_EMAIL,
                [recipient],
                fail_silently=False,
            )
        except Exception as e:
            raise CommandError(
                f"Failed to send test email: {type(e).__name__}: {e}\n"
                "Check EMAIL_URL or the individual EMAIL_* settings."
            ) from e
        self.stdout.write(self.style.SUCCESS(f"Sent test email to {recipient}"))
