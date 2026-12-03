"""Señales de un PDF de fichas: dónde mejoran los cursos, agrandadas y aprobadas por una persona.

1. **Procesar** (necesita ComfyUI con RealESRGAN): lee las fichas (imagen + nombre), las cruza por
   nombre con el anexo de B (ya pasado por ``senales_anexo``) y con las figuras de A2–A5 (pie =
   nombre) y propone, por ficha:

   - ``reemplazar``: la figura actual de A2–A5 es más chica que la ficha → la ficha la reemplaza;
   - ``nueva``: la señal no está en ningún curso → se agrega al anexo de B;
   - nada: B ya la tiene (las tarjetas del libro B tienen más resolución que las fichas).

   Cada propuesta se escala con ``mejora_raster.aplanar`` (×2, colores uniformes, sin redibujar) y
   queda en ``<salida>/resultado.json`` + ``aprobacion.html`` (casilla por señal → ``aprobacion.json``).

       python manage.py senales_fichas --pdf <fichas.pdf> --libro-pro libro_pro.pdf \\
           --b out/senales/b_senales.json --cursos out/prof/A2/a2_mej_r2.json … --salida out/senales/fichas

2. **Aplicar** (sin IA): ``--aplicar --aprobacion … --course X --out Y``. En A2–A5 reemplaza las
   figuras aprobadas (por ``meta.hash``; ``url`` → ``meta.url_anterior``, ``meta.reemplazo``) y corrige
   las «Líneas de prohibición de estacionamiento» (``corregir_lineas_estacionar``). En B agrega las
   señales nuevas aprobadas al anexo, con su descripción de libro_pro si la hay.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import html
import io
import json
import os
import re
from datetime import date
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.processors import senales as S
from content_pipeline.processors.figure_markers import MARKER_RE

from .senales_anexo import abrir_imagen, cargar_revision, guardar, linea_senal

DIF_MAX = 0.2               # diferencia visual (0-1) sobre la que la señal parece otra: no se marca
SSIM_MIN = 0.85
TITULO_NUEVAS = "### Otras señales"
NOTA_NUEVAS = ("Imágenes de «Otras señales»: fichas de señales de tránsito en PDF, "
               "ampliadas con colores uniformes (sin redibujar).")
# «Líneas de prohibición de estacionamiento» (A2–A5): la figura del Word trae las dos calles y un trozo
# del texto («Suelen emplearse junto con esta señal…») pero no la señal; va tras «Estas líneas son…»
LINEAS_CLAVE = "F-d327b48a4b"
LINEAS_BORRAR = (0.6, 0.0, 1.0, 0.27)       # caja (fracción) del texto que se borra de la figura
SENAL_E_CLAVE = "F-ba458c8634"              # PROHIBIDO ESTACIONAR (lección «Las señales verticales»)


def huella(img, n: int = 40):
    import numpy as np

    from content_pipeline.media.mejora_raster import _plano

    a = np.asarray(_plano(img).convert("L")).astype(int)
    ys, xs = np.where(a < 235)
    im = _plano(img)
    if len(xs):
        im = im.crop((xs.min(), ys.min(), xs.max() + 1, ys.max() + 1))
    return np.asarray(im.resize((n, n)).convert("RGB")).astype(float)


def diferencia(a, b) -> float:
    import numpy as np

    return float(np.abs(huella(a) - huella(b)).mean() / 255)


def data_uri(img, lado: int = 180) -> str:
    im = img.copy()
    im.thumbnail((lado, lado))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def corregir_lineas_estacionar(lec: dict, recursos_curso: dict, base: Path, carpeta: Path, out_dir: Path) -> bool:
    """Saca el texto de la figura de las líneas amarillas, la pone tras la descripción de las líneas
    e inserta la señal PROHIBIDO ESTACIONAR tras «Suelen emplearse junto con esta señal vertical.».
    Idempotente (si la señal ya está en la lección no hace nada)."""
    from PIL import Image

    txt = lec.get("contenido") or ""
    marcador = f"{{{{figura:{LINEAS_CLAVE}}}}}"
    frase = "Suelen emplearse junto con esta señal vertical."
    if marcador not in txt or frase not in txt or f"{{{{figura:{SENAL_E_CLAVE}}}}}" in txt:
        return False
    senal = recursos_curso.get(SENAL_E_CLAVE)
    rec = next(r for r in lec["recursos"] if r.get("clave") == LINEAS_CLAVE)
    if senal is None:
        raise CommandError(f"El curso no tiene la figura {SENAL_E_CLAVE} (PROHIBIDO ESTACIONAR)")
    # 1) figura sin el texto
    img = abrir_imagen(rec, base).convert("RGB")
    W, H = img.size
    x0, y0, x1, y1 = LINEAS_BORRAR
    blanco = Image.new("RGB", (round((x1 - x0) * W), round((y1 - y0) * H)), "white")
    img.paste(blanco, (round(x0 * W), round(y0 * H)))
    img = S._recortar_blanco(img, margen=0.02)
    archivo, info = guardar(img, carpeta)
    meta = rec.setdefault("meta", {})
    meta.update(info)
    if rec.get("url"):
        meta["url_anterior"] = rec.pop("url")
    meta["texto_borrado"] = list(LINEAS_BORRAR)
    rec["archivo_local"] = os.path.relpath(archivo, out_dir).replace("\\", "/")
    # 2) marcadores: las calles tras la descripción de las líneas; la señal tras «Suelen emplearse…»
    txt = txt.replace(marcador + "\n\n", "", 1).replace(marcador, "", 1)
    ancla = "Estas líneas son continuas, de color amarillo y se ubican junto al borde de la calzada o en la solera cuando ésta existe."
    if ancla in txt:
        txt = txt.replace(ancla, ancla + "\n\n" + marcador, 1)
    else:
        txt = txt.replace(frase, marcador + "\n\n" + frase, 1)
    txt = txt.replace(frase, frase + f"\n\n{{{{figura:{SENAL_E_CLAVE}}}}}", 1)
    lec["contenido"] = txt
    copia = copy.deepcopy(senal)
    copia["orden"] = max((r.get("orden") or 0) for r in lec["recursos"]) + 1
    copia.setdefault("meta", {}).pop("galeria", None)
    lec["recursos"].append(copia)
    return True


class Command(BaseCommand):
    help = "Propone y aplica señales de un PDF de fichas (reemplazos en A2–A5, nuevas en B)."

    def add_arguments(self, parser):
        parser.add_argument("--pdf", help="PDF de fichas de señales.")
        parser.add_argument("--libro-pro", help="libro_pro.pdf (descripciones).")
        parser.add_argument("--b", help="JSON del curso B tras senales_anexo.")
        parser.add_argument("--cursos", nargs="*", default=[], help="JSON de A2–A5 (figuras con pie = nombre).")
        parser.add_argument("--salida", required=True)
        parser.add_argument("--revision")
        parser.add_argument("--aplicar", action="store_true")
        parser.add_argument("--aprobacion")
        parser.add_argument("--course")
        parser.add_argument("--out")

    def handle(self, *args, **o):
        salida = Path(o["salida"])
        rev = cargar_revision(Path(o["revision"]) if o.get("revision") else None)
        if o["aplicar"]:
            return self._aplicar(salida, rev, o)
        return self._procesar(salida, rev, o)

    # ------------------------------------------------------------------
    def _procesar(self, salida: Path, rev: dict, o):
        import fitz
        from PIL import Image

        from content_pipeline.media import comfyui
        from content_pipeline.media import mejora_raster as M

        for k in ("pdf", "libro_pro", "b"):
            if not o.get(k):
                raise CommandError(f"Falta --{k.replace('_', '-')}")
        if not comfyui.disponible():
            raise CommandError(f"ComfyUI no responde en {comfyui.API}: iniciarlo antes (run_nvidia_gpu.bat).")
        fichas = S.catalogo_fichas(fitz.open(o["pdf"]))
        lp = S.entradas_libro(fitz.open(o["libro_pro"]))
        b = json.loads(Path(o["b"]).read_text(encoding="utf-8"))
        en_b, huellas_b = [], {}
        for l in b["lessons"]:
            for r in l.get("recursos") or []:
                s = (r.get("meta") or {}).get("senal")
                if s and r["clave"] not in huellas_b:
                    img_b = abrir_imagen(r, Path(o["b"]).parent)
                    en_b.append({"nombre": s["nombre"], "rec": r, "img": img_b})
                    huellas_b[r["clave"]] = (s["nombre"], huella(img_b))
        figs = {}                                      # hash -> {nombre, rec, base, cursos}
        for ruta in o["cursos"]:
            c = json.loads(Path(ruta).read_text(encoding="utf-8"))
            cod = (c.get("manifest") or {}).get("curso", {}).get("codigo") or Path(ruta).stem
            for l in c["lessons"]:
                for r in l.get("recursos") or []:
                    m = r.get("meta") or {}
                    if r.get("tipo") != "imagen" or not m.get("hash") or not m.get("pie"):
                        continue
                    f = figs.setdefault(m["hash"], {"nombre": m["pie"], "rec": r, "base": Path(ruta).parent, "cursos": set()})
                    f["cursos"].add(cod)
        cand_a = [{"nombre": f["nombre"], "hash": h} for h, f in figs.items() if len(f["nombre"]) < 90]

        salida.mkdir(parents=True, exist_ok=True)
        (salida / "img").mkdir(exist_ok=True)
        res_path = salida / "resultado.json"
        items = []
        objetivos_tomados: set[str] = set()       # una figura actual, un solo reemplazo
        for f in fichas:
            nombre = S.nombre_visible(rev["nombre"].get(S.nombre_visible(f["nombre"]), f["nombre"]))
            ficha = Image.open(io.BytesIO(f["png"]))
            # señales de B con ese nombre (puede haber varias: PROHIBIDO ESTACIONAR con y sin EXCEPTO)
            de_b = [x for x in en_b if S.buscar(nombre, [x], alias=rev["alias"])[0]]
            entrada = S.buscar(nombre, lp, alias=rev["alias"], familia=S.familia_por_color(ficha))[0]
            iguales = [c for c in cand_a if S.buscar(nombre, [c], alias=rev["alias"])[0]]
            sha = hashlib.sha1(f["png"]).hexdigest()
            it = {"id": sha[:16], "nombre": nombre, "nombre_ficha": f["nombre"], "seccion": f["seccion"],
                  "pagina": f["pagina"], "ancho": f["ancho"], "alto": f["alto"],
                  "libro_pro": {"nombre": entrada["nombre"], "pagina": entrada["pagina"], "texto": entrada["texto"]} if entrada else None,
                  "objetivos": [], "accion": None, "avisos": []}
            for c in iguales:
                fig = figs[c["hash"]]
                m = fig["rec"].get("meta") or {}
                lado = max(m.get("ancho") or 0, m.get("alto") or 0)
                actual = abrir_imagen(fig["rec"], fig["base"])
                # fuente: la más parecida a la actual entre las tarjetas de B y la ficha (misma señal a la
                # vista, no solo el mismo nombre), y solo si tiene más resolución
                if c["hash"] in objetivos_tomados:
                    continue
                fuentes = [(x["rec"]["clave"], x["img"]) for x in de_b] + [("ficha", ficha)]
                cands = []
                for k, im in fuentes:
                    d = diferencia(im, actual)
                    if diferencia(im.transpose(Image.FLIP_LEFT_RIGHT), actual) < d * 0.7:
                        it["avisos"].append(f"{k}: parece reflejada respecto de la actual (descartada)")
                        continue
                    cands.append((d, k, im))
                cands.sort(key=lambda t: t[0])
                d, k, im = next(((d, k, im) for d, k, im in cands if max(im.size) > (lado or 0) * 1.1), (None, None, None))
                if k is None:
                    continue                                # la actual ya tiene igual o más resolución
                if d > DIF_MAX:
                    it["avisos"].append(f"sin fuente parecida a la actual «{fig['nombre']}» (mejor: {d:.2f})")
                    continue
                it["objetivos"].append({"hash": c["hash"], "pie": fig["nombre"], "lado": lado, "dif": round(d, 3),
                                        "cursos": sorted(fig["cursos"]), "url": fig["rec"].get("url"), "fuente": k})
                objetivos_tomados.add(c["hash"])
                if k != "ficha":
                    im.convert("RGB").save(salida / "img" / f"b_{k}.png")
            if it["objetivos"]:
                it["accion"] = "reemplazar"
            elif not iguales and not de_b:
                it["accion"] = "nueva"
                # ¿B ya la tiene con otro nombre? (misma señal a la vista)
                import numpy as np

                hf = huella(ficha)
                nom_b, d = min(((n, float(np.abs(hf - h).mean() / 255)) for n, h in huellas_b.values()), key=lambda t: t[1])
                if d < DIF_MAX * 0.6:
                    it["avisos"].append(f"parecida a «{nom_b}» del anexo de B ({d:.2f})")
            else:
                continue                                    # A2–A5 ya la tienen en mayor tamaño
            png = salida / "img" / f"{it['id']}.png"
            Image.open(io.BytesIO(f["png"])).save(salida / "img" / f"{it['id']}_ficha.png")
            if it["accion"] == "nueva" or any(ob["fuente"] == "ficha" for ob in it["objetivos"]):
                if not png.exists():                        # re-correr no vuelve a escalar
                    M._plano(M.aplanar(ficha, comfyui.escalar)).save(png)
                it["ssim"] = round(M.ssim_contra_original(Image.open(png), ficha), 3)
                if it["ssim"] < SSIM_MIN:
                    it["avisos"].append(f"SSIM {it['ssim']}")
                it["archivo"] = png.name
            items.append(it)
            self.stdout.write(f"{it['accion']:10} {nombre} ({len(it['objetivos'])} objetivo(s)) {'; '.join(it['avisos'])}")
        res_path.write_text(json.dumps({"pdf": Path(o["pdf"]).name, "fecha": date.today().isoformat(), "items": items},
                                       ensure_ascii=False, indent=1), encoding="utf-8")
        self._hoja(items, salida)
        n = {a: sum(1 for x in items if x["accion"] == a) for a in ("reemplazar", "nueva")}
        self.stdout.write(self.style.SUCCESS(f"{salida / 'aprobacion.html'}: {n}"))

    def _hoja(self, items, salida: Path):
        from PIL import Image

        filas = []
        for it in items:
            ficha = Image.open(salida / "img" / f"{it['id']}_ficha.png")
            actuales, nuevas_img = "", ""
            for ob in it["objetivos"]:
                actuales += (f"<figure><img src='{html.escape(ob['url'] or '')}'><figcaption>{html.escape(ob['pie'])} · "
                             f"{ob['lado']} px · {', '.join(ob['cursos'])}</figcaption></figure>")
                im = Image.open(salida / "img" / (it["archivo"] if ob["fuente"] == "ficha" else f"b_{ob['fuente']}.png"))
                origen = "ficha ampliada" if ob["fuente"] == "ficha" else f"tarjeta del libro B ({ob['fuente']})"
                nuevas_img += (f"<figure><img src='{data_uri(im, 400)}' class=g><figcaption>{origen} · "
                               f"{im.width}×{im.height} · dif {ob['dif']}</figcaption></figure>")
            if it["accion"] == "nueva":
                im = Image.open(salida / "img" / it["archivo"])
                nuevas_img = f"<img src='{data_uri(im, 400)}' class=g><div class=m>ficha ampliada {im.width}×{im.height}</div>"
            marcada = "checked" if not it["avisos"] else ""
            desc = it["libro_pro"]["texto"] if it["libro_pro"] else ""
            filas.append(
                f"<tr><td><label><input type=checkbox data-id='{it['id']}' {marcada}> aprobar</label><br><b>{html.escape(it['nombre'])}</b>"
                f"<br><span class=m>{it['accion']} · ficha p{it['pagina']} · {it['ancho']}×{it['alto']} px</span>"
                f"<p class=d>{html.escape(desc) or '<i>sin descripción en libro_pro</i>'}</p>"
                f"<p class=a>{'<br>'.join(html.escape(a) for a in it['avisos'])}</p></td>"
                f"<td>{actuales or '<span class=m>— (señal nueva, irá al anexo de B)</span>'}</td>"
                f"<td><img src='{data_uri(ficha, 200)}'><div class=m>ficha</div></td>"
                f"<td>{nuevas_img}</td></tr>")
        doc = f"""<!DOCTYPE html><meta charset=utf-8><title>Señales de las fichas: aprobación</title>
<style>body{{font:14px system-ui;margin:20px}}table{{border-collapse:collapse}}td{{border:1px solid #ddd;padding:8px;vertical-align:top}}
img{{max-width:200px;max-height:200px;background:#fff}}img.g{{max-width:320px;max-height:320px}}figure{{margin:0 0 6px}}
.m{{color:#666;font-size:12px}}.a{{color:#b00}}.d{{max-width:340px;font-size:13px}}#b{{position:sticky;top:0;background:#fff;padding:8px 0}}</style>
<h1>Señales de las fichas ({len(items)})</h1>
<p>«reemplazar»: la imagen de la última columna (tarjeta del libro B o ficha ampliada, la más parecida) sustituye a la
figura actual de A2–A5 (columna 2). «nueva»: se agrega al anexo de B.
Marcadas por defecto las que no tienen avisos.</p>
<div id=b><button onclick="exportar()">Exportar aprobacion.json</button> <span id=c></span></div>
<table>{''.join(filas)}</table>
<script>
function exportar(){{const ids=[...document.querySelectorAll('input[data-id]')].filter(x=>x.checked).map(x=>x.dataset.id);
const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify({{aprobadas:ids}},null,1)],{{type:'application/json'}}));
a.download='aprobacion.json';a.click();}}
function contar(){{document.getElementById('c').textContent=document.querySelectorAll('input[data-id]:checked').length+' aprobadas';}}
document.addEventListener('change',contar);contar();
</script>"""
        (salida / "aprobacion.html").write_text(doc, encoding="utf-8")

    # ------------------------------------------------------------------
    def _aplicar(self, salida: Path, rev: dict, o):
        from PIL import Image

        for k in ("course", "out"):
            if not o.get(k):
                raise CommandError(f"Falta --{k}")
        src, out = Path(o["course"]), Path(o["out"])
        res = json.loads((salida / "resultado.json").read_text(encoding="utf-8"))
        aprobadas = set(json.loads(Path(o["aprobacion"]).read_text(encoding="utf-8"))["aprobadas"]) if o.get("aprobacion") else set()
        items = [x for x in res["items"] if x["id"] in aprobadas]
        curso = json.loads(src.read_text(encoding="utf-8"))
        carpeta = out.parent / f"{out.stem}_senales"
        hechos = {}

        def archivo_de(nombre_png):
            if nombre_png not in hechos:
                hechos[nombre_png] = guardar(Image.open(salida / "img" / nombre_png).convert("RGB"), carpeta)
            return hechos[nombre_png]

        por_hash = {ob["hash"]: (it, ob) for it in items if it["accion"] == "reemplazar" for ob in it["objetivos"]}
        reemplazos = 0
        for lec in curso.get("lessons") or []:
            for r in lec.get("recursos") or []:
                m = r.get("meta") or {}
                it, ob = por_hash.get(m.get("hash"), (None, None))
                if r.get("tipo") != "imagen" or it is None:
                    continue
                archivo, info = archivo_de(it["archivo"] if ob["fuente"] == "ficha" else f"b_{ob['fuente']}.png")
                if r.get("url"):
                    m["url_anterior"] = r.pop("url")
                m.update(info)
                m["reemplazo"] = ({"fichas": res["pdf"], "pagina": it["pagina"], "nombre": it["nombre_ficha"]}
                                  if ob["fuente"] == "ficha" else {"anexo_b": ob["fuente"]})
                r["meta"] = m
                r["archivo_local"] = os.path.relpath(archivo, out.parent).replace("\\", "/")
                reemplazos += 1

        # señales nuevas → anexo de B
        anexo = next((l for l in curso.get("lessons") or [] if l.get("anexo") and "eñal" in (l.get("nombre") or "")), None)
        nuevas = [it for it in items if it["accion"] == "nueva"]
        agregadas = 0
        if anexo is not None and nuevas and TITULO_NUEVAS not in (anexo.get("contenido") or ""):
            bloques = []
            orden = max((r.get("orden") or 0) for r in anexo.get("recursos") or [{"orden": 0}])
            for it in nuevas:
                archivo, info = archivo_de(it["archivo"])
                clave = f"S-{it['id'][:10]}"
                orden += 1
                anexo["recursos"].append({
                    "tipo": "imagen", "rol": "figura", "clave": clave, "orden": orden, "titulo": "",
                    "archivo_local": os.path.relpath(archivo, out.parent).replace("\\", "/"),
                    "meta": {**info, "pie": it["nombre"], "alt": f"Señal de tránsito {it['nombre']}", "origen": "fichas",
                             "reemplazo": {"fichas": res["pdf"], "pagina": it["pagina"], "nombre": it["nombre_ficha"]},
                             "senal": {"nombre": it["nombre"], "libro_pro": {k: it["libro_pro"][k] for k in ("nombre", "pagina")} if it["libro_pro"] else None}}})
                entrada = {"texto": it["libro_pro"]["texto"]} if it["libro_pro"] else None
                bloques.append(f"{{{{figura:{clave}}}}}\n\n{linea_senal(it['nombre'], entrada, it['nombre'] in rev['sin_descripcion'])}")
                if anexo.get("figuras_meta"):
                    anexo["figuras_meta"].setdefault("usadas", []).append(clave)
                agregadas += 1
            cuerpo, _, cola = anexo["contenido"].partition("## Fuente")
            anexo["contenido"] = (cuerpo.rstrip() + f"\n\n{TITULO_NUEVAS}\n\n" + "\n\n".join(bloques)
                                  + "\n\n## Fuente" + cola.rstrip() + f"\n{NOTA_NUEVAS}\n")

        # pies corregidos a mano (la imagen trae más señales de las que el pie nombra)
        pies = 0
        for lec in curso.get("lessons") or []:
            for r in lec.get("recursos") or []:
                nuevo = rev["pie"].get(r.get("clave"))
                m = r.get("meta") or {}
                if r.get("tipo") == "imagen" and nuevo and m.get("pie") != nuevo:
                    m["pie_anterior"], m["pie"], m["alt"] = m.get("pie"), nuevo, nuevo
                    m["pie_revisado"] = True
                    r["meta"] = m
                    pies += 1

        # líneas de prohibición de estacionamiento (A2–A5)
        recursos_curso = {r["clave"]: r for l in curso.get("lessons") or [] for r in l.get("recursos") or []}
        lineas = sum(corregir_lineas_estacionar(l, recursos_curso, src.parent, carpeta, out.parent)
                     for l in curso.get("lessons") or [] if LINEAS_CLAVE in (l.get("contenido") or ""))

        curso.setdefault("revision_humana", []).append({
            "fecha": date.today().isoformat(), "comando": "senales_fichas",
            "nota": f"Fichas aprobadas de {res['pdf']}", "reemplazos": reemplazos, "nuevas": agregadas,
            "lineas_estacionar": lineas, "pies": pies})
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(curso, ensure_ascii=False, indent=2), encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(
            f"{out}: {reemplazos} figuras reemplazadas, {agregadas} señales nuevas, líneas amarillas corregidas: {lineas}, pies corregidos: {pies}"))
