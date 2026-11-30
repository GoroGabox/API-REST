"""Quita el número repetido de las listas numeradas de un curso ya convertido (sin IA ni BD).

El conversor del «Material de estudio» (A2–A5) dejaba «1. **1.** texto»: el número de la lista
markdown más el que el Word traía escrito en negrita, y el alumno veía «1. 1. texto». El conversor
ya está corregido (``material_docx._sin_numero``); este comando arregla los JSON generados antes,
sin regenerarlos (``material_docx.corregir_numeracion``). Solo toca ``lessons[].contenido`` de
texto; un número escrito distinto al de la lista se deja (no es duplicado).

    python manage.py corregir_numeracion --file out/prof/A2/a2_mej.json --out out/prof/A2/a2_mej.json [--dry-run]

Luego ``import_course`` (el audio de esas lecciones queda marcado como obsoleto, porque el texto
cambió, y se rehace solo con ``generate_media``).
"""
from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.processors.material_docx import corregir_numeracion


class Command(BaseCommand):
    help = "Quita el número repetido («1. 1. texto») de las listas numeradas de un JSON de curso."

    def add_arguments(self, parser):
        parser.add_argument("--file", required=True)
        parser.add_argument("--out", help="JSON de salida (por defecto, el mismo --file).")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **o):
        src = Path(o["file"])
        if not src.exists():
            raise CommandError(f"No existe {src}")
        curso = json.loads(src.read_text(encoding="utf-8"))
        total = lecciones = 0
        for lec in curso.get("lessons") or []:
            texto = lec.get("contenido")
            if not isinstance(texto, str):
                continue
            nuevo, n = corregir_numeracion(texto)
            if n:
                total += n
                lecciones += 1
                if not o["dry_run"]:
                    lec["contenido"] = nuevo
        if not o["dry_run"] and total:
            Path(o["out"] or src).write_text(json.dumps(curso, ensure_ascii=False, indent=2), encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(
            f"{src.name}: {total} ítems con el número repetido en {lecciones} lecciones"
            + (" (dry-run, nada escrito)" if o["dry_run"] else "")))
