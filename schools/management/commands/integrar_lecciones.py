"""Crea o actualiza lecciones base con sus figuras, y agrega figuras a lecciones existentes.

    python manage.py integrar_lecciones --file lecciones_mecanica.json --figuras DIR --storage local|s3 [--dry-run] [--curso B]

JSON:
  {
    "lecciones": [{
      "cursos": ["B"], "junto_a": "<nombre de una lección de la unidad>",
      "nombre": "...", "descripcion": "...", "duracion_min": 20, "contenido": "<Markdown con {{figura:CLAVE}}>",
      "figuras": ["CLAVE", ...]
    }],
    "figuras_en": [{"cursos": [...], "leccion": "<nombre existente>", "figuras": ["CLAVE", ...]}],
    "figuras": {"CLAVE": {"archivo": "CLAVE.webp", "pie": "...", "alt": "...", "ancho": 0, "alto": 0, "meta": {...}}}
  }

- La unidad es la de la lección ``junto_a`` (por curso + nombre, solo lecciones base). La lección
  nueva va antes de la primera evaluación (tipo ``quiz``) o de «Ideas clave…» de esa unidad; las
  siguientes se corren una posición. Si ya existe (mismo curso + unidad + nombre) se actualiza en su lugar.
- Las figuras se suben con el almacenamiento de medios del pipeline (``MEDIA_STORAGE``: local o s3)
  bajo ``course_images/spark/`` y se registran como ``LeccionRecurso`` (rol figura) con su ``clave``.
  Idempotente: misma clave = mismo archivo (se nombra por hash).
- Al final reindexa el glosario.
"""
from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F

from content_pipeline.media.storage import get_storage
from schools.glosario import reindexar
from schools.models import Leccion, LeccionRecurso


def _base(curso: str, nombre: str):
    return Leccion.objects.filter(escuela__isnull=True, curso__codigo__iexact=curso, nombre__iexact=nombre)


class Command(BaseCommand):
    help = "Crea/actualiza lecciones base y sus figuras (idempotente)."

    def add_arguments(self, parser):
        parser.add_argument("--file", required=True)
        parser.add_argument("--figuras", required=True, help="Carpeta con los archivos de las figuras.")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--curso", action="append")
        parser.add_argument("--storage", choices=["local", "s3"], required=True,
                            help="Dónde subir las figuras (obligatorio: s3 es el bucket de producción).")

    def handle(self, *args, **o):
        doc = json.loads(Path(o["file"]).read_text(encoding="utf-8"))
        carpeta = Path(o["figuras"])
        figs = doc.get("figuras", {})
        storage = get_storage(o["storage"], kind="images")
        self.stdout.write(f"Almacenamiento: {getattr(storage, 'describe', lambda: storage.name)()}")
        subidas: dict[str, str] = {}

        def url_de(clave: str) -> str:
            if clave in subidas:
                return subidas[clave]
            f = figs.get(clave)
            if not f:
                raise CommandError(f"Figura {clave} sin datos en el JSON")
            path = carpeta / f["archivo"]
            if not path.exists():
                raise CommandError(f"No existe {path}")
            nombre = f"spark/{f['archivo']}"
            url = storage.url(nombre) if (o["dry_run"] or storage.exists(nombre)) else storage.save(nombre, path.read_bytes())
            subidas[clave] = url
            return url

        def poner_figuras(lec: Leccion, claves: list[str]) -> int:
            n = 0
            for orden, clave in enumerate(claves, start=1):
                f = figs[clave]
                meta = {"pie": f.get("pie", ""), "alt": f.get("alt", ""), "ancho": f.get("ancho"),
                        "alto": f.get("alto"), "origen": "spark-to-wheels", **(f.get("meta") or {})}
                LeccionRecurso.objects.update_or_create(
                    leccion=lec, clave=clave,
                    defaults={"tipo": "imagen", "rol": "figura", "url": url_de(clave), "orden": 900 + orden,
                              "titulo": f.get("pie", "")[:255], "meta": meta})
                n += 1
            return n

        stats = {"creadas": 0, "actualizadas": 0, "figuras": 0, "omitidas": 0}
        with transaction.atomic():
            for spec in doc.get("lecciones", []):
                for curso in spec["cursos"]:
                    if o.get("curso") and curso not in o["curso"]:
                        continue
                    ref = _base(curso, spec["junto_a"])
                    if ref.count() != 1:
                        self.stderr.write(f"  [{curso}] «{spec['junto_a']}»: {ref.count()} lecciones; se omite «{spec['nombre']}»")
                        stats["omitidas"] += 1
                        continue
                    ref = ref.get()
                    unidad = ref.unidad
                    lec = Leccion.objects.filter(escuela__isnull=True, curso=ref.curso, unidad=unidad,
                                                 nombre__iexact=spec["nombre"]).first()
                    campos = {"contenido": spec["contenido"].strip() + "\n", "tipo": "texto",
                              "descripcion": (spec.get("descripcion") or "")[:255],
                              "duracion_min": spec.get("duracion_min", 15), "categoria_id": ref.categoria_id}
                    if lec is None:
                        hermanas = Leccion.objects.filter(escuela__isnull=True, unidad=unidad).order_by("posicion", "id")
                        tope = next((h for h in hermanas if h.tipo == "quiz" or h.nombre.lower().startswith("ideas clave")), None)
                        if tope is None:
                            pos = (hermanas.last().posicion + 1) if hermanas.exists() else 1
                        else:
                            pos = tope.posicion
                            hermanas.filter(posicion__gte=pos).update(posicion=F("posicion") + 1)
                        lec = Leccion.objects.create(curso=ref.curso, unidad=unidad, nombre=spec["nombre"],
                                                     posicion=pos, **campos)
                        stats["creadas"] += 1
                        accion = f"creada en posición {pos}"
                    else:
                        for k, v in campos.items():
                            setattr(lec, k, v)
                        lec.save()
                        stats["actualizadas"] += 1
                        accion = f"actualizada (posición {lec.posicion})"
                    stats["figuras"] += poner_figuras(lec, spec.get("figuras", []))
                    self.stdout.write(f"  [{curso}] {lec.nombre} (id {lec.id}): {accion}, "
                                      f"{len(spec.get('figuras', []))} figuras, {len(lec.contenido)} caracteres")
            for spec in doc.get("figuras_en", []):
                for curso in spec["cursos"]:
                    if o.get("curso") and curso not in o["curso"]:
                        continue
                    qs = _base(curso, spec["leccion"])
                    if qs.count() != 1:
                        self.stderr.write(f"  [{curso}] «{spec['leccion']}»: {qs.count()} lecciones; se omiten sus figuras")
                        stats["omitidas"] += 1
                        continue
                    stats["figuras"] += poner_figuras(qs.get(), spec["figuras"])
            if not o["dry_run"]:
                reindexar(self.stdout)
            else:
                transaction.set_rollback(True)
        pre = "[dry-run] " if o["dry_run"] else ""
        self.stdout.write(self.style.SUCCESS(f"{pre}Lecciones: {stats}"))
