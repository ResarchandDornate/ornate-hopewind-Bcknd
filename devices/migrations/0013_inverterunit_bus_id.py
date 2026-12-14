from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("devices", "0012_meterreading"),
    ]

    operations = [
        migrations.AddField(
            model_name="inverterunit",
            name="bus_id",
            field=models.PositiveSmallIntegerField(
                blank=True, null=True,
                help_text="The logger's current slot for this inverter (inv/<bus_id>/ topics).",
            ),
        ),
    ]
