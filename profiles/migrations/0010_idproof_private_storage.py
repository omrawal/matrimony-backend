from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("profiles", "0009_set_default_profile_visibility"),
    ]

    operations = [
        migrations.AlterField(
            model_name="idproof",
            name="image_url",
            field=models.URLField(blank=True, max_length=500),
        ),
        migrations.AddField(
            model_name="idproof",
            name="public_id",
            field=models.CharField(blank=True, max_length=255),
        ),
        migrations.AddField(
            model_name="idproof",
            name="is_submitted",
            field=models.BooleanField(default=True),
        ),
    ]
