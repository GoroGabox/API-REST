"""Anexo de señales del curso B: nombre fuera de la imagen, una señal por figura y su descripción.

Las figuras del anexo son tarjetas del libro B (señal + nombre impreso abajo). Este comando, sin IA:

- separa las figuras que traen varias tarjetas (PARE + CEDA EL PASO…) en una figura por señal
  (clave ``<clave>-1``, ``-2``…; el marcador se reemplaza en todas las lecciones que la usan);
- recorta cada tarjeta a la señal (sin el nombre ni el marco) y la guarda en ``<out>_senales/``
  (``url`` → ``meta.url_anterior``, como ``rerender_figuras``);
- el pie pasa a ser el nombre de la señal y ``meta.senal`` guarda nombre, entrada del libro y tarjeta;
- reescribe el anexo: cada figura seguida de ``**NOMBRE.** descripción``, con la descripción literal
  del anexo de ``libro_pro.pdf`` (p. 297-335) cuando el nombre calza (``senales.buscar``; alias y
  erratas en ``content_pipeline/senales_revision.json``). Sin descripción en el libro, solo el nombre.

    python manage.py senales_anexo --course out/b_300/b_300_rotulos_r2.json --libro libro.pdf \\
        --libro-pro libro_pro.pdf --out out/senales/b_senales.json

Luego ``senales_fichas`` (señales nuevas del PDF de fichas), ``publish_media`` → ``import_course``.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import urllib.request
from datetime import date
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.processors import senales as S
from content_pipeline.processors.figure_markers import MARKER_RE

from .rerender_figuras import codificar

REVISION = Path(__file__).resolve().parents[3] / "content_pipeline" / "senales_revision.json"
INTRO = ("Cada señal lleva su nombre y, cuando el Libro del Nuevo Conductor Profesional la describe, "
         "su descripción tal como aparece en el libro.")


def cargar_revision(ruta: Path | None = None) -> dict:
    ruta = ruta or REVISION
    rev = json.loads(ruta.read_text(encoding="utf-8")) if ruta.exists() else {}
    return {"alias": rev.get("alias", {}), "nombre": rev.get("nombre", {}), "entrada": rev.get("entrada", {}),
            "pie": rev.get("pie", {}),
            "sin_descripcion": set(rev.get("sin_descripcion", []))}


def entrada_forzada(clave: str, rev: dict, lp: list[dict]) -> dict | None:
    """Entrada del libro fijada a mano para una figura (nombre repetido en el libro)."""
    f = rev["entrada"].get(clave)
    if not f:
        return None
    iguales = [e for e in lp if e["nombre"] == S.nombre_visible(f["nombre"])]
    k = int(f.get("ocurrencia", 1)) - 1
    if not 0 <= k < len(iguales):
        raise CommandError(f"senales_revision: {clave} pide la ocurrencia {k + 1} de «{f['nombre']}» y hay {len(iguales)}")
    return iguales[k]


def abrir_imagen(rec: dict, base: Path):
    from PIL import Image

    if rec.get("archivo_local") and (base / rec["archivo_local"]).exists():
        return Image.open(base / rec["archivo_local"])
    if not rec.get("url"):
        raise CommandError(f"{rec.get('clave')}: sin archivo_local ni url")
    req = urllib.request.Request(rec["url"], headers={"User-Agent": "autotest-pipeline"})
    return Image.open(io.BytesIO(urllib.request.urlopen(req, timeout=60).read()))


def guardar(img, carpeta: Path) -> tuple[Path, dict]:
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    data, ext = codificar(buf.getvalue())
    h = hashlib.sha1(data).hexdigest()
    carpeta.mkdir(parents=True, exist_ok=True)
    archivo = carpeta / f"{h[:16]}.{ext}"
    archivo.write_bytes(data)
    return archivo, {"hash": h, "ext": ext, "ancho": img.width, "alto": img.height}


def linea_senal(nombre: str, entrada: dict | None, sin_desc: bool) -> str:
    texto = (entrada or {}).get("texto", "").strip() if not sin_desc else ""
    return f"**{nombre}.** {texto}".rstrip()


class Command(BaseCommand):
    help = "Anexo de señales de B: separa tarjetas, quita el nombre de la imagen y agrega la descripción del libro."

    def add_arguments(self, parser):
        parser.add_argument("--course", required=True)
        parser.add_argument("--libro", required=True, help="PDF del libro B (texto de las tarjetas).")
        parser.add_argument("--libro-pro", required=True, help="libro_pro.pdf (nombres y descripciones, p. 297-335).")
        parser.add_argument("--out", required=True)
        parser.add_argument("--revision", help=f"Decisiones (def. {REVISION.name}).")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **o):
        import fitz

        src, out = Path(o["course"]), Path(o["out"])
        if not src.exists():
            raise CommandError(f"No existe {src}")
        rev = cargar_revision(Path(o["revision"]) if o.get("revision") else None)
        curso = json.loads(src.read_text(encoding="utf-8"))
        lecciones = curso.get("lessons") or []
        anexos = [l for l in lecciones if l.get("anexo") and "eñal" in (l.get("nombre") or "")]
        if len(anexos) != 1:
            raise CommandError(f"Se esperaba 1 lección anexo de señales; hay {len(anexos)}")
        anexo = anexos[0]
        lp = S.entradas_libro(fitz.open(o["libro_pro"]))
        libro = fitz.open(o["libro"])
        base = src.parent
        carpeta = out.parent / f"{out.stem}_senales"
        por_clave = {r["clave"]: r for r in anexo.get("recursos") or [] if r.get("tipo") == "imagen"}
        orden = [c for c in MARKER_RE.findall(anexo.get("contenido") or "") if c in por_clave]

        nuevos: dict[str, list[dict]] = {}        # clave original -> recursos nuevos
        lineas: list[tuple[str, str]] = []        # (clave nueva, línea de texto)
        sin_libro, con_texto = [], 0
        for clave in orden:
            rec = por_clave[clave]
            meta = rec.get("meta") or {}
            img = abrir_imagen(rec, base)
            tramos = S.separar_tarjetas(img)
            lista = []
            for i, (x0, x1) in enumerate(tramos):
                sub = img.crop((x0, 0, x1, img.height))
                senal, tenia = S.quitar_rotulo(sub)
                impreso = S.texto_tarjeta(libro[meta["pagina"] - 1], meta["bbox"], (x0 / img.width, x1 / img.width)) \
                    if meta.get("bbox") else ""
                nombre = rev["nombre"].get(impreso, impreso) or S.nombre_visible(meta.get("pie") or clave)
                nueva_clave = clave if len(tramos) == 1 else f"{clave}-{i + 1}"
                entrada = entrada_forzada(nueva_clave, rev, lp) or \
                    S.buscar(impreso or nombre, lp, alias=rev["alias"], familia=S.familia_por_color(senal))[0]
                nr = copy.deepcopy(rec)
                nr["clave"] = nueva_clave
                nm = nr.setdefault("meta", {})
                if not o["dry_run"]:
                    archivo, info = guardar(senal, carpeta)
                    nm.update(info)
                    nr["archivo_local"] = os.path.relpath(archivo, out.parent).replace("\\", "/")
                if nr.get("url"):
                    nm["url_anterior"] = nr.pop("url")
                nm["pie_anterior"] = meta.get("pie")
                nm["pie"] = nombre
                nm["alt"] = f"Señal de tránsito {nombre}"
                nm["senal"] = {"nombre": nombre, "impreso": impreso, "tarjeta": clave, "sin_rotulo": tenia,
                               "libro_pro": {"nombre": entrada["nombre"], "pagina": entrada["pagina"]} if entrada else None}
                if len(tramos) > 1:
                    nm["tramo_x"] = [round(x0 / img.width, 4), round(x1 / img.width, 4)]
                nm.pop("rotulos", None)
                nm.pop("base_sin_texto", None)
                lista.append(nr)
                sin_desc = nombre in rev["sin_descripcion"]
                if entrada and entrada.get("texto") and not sin_desc:
                    con_texto += 1
                if not entrada:
                    sin_libro.append(nombre)
                lineas.append((nueva_clave, linea_senal(nombre, entrada, sin_desc)))
            nuevos[clave] = lista

        # recursos y marcadores en todas las lecciones que usan esas figuras
        tocadas = 0
        for lec in lecciones:
            recs = lec.get("recursos") or []
            if not any(r.get("clave") in nuevos for r in recs):
                continue
            tocadas += 1
            nueva_lista = []
            for r in recs:
                if r.get("clave") not in nuevos:
                    nueva_lista.append(r)
                    continue
                for nr in nuevos[r["clave"]]:
                    x = copy.deepcopy(nr)
                    # conserva lo propio de la lección (galería, orden)
                    for k in ("galeria", "en_texto"):
                        if k in (r.get("meta") or {}):
                            x["meta"][k] = r["meta"][k]
                    x["orden"] = r.get("orden", x.get("orden"))
                    nueva_lista.append(x)
            lec["recursos"] = nueva_lista
            if lec is not anexo:
                lec["contenido"] = MARKER_RE.sub(
                    lambda m: "\n\n".join(f"{{{{figura:{n['clave']}}}}}" for n in nuevos[m.group(1)])
                    if m.group(1) in nuevos and len(nuevos[m.group(1)]) > 1 else m.group(0),
                    lec.get("contenido") or "")

        # texto del anexo
        fuente = (anexo.get("contenido") or "").split("## Fuente", 1)
        cola = "## Fuente" + fuente[1] if len(fuente) == 2 else "## Fuente\n"
        cola = cola.rstrip() + f"\nNombres y descripciones: {S.FUENTE_LIBRO_PRO}, páginas {S.PAGINAS_LIBRO_PRO[0]}-{S.PAGINAS_LIBRO_PRO[1]}.\n"
        cuerpo = "\n\n".join(f"{{{{figura:{k}}}}}\n\n{t}" for k, t in lineas)
        anexo["contenido"] = f"# {anexo['nombre']}\n\n## Desarrollo\n\n{INTRO}\n\n{cuerpo}\n\n{cola}"
        if anexo.get("figuras_meta"):
            anexo["figuras_meta"]["usadas"] = [k for k, _ in lineas]
        fuentes = anexo.setdefault("fuentes", [])
        if not any(f.get("fuente_nombre") == S.FUENTE_LIBRO_PRO for f in fuentes):
            fuentes.append({"fuente_nombre": S.FUENTE_LIBRO_PRO, "pagina_inicio": S.PAGINAS_LIBRO_PRO[0],
                            "pagina_fin": S.PAGINAS_LIBRO_PRO[1], "tema_regulatorio": anexo.get("tema_regulatorio", ""),
                            "fragmento_resumen": "Nombres y descripciones de las señales del anexo."})
        curso.setdefault("revision_humana", []).append({
            "fecha": date.today().isoformat(), "comando": "senales_anexo",
            "nota": "Nombre de la señal fuera de la imagen, tarjetas múltiples separadas, descripción de libro_pro.",
            "figuras": len(orden), "senales": len(lineas), "con_descripcion": con_texto, "sin_entrada_libro": sin_libro})

        dobles = {k: [n["clave"] for n in v] for k, v in nuevos.items() if len(v) > 1}
        self.stdout.write(f"figuras {len(orden)} → señales {len(lineas)} (separadas: {dobles})")
        self.stdout.write(f"con descripción del libro: {con_texto}; calzan sin descripción: "
                          f"{len(lineas) - con_texto - len(sin_libro)}; sin entrada en el libro: {len(sin_libro)}")
        self.stdout.write(f"lecciones tocadas: {tocadas}")
        if o["dry_run"]:
            self.stdout.write("[dry-run] no se escribió nada")
            return
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(curso, ensure_ascii=False, indent=2), encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(f"{out} (imágenes en {carpeta})"))
