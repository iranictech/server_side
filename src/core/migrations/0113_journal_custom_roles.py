from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("core", "0112_gold_editorial_board_role")]
    operations = [
        migrations.AddField(
            model_name="role",
            name="journal",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="custom_roles",
                to="journal.journal",
            ),
        ),
    ]
