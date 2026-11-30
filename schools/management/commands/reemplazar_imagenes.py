"""Reemplaza figuras de un curso por la misma imagen tomada de un PDF fuente (más resolución).

La propuesta (``out/prof/reemplazo_imagenes/propuesta.json``, revisada a ojo) dice, por imagen
publicada (``urls``), de qué libro, página y recorte sale la versión nueva; las compuestas (varias
señales lado a lado en el Word) se rearman con sus partes, a la misma altura y con los mismos huecos.
Sin IA: solo se renderiza el PDF.

    python manage.py reemplazar_imagenes --propuesta out/prof/reemplazo_imagenes/propuesta.json \\
        --course out/prof/A2/a2_audio.json --out out/prof/A2/a2_img.json [--pdf-dir .]

Cada recurso reemplazado queda con ``archivo_local`` nuevo y sin ``url`` (``meta.url_anterior``
guarda la publicada, para volver atrás) y ``meta.reemplazo = {partes, propuesta}``.
Luego: ``publish_media`` → ``import_course``.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from .rerender_figuras import codificar

DIR_FIGURAS = "reemplazo_figuras"


def render_partes(partes: list[dict], huecos: list | None, alto_original: int, docs: dict) -> bytes:
    """PNG de la imagen nueva: una parte tal cual; varias, unidas en fila a la misma altura."""
    import fitz
    from PIL import Image

    ims = []
    for p in partes:
        pix = docs[p["libro"]][p["pagina"] - 1].get_pixmap(clip=fitz.Rect(p["bbox"]), dpi=p["dpi"], alpha=False)
        ims.append(Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB"))
    if len(ims) == 1:
        out = ims[0]
    else:
        h = min(i.height for i in ims)
        ims = [i if i.height == h else i.resize((round(i.width * h / i.height), h), Image.LANCZOS) for i in ims]
        k = h / max(1, alto_original)
        gaps = [max(4, round((huecos[j + 1][0] - huecos[j][1]) * k)) for j in range(len(ims) - 1)] \
            if huecos and len(huecos) == len(ims) else [round(h * 0.08)] * (len(ims) - 1)
        out = Image.new("RGB", (sum(i.width for i in ims) + sum(gaps), h), "white")
        x = 0
        for j, im in enumerate(ims):
            out.paste(im, (x, 0))
            x += im.width + (gaps[j] if j < len(gaps) else 0)
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()


class Command(BaseCommand):
    help = "Reemplaza figuras de un curso por su versión en un PDF fuente (propuesta revisada; sin IA)."

    def add_arguments(self, parser):
        parser.add_argument("--propuesta", required=True)
        parser.add_argument("--course", required=True, help="JSON del curso publicado (recursos con url).")
        parser.add_argument("--out", required=True)
        parser.add_argument("--pdf-dir", default=".", help="Carpeta de los PDF fuente (def. la actual).")
        parser.add_argument("--dry-run", action="store_true", help="Solo cuenta; no escribe.")

    def handle(self, *args, **o):
        import fitz

        prop_path, src, out = Path(o["propuesta"]), Path(o["course"]), Path(o["out"])
        for p in (prop_path, src):
            if not p.exists():
                raise CommandError(f"No existe {p}")
        reemplazos = json.loads(prop_path.read_text(encoding="utf-8"))["reemplazos"]
        por_url = {u: r for r in reemplazos for u in r["urls"]}
        curso = json.loads(src.read_text(encoding="utf-8"))
        dir_img = out.parent / DIR_FIGURAS
        docs: dict[str, fitz.Document] = {}
        hechos: dict[str, dict] = {}          # sha de la propuesta -> archivo nuevo
        n = 0
        try:
            for lec in curso.get("lessons") or []:
                for rec in lec.get("recursos") or []:
                    r = por_url.get(rec.get("url") or "")
                    if rec.get("tipo") != "imagen" or r is None:
                        continue
                    n += 1
                    if o["dry_run"]:
                        continue
                    if r["sha"] not in hechos:
                        for p in r["partes"]:
                            if p["libro"] not in docs:
                                ruta = Path(o["pdf_dir"]) / p["libro"]
                                if not ruta.exists():
                                    raise CommandError(f"No existe {ruta} (usa --pdf-dir)")
                                docs[p["libro"]] = fitz.open(str(ruta))
                        png = render_partes(r["partes"], r.get("huecos"), r["actual"][1], docs)
                        data, ext = codificar(png)
                        h = hashlib.sha1(data).hexdigest()
                        dir_img.mkdir(parents=True, exist_ok=True)
                        archivo = dir_img / f"{h[:16]}.{ext}"
                        archivo.write_bytes(data)
                        from PIL import Image
                        w, hh = Image.open(io.BytesIO(data)).size
                        hechos[r["sha"]] = {"archivo": archivo, "hash": h, "ext": ext, "ancho": w, "alto": hh}
                    nuevo = hechos[r["sha"]]
                    meta = rec.get("meta") or {}
                    meta.update({"url_anterior": rec.pop("url"), "hash": nuevo["hash"], "ext": nuevo["ext"],
                                 "ancho": nuevo["ancho"], "alto": nuevo["alto"],
                                 "reemplazo": {"partes": r["partes"], "propuesta": prop_path.name}})
                    rec["meta"] = meta
                    rec["archivo_local"] = os.path.relpath(nuevo["archivo"], out.parent).replace("\\", "/")
        finally:
            for d in docs.values():
                d.close()
        if o["dry_run"]:
            self.stdout.write(f"[dry-run] {n} recursos se reemplazarían")
            return
        out.write_text(json.dumps(curso, ensure_ascii=False, indent=2), encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(f"{out}: {n} recursos reemplazados ({len(hechos)} imágenes nuevas)"))
