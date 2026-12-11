"""Servicios de gamificación: racha (streak) y logros.

Diseño:
- Vidas (hearts): eliminadas. Ni las pruebas ni el examen final consumen ni
  exigen recursos; el examen final tampoco tiene espera entre intentos.
- XP y niveles: eliminados (web, API y app). `Usuario.xp` queda en el modelo
  sin uso; no se otorga ni se expone. Los logros de nivel salieron del catálogo.
- Streak: actividad cuenta cuando el user envía una prueba (submit) en un día.
  Si el último día activo fue ayer → +1. Si fue hoy → no cambia. Si saltó días
  (sin frozen) → resetea a 1.
- Logros: catalog-driven. `chequear_y_otorgar_logros` se llama tras eventos
  significativos y emite los que correspondan.
- ENERGY: removida del modelo. Los clientes pagan por acceso al generador de
  pruebas, así que no tiene sentido un recurso limitado para iniciarlas.
"""
from decimal import Decimal
from typing import List

from django.db import transaction
from django.utils import timezone

from .models import Logro, Usuario, UsuarioLogro


# Logros catalogados (creados con get_or_create al chequear).
LOGROS_CATALOGO = {
    'racha-7':     {'nombre': 'Racha 7',     'descripcion': '7 días seguidos de actividad',  'icono': '🔥'},
    'racha-30':    {'nombre': 'Racha 30',    'descripcion': '30 días seguidos de actividad', 'icono': '🏆'},
    'pleno':       {'nombre': 'Pleno',       'descripcion': '100% en una evaluación',         'icono': '💯'},
    'primera-aprobacion': {'nombre': 'Primera aprobación', 'descripcion': 'Aprobaste tu primera evaluación', 'icono': '🎓'},
}


# ----------------- Streak -----------------

def actualizar_streak(user: Usuario) -> int:
    """Llamar cuando hay actividad relevante (submit de prueba)."""
    hoy = timezone.localdate()
    last = user.last_active_date

    if last == hoy:
        return user.streak_current

    nuevo_current = 1
    if last is not None:
        gap = (hoy - last).days
        if gap == 1:
            nuevo_current = user.streak_current + 1
        elif gap > 1 and user.streak_frozen_until and user.streak_frozen_until >= hoy:
            nuevo_current = user.streak_current + 1
        else:
            nuevo_current = 1

    user.streak_current = nuevo_current
    user.streak_longest = max(user.streak_longest, nuevo_current)
    user.last_active_date = hoy
    user.save(update_fields=['streak_current', 'streak_longest', 'last_active_date'])
    return user.streak_current


# ----------------- Logros -----------------

@transaction.atomic
def _otorgar_logro(user: Usuario, slug: str) -> bool:
    """Crea (si no existe) el Logro del catálogo y lo asigna al user."""
    meta = LOGROS_CATALOGO.get(slug)
    if not meta:
        return False
    logro, _ = Logro.objects.get_or_create(
        slug=slug,
        defaults={'nombre': meta['nombre'], 'descripcion': meta['descripcion'], 'icono': meta['icono']},
    )
    _, created = UsuarioLogro.objects.get_or_create(usuario=user, logro=logro)
    return created


def chequear_y_otorgar_logros(user: Usuario, contexto: dict = None) -> List[str]:
    """Evalúa todas las condiciones y otorga los logros nuevos. Idempotente."""
    nuevos = []
    contexto = contexto or {}

    if user.streak_current >= 7 and _otorgar_logro(user, 'racha-7'):
        nuevos.append('racha-7')
    if user.streak_current >= 30 and _otorgar_logro(user, 'racha-30'):
        nuevos.append('racha-30')

    ultima = contexto.get('ultima_prueba')
    if ultima is not None and ultima.modalidad == 'evaluacion' and ultima.aprobado:
        if _otorgar_logro(user, 'primera-aprobacion'):
            nuevos.append('primera-aprobacion')
        if Decimal(ultima.score) >= Decimal('100'):
            if _otorgar_logro(user, 'pleno'):
                nuevos.append('pleno')

    return nuevos
