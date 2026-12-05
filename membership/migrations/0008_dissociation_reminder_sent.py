from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('membership', '0007_dissociation_pending_until'),
    ]

    operations = [
        migrations.AddField(
            model_name='membership',
            name='dissociation_reminder_sent',
            field=models.DateTimeField(blank=True, null=True, verbose_name='Reminder of the dissociation sent'),
        ),
    ]
