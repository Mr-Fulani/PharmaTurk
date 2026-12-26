import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("orders", "0030_client_message_abroad_kazakhstan_help"),
    ]

    operations = [
        migrations.CreateModel(
            name="OrderClientEmail",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("token", models.CharField(editable=False, max_length=32, unique=True, verbose_name="Метка текста")),
                ("title", models.CharField(max_length=150, verbose_name="Что отправили")),
                ("recipient", models.EmailField(max_length=254, verbose_name="Кому")),
                ("text", models.TextField(verbose_name="Текст письма")),
                ("sent_by", models.CharField(blank=True, default="", max_length=150, verbose_name="Кто отправил (Telegram)")),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="Когда нажали")),
                ("sent_at", models.DateTimeField(blank=True, null=True, verbose_name="Отправлено")),
                (
                    "order",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="client_emails",
                        to="orders.order",
                        verbose_name="Заказ",
                    ),
                ),
            ],
            options={
                "verbose_name": "Письмо клиенту из чата заявок",
                "verbose_name_plural": "Письма клиентам из чата заявок",
                "ordering": ["-created_at", "-id"],
            },
        ),
    ]
