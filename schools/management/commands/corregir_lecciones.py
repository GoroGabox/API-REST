"""Aplica en la BD las correcciones de texto aprobadas en la hoja de ``revisar_lecciones``.

    python manage.py corregir_lecciones --aprobacion aprobacion_texto.json --dry-run
    python manage.py corregir_lecciones --aprobacion aprobacion_texto.json --log out/c/correcciones_log.json

Cada ítem ``{curso, unidad_orden, posicion, nombre, buscar, reemplazar}`` ubica la
``Leccion`` (código de curso + orden de unidad + posición + nombre) y reemplaza
``buscar`` en ``contenido`` solo si aparece exactamente una vez; si no, se informa
como conflicto y no se aplica. Todo en una transacción; ``--dry-run`` no escribe.
Cambiar el texto deja obsoleto el guion de audio de esa lección (``generate_media``
lo rehace por la huella del contenido).
"""
from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from schools.models import Leccion


def _ref(item: dict) -> str:
    return f"{item.get('curso')} U{item.get('unidad_orden')}.{item.get('posicion')} «{item.get('nombre')}»"


class Command(BaseCommand):
    help = "Aplica correcciones de texto aprobadas (buscar/reemplazar único) a Leccion.contenido."

    def add_arguments(self, parser):
        parser.add_argument("--aprobacion", required=True, help="aprobacion_texto.json de la hoja de revisión.")
        parser.add_argument("--dry-run", action="store_true", help="Informa sin escribir.")
        parser.add_argument("--log", default=None, help="Escribe el detalle (aplicadas y conflictos) en este JSON.")

    def handle(self, *args, **opts):
        path = Path(opts["aprobacion"])
        if not path.exists():
            raise CommandError(f"No existe {path}")
        items = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(items, list):
            raise CommandError("La aprobación debe ser una lista de ítems.")

        aplicadas, conflictos = [], []
        lecciones: dict[tuple, Leccion] = {}

        with transaction.atomic():
            for item in items:
                faltan = [k for k in ("curso", "unidad_orden", "posicion", "nombre", "buscar", "reemplazar")
                          if item.get(k) is None or item.get(k) == "" and k != "reemplazar"]
                if faltan:
                    conflictos.append({**item, "motivo": f"faltan campos: {', '.join(faltan)}"})
                    continue
                clave = (item["curso"], int(item["unidad_orden"]), int(item["posicion"]), item["nombre"])
                leccion = lecciones.get(clave)
                if leccion is None:
                    qs = Leccion.objects.filter(curso__codigo=clave[0], unidad__orden=clave[1],
                                                posicion=clave[2], nombre=clave[3], escuela__isnull=True)
                    encontradas = list(qs[:2])
                    if len(encontradas) != 1:
                        conflictos.append({**item, "motivo": "lección no encontrada" if not encontradas
                                           else "lección ambigua (más de una coincide)"})
                        continue
                    leccion = lecciones[clave] = encontradas[0]
                n = leccion.contenido.count(item["buscar"])
                if n != 1:
                    conflictos.append({**item, "motivo": f"«buscar» aparece {n} veces (debe ser 1)"})
                    continue
                leccion.contenido = leccion.contenido.replace(item["buscar"], item["reemplazar"], 1)
                leccion._corregida = True
                aplicadas.append({**item, "leccion_id": leccion.pk})

            if not opts["dry_run"]:
                for leccion in lecciones.values():
                    if getattr(leccion, "_corregida", False):
                        leccion.save(update_fields=["contenido"])

        for a in aplicadas:
            self.stdout.write(f"  ✔ {_ref(a)}: «{a['buscar'][:60]}» → «{a['reemplazar'][:60]}»")
        for c in conflictos:
            self.stdout.write(self.style.WARNING(f"  ✖ {_ref(c)}: {c['motivo']}"))
        modo = " (dry-run: nada escrito)" if opts["dry_run"] else ""
        self.stdout.write(self.style.SUCCESS(f"{len(aplicadas)} aplicadas · {len(conflictos)} conflictos{modo}"))

        if opts["log"]:
            Path(opts["log"]).parent.mkdir(parents=True, exist_ok=True)
            Path(opts["log"]).write_text(json.dumps({"dry_run": opts["dry_run"], "aplicadas": aplicadas,
                                                     "conflictos": conflictos}, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
