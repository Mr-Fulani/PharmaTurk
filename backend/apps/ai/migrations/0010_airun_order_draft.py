from django.db import migrations, models


class Migration(migrations.Migration):
    """Вид прогона «Черновик ответа клиенту по заявке» — только варианты выбора, без данных и сети."""

    dependencies = [
        ('ai', '0009_airun_medicine_paragraphs'),
    ]

    operations = [
        migrations.AlterField(
            model_name='airun',
            name='kind',
            field=models.CharField(choices=[('products', 'Обработка товаров'), ('retry_titles', 'Перегенерация отклонённых названий БАДов'), ('close_moderation', 'Закрытие решённых записей модерации'), ('medicine_paragraphs', 'Перевод абзацев инструкций (Batch API)'), ('order_draft', 'Черновик ответа клиенту по заявке')], default='products', max_length=20, verbose_name='Что делаем'),
        ),
    ]
