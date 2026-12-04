"""Reemplaza las láminas dibujadas con IA (cursos HTML: C, D) por figuras de los libros CONASET.

1. **Proponer** (sin IA): ``--proponer --course out/c/c_rerender_r2.json --course out/d/… --libro
   "libro_c.pdf=Libro del Nuevo Conductor Motociclistas (CONASET)" --libro … --salida out/cd/reemplazo``.
   Extrae las figuras de cada libro (``images.extract_pdf_figures``, con caché en ``<salida>/libros/``)
   y, por cada lámina (recurso ``meta.origen == "html"`` que no es un trío de señales), ordena las
   figuras por afinidad de vocabulario: pie, alt y rótulos de la lámina (+ el párrafo vecino) contra
   el pie, las anclas y el texto de la página del libro, ponderado por rareza (idf). Si la lección
   cita páginas de ese libro, las figuras de esas páginas suben. Los **tríos de señales** (webp con
   pie «A · B · C») se emparejan con las tarjetas del anexo de B (``senales.buscar``).
   Deja ``propuesta.json`` + ``aprobacion.html`` (por lámina: candidato, mantener o quitar, y pie →
   ``aprobacion.json``).

2. **Aplicar** (sin IA): ``--aplicar --aprobacion aprobacion.json --salida … --course X --out Y
   [--b out/b_300/b_senales_r2.json]``. Lámina con candidato: misma ``clave`` (el marcador no
   cambia), recorte del libro a 300 dpi, ``url`` → ``meta.url_anterior``, ``meta.reemplazo`` y sin
   la capa de la lámina (``lamina``, ``rotulos``, ``base_sin_texto``). «quitar» borra marcador y
   recurso. Trío aprobado: una figura por señal (imagen de B ya publicada) con su línea
   ``**NOMBRE.** descripción``; la que B no tenga sale recortada del trío. Las frases del texto que
   dependían de la lámina vieja se listan (no se tocan).
"""
from __future__ import annotations

import copy
import hashlib
import html
import io
import json
import math
import os
import re
import unicodedata
from collections import Counter
from datetime import date
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.processors import senales as S
from content_pipeline.processors.figure_markers import MARKER_RE

from .rerender_figuras import codificar
from .senales_anexo import cargar_revision, guardar

TOP = 6                     # candidatos por lámina
POR_PAGINA = 4              # de una misma página (comparten su texto: empatan)
PUNTAJE_DEFECTO = 0.35      # desde aquí la hoja deja marcado el primer candidato
PUNTAJE_MINIMO = 0.25       # bajo esto el libro no trae la figura: «buscar fuente pública»
BONO_PAGINA = 0.15          # figura en las páginas que la lección cita de ese libro
DPI_FINAL = 300
_VACIAS = set("""para como este esta estos estas pero porque sobre entre desde hasta cuando donde
tambien solo siempre debe deben puede pueden tiene tienen otro otra otros otras cada todo toda todos
todas antes despues mismo misma muy menos mayor menor parte forma tipo caso hacia segun durante""".split())
_REFERENCIAS = re.compile(r"(ver|observa|mira)\s+(la\s+)?(figura|imagen|l[aá]mina|esquema)|"
                          r"\b(n[uú]mero|punto)\s+\d{1,2}\b|\(\d{1,2}\)|en la (figura|imagen) (de )?(arriba|abajo|siguiente)", re.I)


def _sin_tildes(t: str) -> str:
    t = unicodedata.normalize("NFKD", (t or "").lower())
    return "".join(c for c in t if not unicodedata.combining(c))


def raices(t: str) -> list[str]:
    """Palabras de contenido (≥ 4 letras, sin vacías) recortadas a 6 letras: «neumáticos» = «neumático»."""
    return [w[:6] for w in re.findall(r"[a-z0-9]+", _sin_tildes(t)) if len(w) >= 4 and w not in _VACIAS]


def es_trio(r: dict) -> bool:
    m = r.get("meta") or {}
    return m.get("ext") == "webp" and "·" in (m.get("pie") or "") and not m.get("lamina")


def texto_lamina(r: dict) -> str:
    m = r.get("meta") or {}
    return " ".join([m.get("pie") or "", m.get("alt") or ""] + [x.get("t", "") for x in m.get("rotulos") or []])


def parrafos_vecinos(contenido: str, clave: str, n: int = 1) -> str:
    ps = [p.strip() for p in re.split(r"\n\s*\n", contenido or "")]
    for i, p in enumerate(ps):
        if f"{{{{figura:{clave}}}}}" in p:
            vec = [q for q in ps[max(0, i - n): i] + ps[i + 1: i + 1 + n] if not MARKER_RE.search(q)]
            return " ".join(vec)
    return ""


def puntaje(lam: Counter, fig: Counter, idf: dict) -> float:
    """Fracción (ponderada por idf y peso) del vocabulario de la lámina que la figura comparte."""
    total = sum(idf.get(w, 0) * p for w, p in lam.items())
    if not total:
        return 0.0
    return sum(idf.get(w, 0) * p * min(1.0, fig[w]) for w, p in lam.items() if w in fig) / total


def pesos(*partes: tuple[str, float]) -> Counter:
    c: Counter = Counter()
    for texto, peso in partes:
        for w in raices(texto):
            c[w] = max(c[w], peso)
    return c


def paginas_leccion(lec: dict, fuente: str) -> set[int]:
    pags: set[int] = set()
    for f in lec.get("fuentes") or []:
        if fuente and f.get("fuente_nombre") == fuente and f.get("pagina_inicio"):
            pags |= set(range(int(f["pagina_inicio"]), int(f.get("pagina_fin") or f["pagina_inicio"]) + 1))
    return pags


def figuras_libro(pdf: Path, cache: Path) -> list[dict]:
    """Figuras del libro (imagen a 170 dpi + texto para emparejar), cacheadas por libro."""
    idx = cache / "figuras.json"
    if idx.exists():
        return json.loads(idx.read_text(encoding="utf-8"))
    import fitz

    from content_pipeline.media.images import extract_pdf_figures

    figs, _ = extract_pdf_figures(pdf)
    cache.mkdir(parents=True, exist_ok=True)
    out = []
    with fitz.open(str(pdf)) as doc:
        for f in figs:
            nombre = f"{f.hash[:16]}.{f.ext}"
            (cache / nombre).write_bytes(f.data)
            out.append({"id": f"{pdf.stem}:{f.hash[:12]}", "pagina": f.pagina, "bbox": list(f.bbox),
                        "archivo": nombre, "ancho": f.ancho, "alto": f.alto, "pie": f.pie_libro,
                        "anclas": f"{f.ancla_antes} {f.ancla_despues}",
                        "pagina_texto": " ".join(doc[f.pagina - 1].get_text().split())})
    idx.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def tarjetas_b(curso_b: dict) -> list[dict]:
    """Señales del anexo de B: nombre, recurso publicado y su línea «**NOMBRE.** descripción»."""
    anexo = next((l for l in curso_b.get("lessons") or [] if l.get("anexo") and "eñal" in (l.get("nombre") or "")), None)
    if anexo is None:
        raise CommandError("El curso B no trae la lección anexo de señales.")
    txt = anexo.get("contenido") or ""
    out = []
    for r in anexo.get("recursos") or []:
        sen = (r.get("meta") or {}).get("senal")
        if not sen or not r.get("url"):
            continue
        m = re.search(r"\{\{figura:" + re.escape(r["clave"]) + r"\}\}\s*\n\s*\n(\*\*[^\n]+)", txt)
        out.append({"nombre": sen["nombre"], "recurso": r, "linea": m.group(1).strip() if m else f"**{sen['nombre']}.**"})
    return out


def partes_trio(pie: str) -> list[str]:
    return [p.strip().rstrip(".") for p in pie.split("·") if p.strip()]


class Command(BaseCommand):
    help = "Reemplaza las láminas dibujadas con IA de C y D por figuras de los libros (sin IA)."

    def add_arguments(self, parser):
        parser.add_argument("--proponer", action="store_true")
        parser.add_argument("--aplicar", action="store_true")
        parser.add_argument("--course", action="append", default=[], help="JSON del curso (repetible al proponer).")
        parser.add_argument("--libro", action="append", default=[], help="«pdf=Nombre de la fuente» (repetible).")
        parser.add_argument("--b", default="out/b_300/b_senales_r2.json", help="Curso B con el anexo de señales.")
        parser.add_argument("--salida", default="out/cd/reemplazo")
        parser.add_argument("--aprobacion", help="aprobacion.json exportado de la hoja.")
        parser.add_argument("--out", help="Al aplicar: JSON de salida (junto al curso).")
        parser.add_argument("--dpi", type=int, default=DPI_FINAL)

    def handle(self, *args, **o):
        if o["proponer"] == o["aplicar"]:
            raise CommandError("Indica --proponer o --aplicar.")
        salida = Path(o["salida"])
        salida.mkdir(parents=True, exist_ok=True)
        return self._proponer(salida, o) if o["proponer"] else self._aplicar(salida, o)

    # ------------------------------------------------------------------
    def _proponer(self, salida: Path, o):
        if not o["course"] or not o["libro"]:
            raise CommandError("Faltan --course y --libro.")
        libros = []
        for arg in o["libro"]:
            ruta, _, nombre = arg.partition("=")
            pdf = Path(ruta)
            if not pdf.exists():
                raise CommandError(f"No existe {pdf}")
            self.stdout.write(f"Figuras de {pdf.name}…")
            figs = figuras_libro(pdf, salida / "libros" / pdf.stem)
            for f in figs:
                f["libro"], f["fuente"] = str(pdf), nombre.strip()
                f["_txt"] = pesos((f["pie"], 1.0), (f["anclas"], 1.0), (f["pagina_texto"], 0.6))
            libros.append({"pdf": str(pdf), "fuente": nombre.strip(), "figuras": figs})
        todas = [f for lb in libros for f in lb["figuras"]]
        df: Counter = Counter(w for f in todas for w in f["_txt"])
        idf = {w: math.log((1 + len(todas)) / (1 + n)) + 1 for w, n in df.items()}

        rev = cargar_revision()
        b = tarjetas_b(json.loads(Path(o["b"]).read_text(encoding="utf-8")))
        laminas, trios = [], []
        for ruta in o["course"]:
            curso = json.loads(Path(ruta).read_text(encoding="utf-8"))
            cod = curso["manifest"]["curso"]["codigo"]
            for lec in curso.get("lessons") or []:
                for r in lec.get("recursos") or []:
                    m = r.get("meta") or {}
                    if r.get("tipo") != "imagen" or m.get("origen") != "html":
                        continue
                    base = {"id": f"{cod}:{r['clave']}", "curso": cod, "clave": r["clave"], "leccion": lec["nombre"],
                            "unidad": lec.get("unidad_orden"), "pie": m.get("pie") or "", "url": r.get("url")}
                    local = Path(ruta).parent / f"figuras_{cod}" / f"{(m.get('hash') or '')[:16]}.{m.get('ext')}"
                    base["vista"] = (os.path.relpath(local, salida).replace("\\", "/") if local.exists() else r.get("url"))
                    if es_trio(r):
                        senales = []
                        for nombre in partes_trio(m.get("pie") or ""):
                            t, sim = S.buscar(nombre, b, alias=rev["alias"])
                            senales.append({"nombre": nombre, "b": t["recurso"]["clave"] if t else None,
                                            "url_b": t["recurso"]["url"] if t else None,
                                            "linea": t["linea"] if t else None, "sim": round(sim, 2)})
                        trios.append({**base, "senales": senales})
                        continue
                    lam = pesos((texto_lamina(r), 1.0), (parrafos_vecinos(lec.get("contenido"), r["clave"]), 0.5))
                    cands = []
                    for lb in libros:
                        pags = paginas_leccion(lec, lb["fuente"])
                        for f in lb["figuras"]:
                            p = puntaje(lam, f["_txt"], idf) + (BONO_PAGINA if f["pagina"] in pags else 0)
                            cands.append((p, f))
                    cands.sort(key=lambda x: -x[0])
                    elegidos, por_pag = [], Counter()
                    for p, f in cands:
                        if por_pag[(f["libro"], f["pagina"])] < POR_PAGINA:
                            por_pag[(f["libro"], f["pagina"])] += 1
                            elegidos.append({k: v for k, v in f.items() if not k.startswith("_") and k != "pagina_texto"}
                                            | {"puntaje": round(p, 3)})
                        if len(elegidos) == TOP:
                            break
                    laminas.append({**base, "lamina": m.get("lamina"), "candidatos": elegidos})
        # la misma lámina en C y D (misma clave): los candidatos de una sirven a la otra
        por_clave: dict[str, dict] = {}
        for it in laminas:
            for c in it["candidatos"]:
                if c["id"] not in por_clave.setdefault(it["clave"], {}) or por_clave[it["clave"]][c["id"]]["puntaje"] < c["puntaje"]:
                    por_clave[it["clave"]][c["id"]] = c
        for it in laminas:
            it["candidatos"] = sorted(por_clave[it["clave"]].values(), key=lambda c: -c["puntaje"])
        res = {"libros": [{"pdf": lb["pdf"], "fuente": lb["fuente"]} for lb in libros], "laminas": laminas, "trios": trios}
        (salida / "propuesta.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        self._hoja(res, salida)
        sin_b = sum(1 for t in trios for s in t["senales"] if not s["b"])
        self.stdout.write(self.style.SUCCESS(
            f"{salida / 'aprobacion.html'}: {len(laminas)} láminas, {len(trios)} tríos ({sin_b} señales sin tarjeta en B)"))

    def _hoja(self, res: dict, salida: Path):
        rec_path = salida / "recomendacion.json"
        recom = json.loads(rec_path.read_text(encoding="utf-8")) if rec_path.exists() else {}
        filas = []
        for it in res["laminas"]:
            mejor = it["candidatos"][0]["puntaje"] if it["candidatos"] else 0
            r = recom.get(it["id"]) or {}
            marcados = set(r.get("candidatos") or ([] if r else [it["candidatos"][0]["id"]] if mejor >= PUNTAJE_DEFECTO else []))
            pre = r.get("accion") or ("libro" if marcados else "publica" if mejor < PUNTAJE_MINIMO else "mantener")
            opciones = []
            for c in it["candidatos"]:
                src = f"libros/{Path(c['libro']).stem}/{c['archivo']}"
                chk = "checked" if c["id"] in marcados else ""
                opciones.append(
                    f"<label class=c><input type=checkbox data-l='{it['id']}' value='{c['id']}' {chk}>"
                    f"<img src='{html.escape(src)}'><span class=m>{html.escape(Path(c['libro']).name)} p{c['pagina']} · "
                    f"{c['puntaje']}<br>{html.escape((c['pie'] or '')[:80])}</span></label>")
            for v, t in (("libro", "Reemplazar por las figuras marcadas (en ese orden)"), ("mantener", "Mantener la lámina"),
                         ("quitar", "Quitar la figura"), ("publica", "Buscar fuente pública")):
                chk = "checked" if v == pre else ""
                opciones.append(f"<label class=o><input type=radio name='{it['id']}' value='{v}' {chk}> {t}</label>")
            filas.append(
                f"<tr><td><b>{it['curso']} · U{it['unidad']}</b> {html.escape(it['leccion'])}<br><span class=m>{it['clave']}</span>"
                f"<figure><img src='{html.escape(it['vista'] or '')}'><figcaption>{html.escape(it['pie'])}</figcaption></figure>"
                f"Pie nuevo (vacío = el actual):<br><textarea data-pie='{it['id']}' rows=2>{html.escape(r.get('pie') or '')}</textarea>"
                f"{'<p class=m>Nota: ' + html.escape(r['nota']) + '</p>' if r.get('nota') else ''}</td>"
                f"<td>{''.join(opciones)}</td></tr>")
        trios = []
        for t in res["trios"]:
            celdas = ""
            for s in t["senales"]:
                img = (f"<img src='{html.escape(s['url_b'])}'>" if s["url_b"]
                       else "<i>no está en B: se recorta del trío</i>")
                celdas += (f"<figure>{img}<figcaption>{html.escape(s['nombre'])}<br>"
                           f"<span class=m>{html.escape((s['linea'] or '')[:140])}</span></figcaption></figure>")
            trios.append(
                f"<tr><td><label><input type=checkbox data-trio='{t['id']}' checked> separar</label><br><b>{t['curso']}</b> "
                f"{html.escape(t['leccion'])}<figure><img src='{html.escape(t['vista'] or '')}'></figure></td><td class=t>{celdas}</td></tr>")
        doc = f"""<!DOCTYPE html><meta charset=utf-8><title>Láminas de C y D: reemplazo</title>
<style>body{{font:14px system-ui;margin:20px}}table{{border-collapse:collapse;margin-bottom:30px}}td{{border:1px solid #ddd;padding:8px;vertical-align:top}}
td img{{max-width:300px;max-height:220px;background:#fff;display:block}}label.c{{display:inline-block;margin:0 10px 10px 0;vertical-align:top;max-width:310px}}
label.o{{display:block}}.m{{color:#666;font-size:12px}}textarea{{width:300px}}figure{{margin:4px 0}}td.t figure{{display:inline-block;width:180px;vertical-align:top}}
td.t img{{max-width:160px;max-height:160px}}#b{{position:sticky;top:0;background:#fff;padding:8px 0;z-index:2}}</style>
<h1>Láminas de C y D ({len(res['laminas'])}) y tríos de señales ({len(res['trios'])})</h1>
<p>Por lámina: marca una o más figuras del libro (la primera toma el lugar de la lámina; las demás van a continuación) o elige
«mantener», «quitar» o «buscar fuente pública». Viene marcada una recomendación revisada a ojo (o, sin ella, el primer candidato si
su afinidad es ≥ {PUNTAJE_DEFECTO}). El pie nuevo reemplaza al actual (útil si la figura del libro muestra otra cosa).</p>
<div id=b><button onclick="exportar()">Exportar aprobacion.json</button></div>
<h2>Láminas</h2><table>{''.join(filas)}</table>
<h2>Tríos de señales → una figura por señal (tarjetas del anexo de B)</h2><table>{''.join(trios)}</table>
<script>
const REC={json.dumps(recom, ensure_ascii=False)};
document.addEventListener('change',e=>{{const x=e.target;if(x.dataset.l&&x.checked){{const r=document.querySelector(`input[type=radio][name="${{x.dataset.l}}"][value=libro]`);if(r)r.checked=true;}}}});
function exportar(){{const l={{}};document.querySelectorAll('input[type=radio]:checked').forEach(x=>{{l[x.name]={{accion:x.value}};
if(x.value==='libro'){{l[x.name].candidatos=[...document.querySelectorAll(`input[data-l="${{x.name}}"]:checked`)].map(y=>y.value);
if((REC[x.name]||{{}}).pies)l[x.name].pies=REC[x.name].pies;}}}});
document.querySelectorAll('textarea[data-pie]').forEach(x=>{{if(x.value.trim()&&l[x.dataset.pie])l[x.dataset.pie].pie=x.value.trim();}});
const t=[...document.querySelectorAll('input[data-trio]')].filter(x=>x.checked).map(x=>x.dataset.trio);
const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify({{laminas:l,trios:t}},null,1)],{{type:'application/json'}}));
a.download='aprobacion.json';a.click();}}
</script>"""
        (salida / "aprobacion.html").write_text(doc, encoding="utf-8")

    # ------------------------------------------------------------------
    def _aplicar(self, salida: Path, o):
        import fitz
        from PIL import Image

        if len(o["course"]) != 1 or not o.get("out") or not o.get("aprobacion"):
            raise CommandError("Al aplicar: un --course, --out y --aprobacion.")
        src, out = Path(o["course"][0]), Path(o["out"])
        res = json.loads((salida / "propuesta.json").read_text(encoding="utf-8"))
        apr = json.loads(Path(o["aprobacion"]).read_text(encoding="utf-8"))
        curso = json.loads(src.read_text(encoding="utf-8"))
        cod = curso["manifest"]["curso"]["codigo"]
        carpeta = out.parent / f"{out.stem}_laminas"
        props = {it["id"]: it for it in res["laminas"]}
        trios = {t["id"]: t for t in res["trios"] if t["id"] in set(apr.get("trios") or [])}
        fuentes = {lb["pdf"]: lb["fuente"] for lb in res["libros"]}
        docs: dict[str, object] = {}
        render: dict[str, tuple[Path, dict]] = {}
        cnt: Counter = Counter()
        avisos: list[str] = []

        def recorte(c: dict) -> tuple[Path, dict]:
            if c["id"] not in render:
                doc = docs.setdefault(c["libro"], fitz.open(c["libro"]))
                pix = doc[c["pagina"] - 1].get_pixmap(clip=fitz.Rect(c["bbox"]), dpi=o["dpi"])
                data, ext = codificar(pix.tobytes("png"))
                h = hashlib.sha1(data).hexdigest()
                carpeta.mkdir(parents=True, exist_ok=True)
                archivo = carpeta / f"{h[:16]}.{ext}"
                archivo.write_bytes(data)
                render[c["id"]] = (archivo, {"hash": h, "ext": ext, "ancho": pix.width, "alto": pix.height, "dpi": o["dpi"]})
            return render[c["id"]]

        for lec in curso.get("lessons") or []:
            nuevos = []
            for r in lec.get("recursos") or []:
                pid = f"{cod}:{r.get('clave')}"
                m = r.get("meta") or {}
                if r.get("tipo") != "imagen" or m.get("origen") != "html":
                    nuevos.append(r)
                    continue
                if pid in trios:
                    nuevos += self._separar_trio(lec, r, trios[pid], src.parent, carpeta, out.parent, avisos)
                    cnt["trios"] += 1
                    continue
                d = (apr.get("laminas") or {}).get(pid) or {}
                acc = d.get("accion", "mantener")
                ids = d.get("candidatos") or ([acc] if acc not in ("libro", "mantener", "quitar", "publica") else [])
                if acc == "quitar":
                    lec["contenido"] = re.sub(r"\n*\{\{figura:" + re.escape(r["clave"]) + r"\}\}\n*", "\n\n", lec["contenido"])
                    cnt["quitadas"] += 1
                    continue
                disp = {c["id"]: c for c in (props.get(pid) or {}).get("candidatos", [])}
                elegidos = [disp[i] for i in ids if i in disp]
                cand = elegidos[0] if elegidos else None
                if cand is not None:
                    archivo, info = recorte(cand)
                    if r.get("url"):
                        m["url_anterior"] = r.pop("url")
                    for k in ("lamina", "rotulos", "base_sin_texto", "render", "margen"):
                        m.pop(k, None)
                    r.pop("archivo_base_sin_texto", None)
                    m.update(info)
                    m["origen"] = "pdf"
                    m["reemplazo"] = {"libro": Path(cand["libro"]).name, "fuente": fuentes.get(cand["libro"]),
                                      "pagina": cand["pagina"], "bbox": cand["bbox"], "lamina": True}
                    r["archivo_local"] = os.path.relpath(archivo, out.parent).replace("\\", "/")
                    self._fuente(lec, fuentes.get(cand["libro"]), cand["pagina"])
                    cnt["reemplazadas"] += 1
                pies = d.get("pies") or {}
                if cand is not None and not d.get("pie") and pies.get(cand["id"]):
                    d = {**d, "pie": pies[cand["id"]]}
                if d.get("pie") and d["pie"] != m.get("pie"):
                    m["pie_anterior"], m["pie"], m["alt"], m["pie_revisado"] = m.get("pie"), d["pie"], d["pie"], True
                    cnt["pies"] += 1
                r["meta"] = m
                nuevos.append(r)
                extras = []
                for n, c in enumerate(elegidos[1:], start=2):        # más figuras: van tras la primera
                    archivo, info = recorte(c)
                    clave = f"{r['clave']}-{n}"
                    nuevos.append({"tipo": "imagen", "rol": "figura", "clave": clave, "orden": r.get("orden"), "titulo": "",
                                   "archivo_local": os.path.relpath(archivo, out.parent).replace("\\", "/"),
                                   "meta": {**info, "pie": pies.get(c["id"]) or m.get("pie"), "alt": pies.get(c["id"]) or m.get("alt"),
                                            "origen": "pdf", "reemplazo": {"libro": Path(c["libro"]).name, "fuente": fuentes.get(c["libro"]),
                                                                           "pagina": c["pagina"], "bbox": c["bbox"], "lamina": r["clave"]}}})
                    self._fuente(lec, fuentes.get(c["libro"]), c["pagina"])
                    extras.append(f"{{{{figura:{clave}}}}}")
                if extras:
                    lec["contenido"] = lec["contenido"].replace(f"{{{{figura:{r['clave']}}}}}",
                                                                "\n\n".join([f"{{{{figura:{r['clave']}}}}}"] + extras))
                    cnt["figuras_extra"] += len(extras)
                if cand is not None:
                    for frase in _REFERENCIAS.finditer(lec.get("contenido") or ""):
                        avisos.append(f"{lec['nombre']}: «{frase.group(0)}» (revisar si dependía de la lámina {r['clave']})")
            if "recursos" in lec:
                lec["recursos"] = nuevos
        for d in docs.values():
            d.close()
        curso.setdefault("revision_humana", []).append({
            "fecha": date.today().isoformat(), "comando": "reemplazo_laminas",
            "nota": "Láminas dibujadas con IA reemplazadas por figuras de los libros CONASET; tríos de señales separados.",
            **cnt, "avisos": avisos})
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(curso, ensure_ascii=False, indent=2), encoding="utf-8")
        for a in avisos:
            self.stdout.write(self.style.WARNING(a))
        self.stdout.write(self.style.SUCCESS(f"{out}: " + ", ".join(f"{k} {v}" for k, v in cnt.items())))

    @staticmethod
    def _fuente(lec: dict, fuente: str | None, pagina: int):
        if not fuente:
            return
        fs = lec.setdefault("fuentes", [])
        if any(f.get("fuente_nombre") == fuente and (f.get("pagina_inicio") or 0) <= pagina <= (f.get("pagina_fin") or 0) for f in fs):
            return
        fs.append({"fuente_nombre": fuente, "pagina_inicio": pagina, "pagina_fin": pagina,
                   "tema_regulatorio": lec.get("tema_regulatorio") or "", "fragmento_resumen": "Figura"})

    @staticmethod
    def _separar_trio(lec: dict, r: dict, t: dict, base: Path, carpeta: Path, out_dir: Path, avisos: list) -> list[dict]:
        """Un recurso por señal: la tarjeta publicada de B o, si B no la tiene, el recorte del trío."""
        from .senales_anexo import abrir_imagen

        nuevos, bloques = [], []
        partes = S.separar_tarjetas(abrir_imagen(r, base).convert("RGB")) if any(not s["b"] for s in t["senales"]) else []
        img = abrir_imagen(r, base).convert("RGB") if partes else None
        usadas = {x.get("clave") for x in lec.get("recursos") or []}
        for i, s in enumerate(t["senales"]):
            clave = f"S-{s['b']}" if s["b"] else f"{r['clave']}-{i + 1}"
            if s["b"]:
                nombre_b = s["linea"].split("**")[1].rstrip(".")       # «**PARE.** …» → PARE
                nuevo = {"tipo": "imagen", "rol": "figura", "clave": clave, "orden": r.get("orden"), "titulo": "",
                         "url": s["url_b"],
                         "meta": {"pie": nombre_b.capitalize(), "alt": f"Señal de tránsito {nombre_b}", "origen": "anexo_b",
                                  "reemplazo": {"anexo_b": s["b"], "trio": r["clave"]}, "senal": {"nombre": nombre_b}}}
                linea = s["linea"]
            else:
                if len(partes) != len(t["senales"]):
                    avisos.append(f"{lec['nombre']}: el trío {r['clave']} tiene {len(partes)} partes; «{s['nombre']}» queda sin figura")
                    continue
                x0, x1 = partes[i]
                archivo, info = guardar(img.crop((x0, 0, x1, img.height)), carpeta)
                nuevo = {"tipo": "imagen", "rol": "figura", "clave": clave, "orden": r.get("orden"), "titulo": "",
                         "archivo_local": os.path.relpath(archivo, out_dir).replace("\\", "/"),
                         "meta": {**info, "pie": s["nombre"], "alt": f"Señal de tránsito {s['nombre']}", "origen": "html",
                                  "reemplazo": {"trio": r["clave"], "parte": i + 1}, "senal": {"nombre": S.nombre_visible(s["nombre"])}}}
                linea = f"**{S.nombre_visible(s['nombre'])}.**"
                avisos.append(f"{lec['nombre']}: «{s['nombre']}» no está en el anexo de B; queda recortada del trío")
            if clave in usadas:
                continue
            usadas.add(clave)
            nuevos.append(nuevo)
            bloques.append(f"{{{{figura:{clave}}}}}\n\n{linea}")
        lec["contenido"] = lec["contenido"].replace(f"{{{{figura:{r['clave']}}}}}", "\n\n".join(bloques))
        return nuevos
