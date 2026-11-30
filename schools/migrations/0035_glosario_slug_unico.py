from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('schools', '0034_glosario_ampliado'),
    ]

    operations = [
        migrations.AlterField(model_name='glosario', name='slug',
                              field=models.SlugField(blank=True, max_length=120, unique=True)),
    ]
