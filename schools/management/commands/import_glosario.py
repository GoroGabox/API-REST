"""Lleva a la BD el glosario armado por ``build_glosario`` (sin IA; también en producción).

    python manage.py import_glosario --file out/glosario/glosario.json [--dry-run] [--desactivar-ausentes]

- Upsert por slug (si no, por término sin tildes ni mayúsculas).
- Un término ``origen=manual`` (escrito por el admin) nunca se pisa: solo se le
  suman formas y fuentes nuevas.
- ``--desactivar-ausentes`` desactiva (no borra) los términos no manuales que el
  JSON ya no trae.
- Filtra las formas que no sirven para enlazar (fragmentos y paráfrasis,
  ``glosario_match.forma_valida``).
- Al final recalcula en qué cursos aparece cada término (``reindexar_glosario``) y
  apaga el enlace (``enlazar=False``, siguen en el glosario) de los términos de
  **una palabra** que aparecen en más del ``--max-frecuencia`` de las lecciones
  (def. 15 %: «Vehículo», «Conductor»…); no toca los manuales.
"""
from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from content_pipeline import taxonomy
from content_pipeline.processors.glosario_match import forma_valida, normalizar
from schools.glosario import invalidar, reindexar
from schools.models import Categoria, Glosario, Leccion, LeccionRecurso, slug_unico_glosario

MAX_FRECUENCIA_ENLACE = 0.15


def _clave(texto: str) -> str:
    return " ".join(normalizar(texto or "").split())


def _categoria(nombre: str | None, cache: dict):
    if not nombre:
        return None
    nombre = taxonomy.resolve(nombre)
    if nombre not in cache:
        k = taxonomy.canonical_key(nombre)
        cat = next((c for c in Categoria.objects.all() if taxonomy.canonical_key(c.nombre) == k), None)
        if cat is None:
            cat = Categoria.objects.create(nombre=nombre, color_hex=taxonomy.color_for(nombre))
        cache[nombre] = cat
    return cache[nombre]


def _unicas(xs):
    out, vistos = [], set()
    for x in xs:
        k = _clave(x) if isinstance(x, str) else json.dumps(x, sort_keys=True, ensure_ascii=False)
        if k not in vistos:
            vistos.add(k)
            out.append(x)
    return out


class Command(BaseCommand):
    help = "Importa el glosario (JSON de build_glosario): upsert sin pisar términos manuales."

    def add_arguments(self, parser):
        parser.add_argument("--file", required=True)
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--desactivar-ausentes", action="store_true")
        parser.add_argument("--max-frecuencia", type=float, default=MAX_FRECUENCIA_ENLACE,
                            help="Fracción de lecciones sobre la cual un término de una palabra no se enlaza.")

    def handle(self, *args, **o):
        path = Path(o["file"])
        if not path.exists():
            raise CommandError(f"No existe {path}")
        doc = json.loads(path.read_text(encoding="utf-8"))
        terminos = doc.get("terminos") or []
        if not terminos:
            raise CommandError("El JSON no trae términos.")

        stats = {"creados": 0, "actualizados": 0, "manuales": 0, "desactivados": 0, "con_imagen": 0,
                 "sin_enlace_frecuentes": 0}
        with transaction.atomic():
            existentes = list(Glosario.objects.all())
            por_slug = {g.slug: g for g in existentes}
            por_clave = {_clave(g.termino): g for g in existentes}
            cats: dict = {}
            vistos: set[int] = set()
            for t in terminos:
                termino = (t.get("termino") or "").strip()
                if not termino:
                    continue
                g = por_slug.get(t.get("slug") or "") or por_clave.get(_clave(termino))
                imagen = t.get("imagen") or {}
                recurso = (LeccionRecurso.objects.filter(url=imagen["url"]).order_by("id").first()
                           if imagen.get("url") else None)
                if g is not None and g.origen == "manual":
                    g.formas = _unicas([*(g.formas or [termino]),
                                        *[f for f in t.get("formas", []) if forma_valida(g.termino, f)]])
                    g.fuentes = _unicas([*(g.fuentes or []), *t.get("fuentes", [])])
                    if not g.imagen_url and imagen.get("url"):
                        g.imagen_url, g.imagen_pie, g.imagen_recurso = imagen["url"], imagen.get("pie", "")[:300], recurso
                    if not g.categoria_id:
                        g.categoria = _categoria(t.get("categoria"), cats)
                    g.save()
                    stats["manuales"] += 1
                    vistos.add(g.id)
                    continue
                campos = {
                    "termino": termino[:150],
                    "significado": t.get("significado") or "",
                    "formas": _unicas([termino, *[f for f in t.get("formas", []) if forma_valida(termino, f)]]),
                    "ejemplo": t.get("ejemplo") or "",
                    "categoria": _categoria(t.get("categoria"), cats),
                    "origen": t.get("origen") if t.get("origen") in ("guia", "libro", "leccion") else "leccion",
                    "fuentes": t.get("fuentes") or [],
                    "imagen_url": imagen.get("url", ""),
                    "imagen_pie": (imagen.get("pie") or "")[:300],
                    "imagen_recurso": recurso,
                }
                if g is None:
                    g = Glosario(**campos, slug=t.get("slug") or slug_unico_glosario(termino))
                    g.save()
                    por_slug[g.slug] = g
                    por_clave[_clave(g.termino)] = g
                    stats["creados"] += 1
                else:
                    for k, v in campos.items():
                        setattr(g, k, v)
                    g.activo = True
                    g.save()
                    stats["actualizados"] += 1
                stats["con_imagen"] += bool(g.imagen_url)
                vistos.add(g.id)
            if o["desactivar_ausentes"]:
                stats["desactivados"] = (Glosario.objects.exclude(id__in=vistos).exclude(origen="manual")
                                         .filter(activo=True).update(activo=False))
            por_termino = reindexar(self.stdout)
            total = Leccion.objects.filter(escuela__isnull=True).exclude(contenido="").count()
            # Repetir: al apagar «Conductor», «Conductora/conductor» pasa a calzar donde él calzaba.
            for _ in range(5 if total else 0):
                frecuentes = [slug for slug, ids in por_termino.items() if len(set(ids)) / total > o["max_frecuencia"]]
                qs = (Glosario.objects.filter(slug__in=frecuentes, enlazar=True).exclude(origen="manual")
                      .exclude(termino__contains=" "))
                n = qs.update(enlazar=False)
                invalidar()
                if not n:
                    break
                stats["sin_enlace_frecuentes"] += n
                por_termino = reindexar()
            if o["dry_run"]:
                transaction.set_rollback(True)

        prefijo = "[dry-run] " if o["dry_run"] else ""
        self.stdout.write(self.style.SUCCESS(f"{prefijo}Glosario: {stats}"))
