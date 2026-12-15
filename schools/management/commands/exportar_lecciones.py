"""Exporta las lecciones vigentes de un curso desde la BD al JSON del pipeline de audio.

El texto vigente vive en la BD (correcciones y lecciones integradas directo, como las
de mecánica), no en los JSON de ``out/``. Este comando arma el ``{manifest, lessons}``
que consume ``generate_media`` (guion → TTS) y luego ``import_course --solo-audio``,
que identifica cada lección por curso + unidad + posición + nombre.

Solo lee la BD. Exporta las lecciones del curso base (sin escuela) con unidad,
excluida la unidad 0 «Antes de empezar» (su audio lo maneja ``presentacion_curso``).

``--previo``: JSON de curso anterior; por identidad (unidad_orden, posicion, nombre)
hereda ``anexo``, ``transcripcion`` y ``audio_meta``. ``generate_media`` compara
``audio_meta.hash_contenido`` con el texto exportado y rehace solo los guiones cuyo
texto cambió. La ``transcripcion`` de la BD NO se exporta: sin ``audio_meta`` no se
sabe de qué texto salió.

Uso:
    python manage.py exportar_lecciones --curso B --out out/audio/b/b_bd.json [--previo out/b_pub.json] [--tratamiento tu|usted]
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.exporters.django_importer import ORDEN_PRESENTACION
from schools.models import Curso, Leccion, Unidad

TRATAMIENTOS = ("tu", "usted")
CAMPOS_HEREDADOS = ("anexo", "transcripcion", "audio_meta")


def _normalizar_tratamiento(valor) -> str | None:
    v = (str(valor or "")).strip().lower().replace("ú", "u")
    if not v:
        return None
    if v not in TRATAMIENTOS:
        raise CommandError(f"Tratamiento desconocido: «{valor}» (tu | usted).")
    return v


def _contenido(leccion: Leccion):
    """Texto tal cual; si no es lectura y el contenido es JSON (quiz…), parseado."""
    texto = leccion.contenido or ""
    if leccion.tipo != "texto" and texto.lstrip()[:1] in ("{", "["):
        try:
            return json.loads(texto)
        except ValueError:
            pass
    return texto


def identidad(lesson: dict) -> tuple[int, int, str]:
    return int(lesson["unidad_orden"]), int(lesson["posicion"]), str(lesson["nombre"])


def exportar_curso(curso: Curso) -> tuple[dict, list[dict]]:
    unidades = (Unidad.objects.filter(curso=curso)
                .exclude(orden=ORDEN_PRESENTACION).order_by("orden", "id"))
    manifest = {
        "curso": {"codigo": curso.codigo, "nombre": curso.nombre},
        "unidades": [{"orden": u.orden, "nombre": u.nombre} for u in unidades],
    }
    lecciones = (Leccion.objects
                 .filter(curso=curso, escuela__isnull=True, unidad__isnull=False)
                 .exclude(unidad__orden=ORDEN_PRESENTACION)
                 .select_related("unidad")
                 .prefetch_related("recursos")
                 .order_by("unidad__orden", "posicion", "id"))
    lessons = []
    for lec in lecciones:
        lessons.append({
            "unidad_orden": lec.unidad.orden,
            "posicion": lec.posicion,
            "nombre": lec.nombre,
            "tipo": lec.tipo,
            "contenido": _contenido(lec),
            "recursos": [
                {"tipo": r.tipo, "rol": r.rol, "clave": r.clave, "url": r.url,
                 "orden": r.orden, "titulo": r.titulo, "meta": r.meta or {}}
                for r in sorted(lec.recursos.all(), key=lambda r: (r.orden, r.id))
            ],
        })
    return manifest, lessons


def heredar(lessons: list[dict], previas: list[dict]) -> dict:
    """Copia anexo/transcripcion/audio_meta del previo por identidad. Devuelve conteos.

    Primero por (unidad, posición, nombre); si no calza, por (unidad, nombre) cuando ese
    nombre es único en la unidad en ambos lados (una lección insertada antes corre las
    posiciones, p. ej. las «Cómo funciona…» de mecánica).
    """
    por_id = {}
    for p in previas:
        try:
            por_id.setdefault(identidad(p), p)
        except (KeyError, TypeError, ValueError):
            continue

    def _por_nombre(items):
        cuenta: dict = {}
        for k in items:
            cuenta.setdefault((k[0], k[2]), []).append(k)
        return {c: v[0] for c, v in cuenta.items() if len(v) == 1}

    previo_nombre = _por_nombre(por_id)
    actuales = []
    for lesson in lessons:
        try:
            actuales.append(identidad(lesson))
        except (KeyError, TypeError, ValueError):
            actuales.append(None)
    actual_nombre = _por_nombre([k for k in actuales if k])
    usadas = set()
    coinciden = 0
    reubicadas = 0
    for lesson, clave in zip(lessons, actuales):
        if clave is None:
            continue
        previa = por_id.get(clave)
        if previa is None or clave in usadas:
            alt = previo_nombre.get((clave[0], clave[2]))
            if alt is None or alt in usadas or actual_nombre.get((clave[0], clave[2])) != clave or alt in actuales:
                continue
            previa, clave = por_id[alt], alt
            reubicadas += 1
        coinciden += 1
        usadas.add(clave)
        for campo in CAMPOS_HEREDADOS:
            if campo in previa:
                lesson[campo] = previa[campo]
    solo_previo = [k for k in por_id if k not in usadas]
    return {
        "coinciden": coinciden,
        "reubicadas": reubicadas,
        "nuevas": len(lessons) - coinciden,
        "solo_previo": solo_previo,
    }


class Command(BaseCommand):
    help = "Exporta las lecciones vigentes de un curso (BD) al JSON {manifest, lessons} del pipeline de audio. Solo lectura."

    def add_arguments(self, parser):
        parser.add_argument("--curso", required=True, help="Código del curso (B, A2, C…).")
        parser.add_argument("--out", required=True, help="Ruta del JSON de salida.")
        parser.add_argument("--previo", default=None,
                            help="JSON de curso previo: hereda anexo, transcripcion y audio_meta por identidad.")
        parser.add_argument("--tratamiento", default=None, choices=list(TRATAMIENTOS),
                            help="Trato del guion (default: el del previo o «tu»).")

    def handle(self, *args, **opts):
        codigo = opts["curso"]
        cursos = list(Curso.objects.filter(codigo=codigo))
        if not cursos:
            raise CommandError(f"No existe un curso con código {codigo}.")
        if len(cursos) > 1:
            raise CommandError(f"Hay {len(cursos)} cursos con código {codigo}: no sé cuál exportar.")
        curso = cursos[0]

        previo = None
        if opts["previo"]:
            ruta = Path(opts["previo"])
            if not ruta.exists():
                raise CommandError(f"No existe {ruta}.")
            previo = json.loads(ruta.read_text(encoding="utf-8"))
            if not isinstance(previo, dict) or not isinstance(previo.get("lessons"), list):
                raise CommandError("El JSON previo debe tener 'lessons'.")

        manifest, lessons = exportar_curso(curso)
        tratamiento_previo = ((previo or {}).get("manifest") or {}).get("curso", {}).get("tratamiento")
        manifest["curso"]["tratamiento"] = (
            _normalizar_tratamiento(opts["tratamiento"])
            or _normalizar_tratamiento(tratamiento_previo)
            or "tu"
        )

        herencia = heredar(lessons, previo["lessons"]) if previo else None

        out = Path(opts["out"])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"manifest": manifest, "lessons": lessons}, ensure_ascii=False, indent=2),
                       encoding="utf-8")

        tipos = Counter(l["tipo"] for l in lessons)
        con_trans = sum(1 for l in lessons if l.get("transcripcion"))
        anexos = sum(1 for l in lessons if l.get("anexo"))
        self.stdout.write(f"Curso {curso.codigo} «{curso.nombre}» · tratamiento {manifest['curso']['tratamiento']}")
        self.stdout.write(f"  unidades: {len(manifest['unidades'])} (sin la unidad {ORDEN_PRESENTACION})")
        self.stdout.write(f"  lecciones: {len(lessons)} · por tipo: "
                          + ", ".join(f"{t} {n}" for t, n in sorted(tipos.items())))
        self.stdout.write(f"  con transcripción heredada: {con_trans} · anexos: {anexos}")
        if herencia is not None:
            self.stdout.write(
                f"  previo: {herencia['coinciden']} coinciden ({herencia['reubicadas']} por nombre, otra posición) · {herencia['nuevas']} nuevas (solo en BD) · "
                f"{len(herencia['solo_previo'])} del previo no están en la BD")
            for u, p, n in herencia["solo_previo"][:20]:
                self.stdout.write(f"    - U{u}.{p} «{n}»")
            if len(herencia["solo_previo"]) > 20:
                self.stdout.write(f"    … y {len(herencia['solo_previo']) - 20} más")
        self.stdout.write(self.style.SUCCESS(f"Escrito {out}"))
