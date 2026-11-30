"""Arma el glosario de los cursos (JSON revisable) desde libros, guías y lecciones.

No toca la BD. Definiciones solo de la fuente (ver content_pipeline/processors/glosario.py).

    python manage.py build_glosario \\
        --libro "libro.pdf=Libro del Nuevo Conductor Clase B (CONASET)" \\
        --libro "libro_pro.pdf=Libro del Nuevo Conductor Profesional (CONASET)" \\
        --libro "libro_c.pdf=Libro del Nuevo Conductor Motociclistas (CONASET)" \\
        --guia "out/a4/a4_pub.json=Guía del alumno A4" \\
        --course-json out/b_pub_v5.json --course-json out/prof/A2/a2_audio.json ... \\
        --out out/glosario/glosario.json --csv out/glosario/glosario.csv

Luego: revisar el JSON/CSV → ``import_glosario --file out/glosario/glosario.json``.
"""
from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.llm.client import LLMClient, default_model, draft_model
from content_pipeline.processors import glosario as G

REVISION = Path(__file__).resolve().parents[3] / "content_pipeline" / "glosario_revision.json"

# US$ por millón de tokens (aprox.; Haiku 4.5) para --solo-estimar.
USD_M_IN, USD_M_OUT = 1.0, 5.0


def _par(valor: str) -> tuple[Path, str | None]:
    ruta, _, nombre = valor.partition("=")
    return Path(ruta.strip()), (nombre.strip() or None)


class Command(BaseCommand):
    help = "Glosario de los cursos (solo de la fuente) → JSON revisable para import_glosario."

    def add_arguments(self, parser):
        parser.add_argument("--libro", action="append", default=[],
                            help="PDF/DOCX con capítulo de glosario/definiciones: ruta[=nombre]. El orden es la prioridad.")
        parser.add_argument("--guia", action="append", default=[],
                            help="JSON de curso con tablas «Término | Definición» en anexos: ruta[=nombre].")
        parser.add_argument("--course-json", action="append", default=[],
                            help="JSON de curso publicado: lecciones (IA), figuras y apariciones.")
        parser.add_argument("--out", required=True)
        parser.add_argument("--csv", help="CSV para revisión humana.")
        parser.add_argument("--sin-ia", action="store_true",
                            help="Sin extracción de lecciones ni sinónimos; imágenes solo por pie exacto.")
        parser.add_argument("--sinonimos", action="store_true",
                            help="IA agrupa sinónimos (experimental: tiende a unir conceptos distintos).")
        parser.add_argument("--solo-estimar", action="store_true", help="Cuánto costaría la IA; no escribe.")
        parser.add_argument("--limit", type=int, help="Máximo de lecciones por curso (pruebas).")
        parser.add_argument("--model", help=f"Modelo de extracción y categorías (def. {draft_model()}).")
        parser.add_argument("--revision", default=str(REVISION),
                            help="JSON de decisiones humanas {quitar, sin_imagen} (def. content_pipeline/glosario_revision.json).")
        parser.add_argument("--image-model", help=f"Modelo que confirma las imágenes (def. {default_model()}).")

    def handle(self, *args, **o):
        cursos = []
        for ruta in o["course_json"]:
            p = Path(ruta)
            if not p.exists():
                raise CommandError(f"No existe {p}")
            cursos.append(json.loads(p.read_text(encoding="utf-8")))

        if o["solo_estimar"]:
            return self._estimar(cursos, o)

        usar_ia = not o["sin_ia"]
        if usar_ia and not LLMClient.is_available():
            raise CommandError("Falta ANTHROPIC_API_KEY (o usa --sin-ia).")
        cli = LLMClient(model=o["model"] or draft_model()) if usar_ia else None

        candidatos: list[dict] = []
        for valor in o["libro"]:
            ruta, nombre = _par(valor)
            ts = G.extraer_de_libro(ruta, nombre)
            self.stdout.write(f"Libro {ruta.name}: {len(ts)} definiciones")
            candidatos += ts
        for valor in o["guia"]:
            ruta, nombre = _par(valor)
            ts = G.extraer_de_tablas_guia(json.loads(ruta.read_text(encoding="utf-8")), nombre)
            self.stdout.write(f"Guía {ruta.name}: {len(ts)} definiciones")
            candidatos += ts

        out = Path(o["out"])
        out.parent.mkdir(parents=True, exist_ok=True)
        cache_path = out.with_name(out.stem + "_cache.json")
        cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
        descartes: list[dict] = []
        if usar_ia:
            for curso in cursos:
                self.stdout.write(f"Lecciones {G._codigo(curso)}:")
                try:
                    candidatos += G.extraer_de_lecciones(curso, client=cli, progreso=self.stdout.write,
                                                         descartes=descartes, cache=cache, limite=o["limit"])
                finally:
                    cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")

        terminos = G.fusionar(candidatos)
        self.stdout.write(f"Fusión: {len(candidatos)} -> {len(terminos)} términos")
        try:
            antes = len(terminos)
            terminos = G.respaldar_definiciones(terminos, cursos, client=cli, cache=cache, descartes=descartes)
            n_redef = sum(1 for t in terminos if t.get("redefinido"))
            self.stdout.write(f"Respaldo: {n_redef} re-redactadas, {antes - len(terminos)} descartadas")
            if usar_ia and o["sinonimos"]:
                terminos = G.agrupar_sinonimos(terminos, client=cli)
                self.stdout.write(f"Sinónimos: {len(terminos)} términos")
            if usar_ia:
                G.clasificar_categorias(terminos, client=cli)
            G.asignar_categorias(terminos, cursos)
            antes = len(terminos)
            terminos = G.quitar_sin_aparicion(terminos, descartes)
            self.stdout.write(f"Sin aparición en los cursos: {antes - len(terminos)} descartados")
            cli_img = LLMClient(model=o["image_model"] or default_model()) if usar_ia else None
            stats_img = G.asignar_imagenes(terminos, G.figuras_de(cursos), client=cli_img, usar_ia=usar_ia,
                                           cache=cache)
            self.stdout.write(f"Imágenes: {stats_img}")
        finally:
            cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        rev = Path(o["revision"]) if o["revision"] else None
        stats_rev = {}
        if rev and rev.exists():
            stats_rev = G.aplicar_revision(terminos, json.loads(rev.read_text(encoding="utf-8")), descartes)
            self.stdout.write(f"Revisión {rev.name}: {stats_rev}")

        doc = {
            "version": 1,
            "generado": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "modelo": cli.model if cli else None,
            "costo": {"extraccion": cli.meter.as_dict(), "imagenes": cli_img.meter.as_dict()} if cli and cli_img else None,
            "reporte": {**G.reporte(terminos, descartes), "imagenes": stats_img, "revision": stats_rev},
            "terminos": terminos,
            "descartados": descartes,
        }
        out.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(f"{out}: {len(terminos)} términos"))
        self.stdout.write(json.dumps(doc["reporte"] | {"sin_curso": len(doc["reporte"]["sin_curso"])},
                                     ensure_ascii=False))
        if doc["costo"]:
            self.stdout.write(f"Costo: {doc['costo']}")
        if o["csv"]:
            self._csv(Path(o["csv"]), terminos)

    def _csv(self, path: Path, terminos):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(["termino", "formas", "significado", "categoria", "origen", "cursos", "fuente", "cita",
                        "imagen_pie", "imagen_url"])
            for t in terminos:
                f0 = t["fuentes"][0]
                w.writerow([t["termino"], " | ".join(t["formas"]), t["significado"], t.get("categoria"), t["origen"],
                            ",".join(t.get("cursos") or []), f0.get("documento") or f"{f0.get('curso')} · {f0.get('leccion')}",
                            f0.get("cita"), (t.get("imagen") or {}).get("pie", ""), (t.get("imagen") or {}).get("url", "")])
        self.stdout.write(f"CSV: {path}")

    def _estimar(self, cursos, o):
        chars = trozos = 0
        for curso in cursos:
            lecs = [l for l in curso.get("lessons") or [] if G.leccion_extraible(l)][: o["limit"] or None]
            for lec in lecs:
                partes = G._trozos(lec.get("contenido") or "")
                trozos += len(partes)
                chars += sum(len(p) for p in partes)
        tok_in = chars / 3.5 + trozos * 900
        tok_out = trozos * 1800
        usd = tok_in / 1e6 * USD_M_IN + tok_out / 1e6 * USD_M_OUT
        self.stdout.write(f"{len(cursos)} cursos · {trozos} llamadas · {chars:,} caracteres · "
                          f"~{tok_in/1e3:,.0f}k tokens entrada / ~{tok_out/1e3:,.0f}k salida · ~US${usd:.2f} "
                          "(más sinónimos e imágenes, ~10%)")
