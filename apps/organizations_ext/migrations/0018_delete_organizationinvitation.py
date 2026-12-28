from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("organizations_ext", "0017_organization_slug_not_all_digits"),
    ]

    operations = [
        migrations.DeleteModel(name="OrganizationInvitation"),
    ]
