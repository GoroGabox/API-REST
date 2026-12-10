"""Inserta recuadros de profundización en lecciones base, sin tocar el resto del texto.

    python manage.py integrar_recuadros --file recuadros_mecanica.json [--dry-run] [--curso B] [--previa DIR]

El JSON trae grupos ``{cursos, leccion, insertos}``; cada inserto va como recuadro
``> [!<tipo>] <prefijo>: <titulo>`` al final de la sección ``despues_de`` (subtítulo
``### …`` o párrafo en negrita ``**…**``) o justo antes de la línea ``antes_de``.

- La lección se busca por código de curso + nombre (los id difieren entre local y producción),
  solo entre las lecciones base (``escuela`` nula).
- Idempotente: antes de insertar quita todos los recuadros cuyo título empieza por ``prefijo``,
  y agrega la línea de ``atribucion`` en «## Fuente» una sola vez.
- Si falta una lección o un ancla, avisa y no toca esa lección.
- Al final reindexa el glosario, para que los términos del texto nuevo se enlacen.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from schools.glosario import reindexar
from schools.models import Leccion


def _es_subtitulo(linea: str) -> int:
    """Nivel del subtítulo Markdown (``#``=1…), o 0 si no lo es."""
    m = re.match(r"^(#{1,6})\s", linea)
    return len(m.group(1)) if m else 0


def _es_negrita_sola(linea: str) -> bool:
    return bool(re.fullmatch(r"\*\*[^*].*\*\*", linea.strip()))


def quitar_recuadros(lineas: list[str], tipo: str, prefijo: str) -> tuple[list[str], int]:
    cabecera = re.compile(rf"^>\s*\[!{re.escape(tipo)}\]\s*{re.escape(prefijo)}", re.I)
    out, i, n = [], 0, 0
    while i < len(lineas):
        if cabecera.match(lineas[i]):
            n += 1
            while i < len(lineas) and lineas[i].startswith(">"):
                i += 1
            if i < len(lineas) and not lineas[i].strip():   # la línea en blanco que lo separaba
                i += 1
            continue
        out.append(lineas[i])
        i += 1
    return out, n


def fin_de_seccion(lineas: list[str], i: int) -> int:
    """Índice donde termina la sección que abre la línea ``i``."""
    nivel = _es_subtitulo(lineas[i])
    negrita = not nivel and _es_negrita_sola(lineas[i])
    j = i + 1
    while j < len(lineas):
        n = _es_subtitulo(lineas[j])
        if n and (negrita or n <= nivel):
            break
        if negrita and _es_negrita_sola(lineas[j]):
            break
        j += 1
    while j > i + 1 and not lineas[j - 1].strip():      # sin las líneas en blanco del final
        j -= 1
    return j


def recuadro(tipo: str, prefijo: str, ins: dict) -> list[str]:
    out = [f"> [!{tipo}] {prefijo}: {ins['titulo']}"]
    for p in ins["parrafos"]:
        out.append(">")
        out.extend(f"> {ln}" if ln else ">" for ln in p.splitlines())
    return out


def insertar(lineas: list[str], tipo: str, prefijo: str, insertos: list[dict]) -> tuple[list[str], list[str]]:
    faltan = []
    for ins in insertos:
        bloque = recuadro(tipo, prefijo, ins)
        if "antes_de" in ins:
            ancla = ins["antes_de"].strip()
            idx = next((k for k, ln in enumerate(lineas) if ln.strip().startswith(ancla)), None)
            if idx is None:
                faltan.append(f"antes_de «{ancla}»")
                continue
            lineas[idx:idx] = [*bloque, ""]
        else:
            ancla = ins["despues_de"].strip()
            idx = next((k for k, ln in enumerate(lineas) if ln.strip() == ancla), None)
            if idx is None:
                faltan.append(f"despues_de «{ancla}»")
                continue
            fin = fin_de_seccion(lineas, idx)
            lineas[fin:fin] = ["", *bloque]
    return lineas, faltan


def con_atribucion(lineas: list[str], atribucion: str) -> list[str]:
    if any(atribucion in ln for ln in lineas):
        return lineas
    # una versión anterior de la misma atribución (mismo comienzo) se reemplaza, no se duplica
    inicio = atribucion[:40]
    lineas = [ln for ln in lineas if not ln.startswith(inicio)]
    idx = next((k for k, ln in enumerate(lineas) if ln.strip().lower() == "## fuente"), None)
    if idx is None:
        return [*lineas, "", "## Fuente", atribucion]
    fin = fin_de_seccion(lineas, idx)
    lineas[fin:fin] = [atribucion]
    return lineas


class Command(BaseCommand):
    help = "Inserta recuadros de profundización (idempotente) en lecciones base."

    def add_arguments(self, parser):
        parser.add_argument("--file", required=True)
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--curso", action="append", help="Limitar a este código de curso (repetible).")
        parser.add_argument("--previa", help="Carpeta donde escribir el Markdown resultante de cada lección.")

    def handle(self, *args, **o):
        path = Path(o["file"])
        if not path.exists():
            raise CommandError(f"No existe {path}")
        doc = json.loads(path.read_text(encoding="utf-8"))
        tipo, prefijo, atribucion = doc.get("tipo", "DATO"), doc["prefijo"], doc.get("atribucion")
        previa = Path(o["previa"]) if o.get("previa") else None
        if previa:
            previa.mkdir(parents=True, exist_ok=True)

        stats = {"lecciones": 0, "recuadros": 0, "quitados": 0, "sin_leccion": 0, "con_errores": 0}
        with transaction.atomic():
            for g in doc["grupos"]:
                for curso in g["cursos"]:
                    if o.get("curso") and curso not in o["curso"]:
                        continue
                    qs = Leccion.objects.filter(escuela__isnull=True, curso__codigo__iexact=curso,
                                                nombre__iexact=g["leccion"])
                    if qs.count() != 1:
                        self.stderr.write(f"  [{curso}] «{g['leccion']}»: {qs.count()} lecciones; se omite")
                        stats["sin_leccion"] += 1
                        continue
                    lec = qs.get()
                    lineas, quitados = quitar_recuadros((lec.contenido or "").splitlines(), tipo, prefijo)
                    lineas, faltan = insertar(lineas, tipo, prefijo, g["insertos"])
                    if faltan:
                        self.stderr.write(f"  [{curso}] «{lec.nombre}» (id {lec.id}): falta {', '.join(faltan)}; se omite")
                        stats["con_errores"] += 1
                        continue
                    if atribucion:
                        lineas = con_atribucion(lineas, atribucion)
                    nuevo = "\n".join(lineas).rstrip() + "\n"
                    antes = len(lec.contenido or "")
                    if previa:
                        (previa / f"{curso}-{lec.id}.md").write_text(nuevo, encoding="utf-8")
                    if nuevo != (lec.contenido or ""):
                        lec.contenido = nuevo
                        lec.save(update_fields=["contenido"])
                    stats["lecciones"] += 1
                    stats["recuadros"] += len(g["insertos"])
                    stats["quitados"] += quitados
                    self.stdout.write(f"  [{curso}] {lec.nombre} (id {lec.id}): {antes} → {len(nuevo)} caracteres, "
                                      f"{len(g['insertos'])} recuadros")
            if stats["lecciones"] and not o["dry_run"]:
                reindexar(self.stdout)
            if o["dry_run"]:
                transaction.set_rollback(True)

        prefijo_log = "[dry-run] " if o["dry_run"] else ""
        self.stdout.write(self.style.SUCCESS(f"{prefijo_log}Recuadros: {stats}"))
