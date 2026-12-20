from datetime import timedelta

from django.db import migrations
from django.utils import timezone


def set_existing_profile_expiry(apps, schema_editor):
    CustomUser = apps.get_model("profiles", "CustomUser")
    now = timezone.now()
    users = list(
        CustomUser.objects.filter(
            is_superuser=False,
            visibility_expires_at__isnull=True,
        ).only("id", "date_joined").iterator(chunk_size=500)
    )
    for user in users:
        joined_at = user.date_joined or now
        expiry = joined_at + timedelta(days=180)
        user.visibility_expires_at = expiry
        user.renewal_pending = expiry <= now
    CustomUser.objects.bulk_update(
        users,
        ["visibility_expires_at", "renewal_pending"],
        batch_size=500,
    )


class Migration(migrations.Migration):

    dependencies = [
        ("profiles", "0008_customuser_body_type_customuser_family_location_and_more"),
    ]

    operations = [
        migrations.RunPython(set_existing_profile_expiry, migrations.RunPython.noop),
    ]
