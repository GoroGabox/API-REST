import django.db.models.deletion
from django.db import migrations, models


def poblar(apps, schema_editor):
    """Slug único y `formas = [termino]` para los términos existentes."""
    from django.utils.text import slugify

    Glosario = apps.get_model("schools", "Glosario")
    usados = set()
    for g in Glosario.objects.order_by("id"):
        base = slugify(g.termino or "")[:110] or "termino"
        if base.isdigit():
            base = f"termino-{base}"
        slug, n = base, 2
        while slug in usados:
            slug, n = f"{base}-{n}", n + 1
        usados.add(slug)
        g.slug = slug
        g.formas = [g.termino] if g.termino else []
        g.save(update_fields=["slug", "formas"])


class Migration(migrations.Migration):

    dependencies = [
        ('schools', '0033_planes_estudio'),
    ]

    # La restricción única de `slug` va en 0035: en Postgres, alterar la tabla
    # en la misma transacción que la actualiza falla ("pending trigger events").
    operations = [
        migrations.AlterModelOptions(name='glosario', options={'ordering': ['termino', 'id']}),
        migrations.AlterField(model_name='glosario', name='termino',
                              field=models.CharField(max_length=150, null=True)),
        migrations.AddField(model_name='glosario', name='slug',
                            field=models.SlugField(max_length=120, null=True, blank=True)),
        migrations.AddField(model_name='glosario', name='formas',
                            field=models.JSONField(blank=True, default=list)),
        migrations.AddField(model_name='glosario', name='categoria',
                            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                                    related_name='terminos_glosario', to='schools.categoria')),
        migrations.AddField(model_name='glosario', name='ejemplo',
                            field=models.TextField(blank=True, default='')),
        migrations.AddField(model_name='glosario', name='imagen_url',
                            field=models.URLField(blank=True, default='', max_length=500)),
        migrations.AddField(model_name='glosario', name='imagen_pie',
                            field=models.CharField(blank=True, default='', max_length=300)),
        migrations.AddField(model_name='glosario', name='imagen_recurso',
                            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                                    related_name='terminos_glosario', to='schools.leccionrecurso')),
        migrations.AddField(model_name='glosario', name='fuentes',
                            field=models.JSONField(blank=True, default=list)),
        migrations.AddField(model_name='glosario', name='origen',
                            field=models.CharField(choices=[('guia', 'Glosario de la guía'), ('libro', 'Glosario del libro'),
                                                            ('leccion', 'Extraído de una lección'), ('manual', 'Manual')],
                                                   default='manual', max_length=10)),
        migrations.AddField(model_name='glosario', name='cursos',
                            field=models.ManyToManyField(blank=True, related_name='terminos_glosario', to='schools.curso')),
        migrations.AddField(model_name='glosario', name='enlazar', field=models.BooleanField(default=True)),
        migrations.AddField(model_name='glosario', name='activo', field=models.BooleanField(default=True)),
        migrations.AddField(model_name='glosario', name='actualizado_en', field=models.DateTimeField(auto_now=True)),
        migrations.RunPython(poblar, migrations.RunPython.noop),
    ]
