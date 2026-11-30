"""Vuelve a renderizar desde el PDF, a más resolución, las figuras ya publicadas de un curso.

Las figuras de ``plan_course``/``extract_images`` se recortan a 170 dpi, pero los libros
CONASET traen las imágenes embebidas a ~300 dpi. Este comando re-extrae el libro a la
resolución original (170 dpi), empareja cada recurso por ``meta.hash`` (el sha1 del PNG
publicado), y renderiza el mismo recorte a ``--dpi``. Sin IA: el contenido es el mismo.

    python manage.py rerender_figuras --course out/b_pub_v5.json --contenido libro.pdf \\
        --out out/b_300/b_300.json [--dpi 300] [--limit 20]

Cada recurso re-renderizado queda con ``archivo_local`` nuevo y sin ``url`` (``meta.url_anterior``
guarda la publicada, para volver atrás); ``meta`` suma ``dpi``, ``bbox``, ``hash_origen``.
Luego: ``publish_media --file <out> --out <pub> --storage s3`` → ``import_course``.

Con ``--rotulos [--min-px 9]`` opera sobre un JSON **ya re-renderizado** (con ``meta.bbox``,
``meta.pagina`` y ``meta.dpi``): a las figuras cuyo texto quedaría bajo ``--min-px`` con la
figura a 360 px de ancho les agrega la capa de rótulos (``meta.rotulos``, validada con
``figura_rotulos.validar``) y la imagen sin texto (``archivo_base_sin_texto``, mismo tamaño
que ``archivo_local``). Nunca en señales (pie «Señal…» o lección ``anexo``): su texto es parte
de la señal.

Antes de armar la capa, cada texto del recorte se clasifica (``images.clasificar_textos``):
solo los **rótulos** van a la capa; las **cifras** (escalas, medidas, letras sueltas) quedan en
la imagen; el **título** de la infografía y la **prosa** del cuadro de texto del libro se dejan
fuera recortando la figura al dibujo (``images.zona_grafica``; queda ``meta.bbox_original``) y
se guardan en ``meta.texto_libro`` (registro, para decidir si la lección los necesita). Una figura
sin rótulos chicos queda sin capa. Las decisiones humanas van en ``--revision``
(``content_pipeline/figuras_revision.json``, por clave de la figura): ``clases`` (forzar la clase
de un texto por su inicio), ``recorte`` (``"completo"`` o ``[x0, y0, x1, y1]`` en puntos del PDF)
y ``sin_capa``.

    python manage.py rerender_figuras --rotulos --course out/b_300/b_300.json --contenido libro.pdf \
        --out out/b_300/b_300_rotulos.json
"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.media.images import (_DPI, ampliar_por_texto_cortado, clasificar_textos,
                                           extract_pdf_figures, render_sin_texto, rotulos_pdf, zona_grafica)
from content_pipeline.processors import figura_rotulos

WEBP_SI_AHORRA = 0.7       # WebP sin pérdida solo si pesa ≤ 70 % del PNG
ANCHO_CELULAR = 360        # ancho de la figura en un celular (px)
REVISION = Path(__file__).resolve().parents[3] / "content_pipeline" / "figuras_revision.json"


def es_senal(recurso: dict, leccion: dict) -> bool:
    """Las señales conservan su texto (es parte de la señal): pie «Señal…» o lección anexo."""
    pie = ((recurso.get("meta") or {}).get("pie") or "").strip().lower()
    return bool(leccion.get("anexo")) or pie.startswith(("señal", "senal"))


def codificar(png: bytes) -> tuple[bytes, str]:
    """PNG o WebP sin pérdida (el más liviano, con margen a favor del PNG)."""
    from PIL import Image

    buf = io.BytesIO()
    Image.open(io.BytesIO(png)).save(buf, "WEBP", lossless=True, method=6)
    webp = buf.getvalue()
    return (webp, "webp") if len(webp) <= len(png) * WEBP_SI_AHORRA else (png, "png")


class Command(BaseCommand):
    help = "Re-renderiza a más dpi las figuras publicadas de un curso, desde su PDF (sin IA)."

    def add_arguments(self, parser):
        parser.add_argument("--course", required=True, help="JSON del curso publicado (con meta.hash por figura).")
        parser.add_argument("--contenido", required=True, help="PDF del que salieron las figuras.")
        parser.add_argument("--out", required=True, help="JSON de salida; las imágenes van a <out>_figuras/.")
        parser.add_argument("--dpi", type=int, default=300)
        parser.add_argument("--origen-dpi", type=int, default=_DPI, help="dpi con que se publicaron (def. 170).")
        parser.add_argument("--limit", type=int, help="Máximo de figuras (pruebas).")
        parser.add_argument("--rotulos", action="store_true",
                            help="Agrega la capa de rótulos a un JSON ya re-renderizado (ver docstring).")
        parser.add_argument("--min-px", type=float, default=9.0,
                            help="Con --rotulos: solo figuras con algún rótulo bajo esto a 360 px (def. 9).")
        parser.add_argument("--revision", default=str(REVISION),
                            help="Con --rotulos: decisiones humanas por figura (def. content_pipeline/figuras_revision.json).")

    def handle(self, *args, **o):
        if o["rotulos"]:
            return self._rotulos(o)
        import fitz

        src, pdf_path, out = Path(o["course"]), Path(o["contenido"]), Path(o["out"])
        for p in (src, pdf_path):
            if not p.exists():
                raise CommandError(f"No existe {p}")
        curso = json.loads(src.read_text(encoding="utf-8"))
        dir_img = out.with_name(out.stem + "_figuras")
        dir_img.mkdir(parents=True, exist_ok=True)

        self.stdout.write(f"Extrayendo {pdf_path.name} a {o['origen_dpi']} dpi para emparejar…")
        figs, _ = extract_pdf_figures(pdf_path, dpi=o["origen_dpi"])
        por_hash = {f.hash: f for f in figs}

        hechas = sin_match = 0
        kb_antes = kb_despues = 0.0
        cache: dict[str, dict] = {}            # misma figura en varias lecciones: un solo render
        with fitz.open(str(pdf_path)) as doc:
            for lec in curso.get("lessons") or []:
                for r in lec.get("recursos") or []:
                    meta = r.get("meta") or {}
                    if r.get("tipo") != "imagen" or meta.get("origen") != "pdf" or not meta.get("hash"):
                        continue
                    if o["limit"] is not None and hechas >= o["limit"] and meta["hash"] not in cache:
                        continue
                    f = por_hash.get(meta.get("hash_origen") or meta["hash"])
                    if f is None:
                        sin_match += 1
                        continue
                    if f.hash not in cache:
                        pix = doc[f.pagina - 1].get_pixmap(clip=fitz.Rect(f.bbox), dpi=o["dpi"])
                        data, ext = codificar(pix.tobytes("png"))
                        h = hashlib.sha1(data).hexdigest()
                        archivo = dir_img / f"{h[:16]}.{ext}"
                        archivo.write_bytes(data)
                        cache[f.hash] = {"archivo": archivo, "hash": h, "ext": ext, "ancho": pix.width,
                                         "alto": pix.height, "kb": len(data) / 1024, "kb_antes": len(f.data) / 1024}
                        hechas += 1
                        kb_antes += len(f.data) / 1024
                        kb_despues += len(data) / 1024
                    c = cache[f.hash]
                    meta.update({"hash_origen": f.hash, "hash": c["hash"], "ext": c["ext"], "ancho": c["ancho"],
                                 "alto": c["alto"], "dpi": o["dpi"], "pagina": f.pagina,
                                 "bbox": [round(v, 1) for v in f.bbox]})
                    if r.get("url"):
                        meta["url_anterior"] = r.pop("url")
                    r["meta"] = meta
                    r["archivo_local"] = str(c["archivo"].relative_to(out.parent)).replace("\\", "/")

        out.write_text(json.dumps(curso, ensure_ascii=False, indent=2), encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(
            f"{out}: {hechas} figuras a {o['dpi']} dpi ({kb_antes / 1024:.1f} MB -> {kb_despues / 1024:.1f} MB); "
            f"{sin_match} sin pareja en el PDF"))

    def _rotulos(self, o):
        import fitz

        src, pdf_path, out = Path(o["course"]), Path(o["contenido"]), Path(o["out"])
        for p in (src, pdf_path):
            if not p.exists():
                raise CommandError(f"No existe {p}")
        curso = json.loads(src.read_text(encoding="utf-8"))
        dir_img = out.with_name(out.stem + "_figuras")

        # Una figura puede estar en varias lecciones: si alguna es señal, no se toca en ninguna.
        candidatas: dict[str, list[tuple[dict, dict]]] = {}
        senales: set[str] = set()
        for lec in curso.get("lessons") or []:
            for r in lec.get("recursos") or []:
                meta = r.get("meta") or {}
                if r.get("tipo") != "imagen" or not meta.get("bbox") or not meta.get("pagina"):
                    continue
                if es_senal(r, lec):
                    senales.add(meta["hash"])
                candidatas.setdefault(meta["hash"], []).append((lec, r))
        if not candidatas:
            raise CommandError("El JSON no trae figuras con meta.bbox/meta.pagina: correr antes rerender_figuras.")

        revision = {}
        if o.get("revision") and Path(o["revision"]).exists():
            revision = {k: v for k, v in json.loads(Path(o["revision"]).read_text(encoding="utf-8")).items()
                        if not k.startswith("_")}

        hechas = sin_texto = legibles = invalidas = ampliadas = recortadas = sin_capa = 0
        omitidas_senal = len(senales)
        with fitz.open(str(pdf_path)) as doc:
            for h, usos in candidatas.items():
                if h in senales:
                    continue
                if o["limit"] is not None and hechas + sin_capa >= o["limit"]:
                    break
                meta = usos[0][1]["meta"]
                page = doc[meta["pagina"] - 1]
                bbox = ampliar_por_texto_cortado(page, meta["bbox"])
                todos = rotulos_pdf(page, bbox)
                if not todos:
                    sin_texto += 1
                    continue
                if min(x["size"] for x in todos) * ANCHO_CELULAR >= o["min_px"]:
                    legibles += 1
                    continue
                rev = next((revision[r.get("clave")] for _l, r in usos if r.get("clave") in revision), {})
                forzar, pie = rev.get("clases"), meta.get("pie") or ""
                grupos = clasificar_textos(page, bbox, pie, forzar)
                texto_libro = [{"clase": g["clase"], "t": g["t"]} for g in grupos if g["clase"] in ("prosa", "titulo")]
                if isinstance(rev.get("recorte"), list):
                    zona = fitz.Rect(rev["recorte"])
                elif rev.get("recorte") == "completo":
                    zona = None
                else:
                    zona = zona_grafica(page, bbox, grupos)
                # Líneas del libro que no van en la figura: se borran del render (las que rodean el dibujo).
                quitar = [ln for g in grupos if g["clase"] in ("prosa", "titulo") for ln in g["lineas"]]
                if zona is not None:
                    bbox = zona
                    excluidas = {ln["t"] for ln in quitar}
                    grupos = clasificar_textos(page, bbox, pie, forzar)
                    for g in grupos:
                        if any(ln["t"] in excluidas for ln in g["lineas"]):
                            g["clase"] = "prosa"
                    quitar = [ln for ln in quitar if ln["rect"].intersects(bbox)]
                    recortadas += 1
                else:
                    quitar = []
                lineas_capa = [ln for g in grupos if g["clase"] == "rotulo" for ln in g["lineas"]]
                rot = [] if rev.get("sin_capa") else rotulos_pdf(page, bbox, lineas_capa)
                if rot and min(x["size"] for x in rot) * ANCHO_CELULAR >= o["min_px"]:
                    rot = []                                   # los rótulos que quedan ya se leen
                if rot:
                    err = figura_rotulos.validar(rot)
                    if err:
                        invalidas += 1
                        self.stderr.write(f"  {h[:10]} p.{meta['pagina']}: capa inválida ({err[0]}); se omite")
                        continue
                dpi = meta.get("dpi") or o["dpi"]
                dir_img.mkdir(parents=True, exist_ok=True)
                nueva_fig = None
                if bbox != fitz.Rect(meta["bbox"]):
                    # Recorte ampliado (no cortar rótulos) o reducido al dibujo: otra figura con texto.
                    full = (render_sin_texto(doc, meta["pagina"], bbox, dpi, quitar) if quitar
                            else page.get_pixmap(clip=bbox, dpi=dpi))
                    dfig, efig = codificar(full.tobytes("png"))
                    hfig = hashlib.sha1(dfig).hexdigest()
                    afig = dir_img / f"{hfig[:16]}.{efig}"
                    afig.write_bytes(dfig)
                    nueva_fig = {"archivo": str(afig.relative_to(out.parent)).replace("\\", "/"), "hash": hfig,
                                 "ext": efig, "ancho": full.width, "alto": full.height,
                                 "bbox": [round(v, 1) for v in bbox], "bbox_original": meta["bbox"]}
                    if zona is None:
                        ampliadas += 1
                rel = None
                if rot:
                    pix = render_sin_texto(doc, meta["pagina"], bbox, dpi, lineas_capa + quitar)
                    ancho_ref = nueva_fig["ancho"] if nueva_fig else meta.get("ancho")
                    alto_ref = nueva_fig["alto"] if nueva_fig else meta.get("alto")
                    if ancho_ref and (pix.width, pix.height) != (ancho_ref, alto_ref):
                        raise CommandError(f"{h[:10]}: la base sin texto mide {pix.width}x{pix.height}, "
                                           f"la figura {ancho_ref}x{alto_ref}")
                    data, ext = codificar(pix.tobytes("png"))
                    archivo = dir_img / f"{hashlib.sha1(data).hexdigest()[:16]}.{ext}"
                    archivo.write_bytes(data)
                    rel = str(archivo.relative_to(out.parent)).replace("\\", "/")
                for _lec, r in usos:
                    if nueva_fig:
                        r["meta"].update({k: nueva_fig[k] for k in ("hash", "ext", "ancho", "alto", "bbox",
                                                                    "bbox_original")})
                        r["archivo_local"] = nueva_fig["archivo"]
                        r.pop("url", None)
                    elif r.get("archivo_local") and out.parent.resolve() != src.parent.resolve():
                        # rutas relativas al JSON de salida
                        r["archivo_local"] = str(Path(src.parent / r["archivo_local"]).resolve()
                                                 .relative_to(out.parent.resolve())).replace("\\", "/")
                    if texto_libro:
                        r["meta"]["texto_libro"] = texto_libro
                    if rot:
                        r["meta"]["rotulos"] = rot
                        r["meta"]["rotulos_origen"] = "pdf"
                        r["archivo_base_sin_texto"] = rel
                    else:
                        for k in ("rotulos", "rotulos_origen", "base_sin_texto"):
                            r["meta"].pop(k, None)
                        r.pop("archivo_base_sin_texto", None)
                if rot:
                    hechas += 1
                else:
                    sin_capa += 1

        out.write_text(json.dumps(curso, ensure_ascii=False, indent=2), encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(
            f"{out}: {hechas} figuras con capa de rótulos (< {o['min_px']:g} px a {ANCHO_CELULAR} px); "
            f"{legibles} legibles, {sin_texto} sin texto, {omitidas_senal} señales omitidas, {invalidas} inválidas; "
            f"{ampliadas} con el recorte ampliado para no cortar rótulos; {recortadas} recortadas al dibujo "
            f"(sin la prosa o el título del libro); {sin_capa} sin capa (solo cifras, prosa o rótulos legibles)"))
