"""Registro de las tareas programadas (`EjecucionTarea`).

    with registrar_ejecucion("tareas_suscripciones") as resumen:
        resumen["avisos"] = ...

Si la tarea lanza una excepción, queda guardada como fallida (con el error)
y la excepción sigue su curso, para que el cron también la vea.
"""
import traceback
from contextlib import contextmanager

from django.utils import timezone

from .models import EjecucionTarea


@contextmanager
def registrar_ejecucion(nombre):
    ejecucion = EjecucionTarea.objects.create(nombre=nombre)
    resumen = {}
    try:
        yield resumen
    except Exception:
        ejecucion.error = traceback.format_exc()[-4000:]
        ejecucion.ok = False
        raise
    else:
        ejecucion.ok = True
    finally:
        ejecucion.fin = timezone.now()
        ejecucion.resumen = resumen
        ejecucion.save(update_fields=["fin", "ok", "resumen", "error"])
