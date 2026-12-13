# Hand-written: who gets a Telegram message about auto-created card requests

from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("corporate_card", "0009_cardexpenseautorequestconfig"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="cardexpenseautorequestconfig",
            name="notify_users",
            field=models.ManyToManyField(
                blank=True,
                related_name="card_auto_request_notify_configs",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
