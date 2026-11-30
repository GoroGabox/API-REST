"""Recalcula en qué cursos aparece cada término del glosario (`Glosario.cursos`).

Correr tras importar o cambiar cursos (``import_course``): sin IA, idempotente.

    python manage.py reindexar_glosario
"""
from django.core.management.base import BaseCommand

from schools.glosario import reindexar


class Command(BaseCommand):
    help = "Recalcula Glosario.cursos (cursos base donde aparece cada término)."

    def handle(self, *args, **o):
        reindexar(self.stdout)
        self.stdout.write(self.style.SUCCESS("Glosario reindexado."))
