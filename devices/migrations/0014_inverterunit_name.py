from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("devices", "0013_inverterunit_bus_id"),
    ]

    operations = [
        migrations.AddField(
            model_name="inverterunit",
            name="name",
            field=models.CharField(blank=True, default="", max_length=80),
        ),
    ]
