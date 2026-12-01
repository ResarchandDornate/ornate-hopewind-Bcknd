from django.conf import settings
import django.core.validators
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('devices', '0010_device_link_reported_at'),
    ]

    operations = [
        migrations.CreateModel(
            name='InverterCommand',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('unit_id', models.PositiveSmallIntegerField(validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(247)])),
                ('site_id', models.CharField(default='default', max_length=64)),
                ('cmd', models.CharField(choices=[('start', 'Start'), ('shutdown', 'Shutdown'), ('reset', 'Reset')], max_length=16)),
                ('msgid', models.CharField(max_length=64, unique=True)),
                ('topic', models.CharField(max_length=255)),
                ('status', models.CharField(choices=[('pending', 'Pending'), ('sent', 'Sent'), ('publish_failed', 'Publish failed'), ('success', 'Success'), ('failed', 'Failed')], db_index=True, default='pending', max_length=16)),
                ('publish_error', models.TextField(blank=True, default='')),
                ('response', models.JSONField(blank=True, null=True)),
                ('responded_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('device', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='commands', to='devices.device')),
                ('requested_by', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='inverter_commands', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-created_at'],
                'indexes': [models.Index(fields=['device', 'unit_id', '-created_at'], name='devices_inv_device__2fe14a_idx')],
            },
        ),
    ]
