"""Lleva al glosario las imágenes nuevas de las figuras de un curso (sin IA, no toca la BD).

Cada término con imagen guarda ``imagen.curso`` + ``imagen.clave`` (la figura de la lección). Si en
el JSON publicado del curso esa figura cambió de URL (``rerender_figuras``, ``senales_anexo``…),
el término pasa a la URL nueva (la anterior queda en ``imagen.url_anterior``). Una figura separada
en varias (``<clave>-1``, ``-2``…) toma la parte cuyo nombre de señal más se parece al término.
Las figuras con ``meta.senal`` también dan su pie (el nombre de la señal).

    python manage.py actualizar_glosario_imagenes --glosario out/glosario/glosario_r2.json \\
        --course out/b_300/b_senales_r2.json --out out/glosario/glosario_senales_r2.json

Luego ``import_glosario --file <out>``.
"""
from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.processors import senales as S


class Command(BaseCommand):
    help = "Actualiza las imágenes del glosario con las URLs publicadas de las figuras de los cursos."

    def add_arguments(self, parser):
        parser.add_argument("--glosario", required=True)
        parser.add_argument("--course", nargs="+", required=True, help="JSON publicados (con url).")
        parser.add_argument("--out", required=True)

    def handle(self, *args, **o):
        g = json.loads(Path(o["glosario"]).read_text(encoding="utf-8"))
        recursos: dict[tuple[str, str], dict] = {}
        for ruta in o["course"]:
            c = json.loads(Path(ruta).read_text(encoding="utf-8"))
            cod = (c.get("manifest") or {}).get("curso", {}).get("codigo")
            if not cod:
                raise CommandError(f"{ruta}: sin manifest.curso.codigo")
            for l in c.get("lessons") or []:
                for r in l.get("recursos") or []:
                    if r.get("tipo") == "imagen" and r.get("url"):
                        recursos.setdefault((cod, r["clave"]), r)
        cambios = []
        for t in g.get("terminos") or []:
            im = t.get("imagen") or {}
            if not im.get("curso") or not im.get("clave"):
                continue
            r = recursos.get((im["curso"], im["clave"]))
            if r is None:                               # separada en partes
                partes = [v for (cod, k), v in recursos.items() if cod == im["curso"] and k.startswith(im["clave"] + "-")]
                if partes:
                    r = max(partes, key=lambda p: S.similitud(t["termino"], ((p.get("meta") or {}).get("senal") or {}).get("nombre", "")))
            if r is None or r["url"] == im.get("url"):
                continue
            im["url_anterior"] = im.get("url")
            im["url"] = r["url"]
            im["clave"] = r["clave"]
            senal = (r.get("meta") or {}).get("senal")
            if senal:
                im["pie"] = senal["nombre"].capitalize()
            cambios.append(f"{t['termino']} → {r['clave']}")
        Path(o["out"]).write_text(json.dumps(g, ensure_ascii=False, indent=1), encoding="utf-8")
        self.stdout.write("\n".join(cambios))
        self.stdout.write(self.style.SUCCESS(f"{o['out']}: {len(cambios)} imágenes actualizadas"))
