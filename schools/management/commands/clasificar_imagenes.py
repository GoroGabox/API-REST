"""Clasifica figuras raster pendientes y lee su texto con el OCR de Windows (Parte B1).

Toma las imágenes de ``propuesta.csv`` (``out/prof/reemplazo_imagenes/``) cuya decisión
empieza por «opcional» o «conservar», las ubica por ``sha`` (= ``meta.hash`` del recurso) en
los JSON de curso dados y, por cada una, propone un tipo (heurística de
``content_pipeline.media.rotulos_raster.clasificar``) y el texto que leyó el OCR, con cajas.

    python manage.py clasificar_imagenes --csv out/prof/reemplazo_imagenes/propuesta.csv \\
        --course out/prof/A2/a2_audio.json --course out/prof/A4/a4_audio.json \\
        --out-dir out/prof/mejora_imagenes

Escribe ``clasificacion_propuesta.json`` (precargado) y ``clasificacion.html`` (hoja de revisión:
imagen ampliada con las cajas, pie, tipo como selector, texto editable por línea; el botón
exporta ``clasificacion.json``). No modifica imágenes ni cursos; sin IA ni red.
"""
from __future__ import annotations

import base64
import csv
import json
import re
from collections import Counter
from datetime import date
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.media import rotulos_raster as rr

DECISIONES = ("opcional", "conservar")


def _pendientes(csv_path: Path) -> list[dict]:
    with open(csv_path, encoding="utf-8-sig", newline="") as fh:
        filas = list(csv.DictReader(fh, delimiter=";"))
    vistos, out = set(), []
    for f in filas:
        if f.get("decision", "").startswith(DECISIONES) and f["sha"] not in vistos:
            vistos.add(f["sha"])
            out.append(f)
    return out


def _recursos_por_hash(cursos: list[Path]) -> dict[str, dict]:
    idx: dict[str, dict] = {}
    for ruta in cursos:
        d = json.loads(ruta.read_text(encoding="utf-8"))
        codigo = ((d.get("manifest") or {}).get("curso") or {}).get("codigo") or ruta.stem
        for l in d.get("lessons") or []:
            for r in l.get("recursos") or []:
                h = (r.get("meta") or {}).get("hash")
                if not h or r.get("tipo") != "imagen":
                    continue
                e = idx.setdefault(h, {"urls": [], "lecciones": [], "archivo": None})
                if r.get("url") and r["url"] not in e["urls"]:
                    e["urls"].append(r["url"])
                lec = f"{codigo} · {l.get('nombre', '')}"
                if lec not in e["lecciones"]:
                    e["lecciones"].append(lec)
                if r.get("archivo_local") and not e["archivo"]:
                    p = (ruta.parent / r["archivo_local"]).resolve()
                    if p.exists():
                        e["archivo"] = p
    return idx


class Command(BaseCommand):
    help = "Clasifica las figuras raster pendientes (A2–A5) y lee su texto con OCR (hoja de revisión; sin IA)."

    def add_arguments(self, parser):
        parser.add_argument("--csv", required=True, help="propuesta.csv del reemplazo de imágenes")
        parser.add_argument("--course", action="append", required=True, help="JSON de curso (repetible)")
        parser.add_argument("--out-dir", required=True)
        parser.add_argument("--escala", type=float, default=4, help="con --una-variante")
        parser.add_argument("--una-variante", action="store_true",
                            help="solo OCR en color a --escala (sin probar binarizada ni otras escalas)")
        parser.add_argument("--idioma", default="es-ES")
        parser.add_argument("--limit", type=int, default=0)

    def handle(self, *args, **o):
        csv_path = Path(o["csv"])
        if not csv_path.exists():
            raise CommandError(f"no existe {csv_path}")
        filas = _pendientes(csv_path)
        if o["limit"]:
            filas = filas[: o["limit"]]
        idx = _recursos_por_hash([Path(c) for c in o["course"]])
        faltan = [f["sha"] for f in filas if not (idx.get(f["sha"]) or {}).get("archivo")]
        if faltan:
            raise CommandError(f"{len(faltan)} imágenes sin archivo local en los cursos: {faltan[:5]}…")

        archivos = [idx[f["sha"]]["archivo"] for f in filas]
        self.stdout.write(f"OCR de {len(archivos)} imágenes ({o['idioma']})…")
        try:
            if o["una_variante"]:
                ocr = [{"lineas": l, "variante": f"color_x{o['escala']:g}", "alternativas": {}}
                       for l in rr.ocr_windows_lote(archivos, escala=o["escala"], idioma=o["idioma"])]
            else:
                ocr = rr.ocr_variantes(archivos, idioma=o["idioma"])
        except rr.OcrNoDisponible as e:
            raise CommandError(str(e)) from e

        items = []
        for f, arch, lectura in zip(filas, archivos, ocr):
            lineas = lectura["lineas"]
            c = rr.clasificar(arch, f.get("pie", ""), lineas)
            utiles = rr.lineas_utiles(lineas)
            e = idx[f["sha"]]
            items.append({
                "sha": f["sha"],
                "pie": f.get("pie", ""),
                "cursos": f.get("cursos", ""),
                "glosario": f.get("glosario", ""),
                "decision_reemplazo": f.get("decision", ""),
                "lecciones": e["lecciones"],
                "urls": e["urls"],
                "archivo": str(arch),
                "ancho": c["medidas"]["ancho"],
                "alto": c["medidas"]["alto"],
                "tipo_propuesto": c["tipo"],
                "tipo": c["tipo"],
                "motivo": c["motivo"],
                "medidas": c["medidas"],
                "texto_ocr": rr.texto_de(utiles),
                "lineas": [{"texto": l["texto"], "texto_ocr": l["texto"], "x": l["x"], "y": l["y"],
                            "w": l["w"], "h": l["h"], "palabras": l["palabras"]} for l in utiles],
                "ruido_ocr": [l["texto"] for l in lineas if l not in utiles],
                "ocr_variante": lectura["variante"],
                "ocr_alternativas": {k: v for k, v in lectura["alternativas"].items() if v and v != rr.texto_de(utiles)},
                # las lecturas no vacías discrepan en las cifras (p. ej. «1260» vs «1250»): normativa, revisar
                "cifras_dudosas": len({tuple(re.findall(r"\d+", v)) for v in lectura["alternativas"].values()
                                       if v and re.search(r"\d", v)}) > 1,
                "revisado": False,
                "nota": "",
            })

        out = Path(o["out_dir"])
        out.mkdir(parents=True, exist_ok=True)
        doc = {"version": 1, "generado": date.today().isoformat(), "estado": "propuesta",
               "nota": "Tipo y texto propuestos por heurística + OCR de Windows; los confirma una persona "
                       "en clasificacion.html, que exporta clasificacion.json.",
               "tipos": list(rr.TIPOS), "items": items}
        (out / "clasificacion_propuesta.json").write_text(
            json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        (out / "clasificacion.html").write_text(_html(doc), encoding="utf-8")

        cuenta = Counter(i["tipo"] for i in items)
        con_texto = sum(1 for i in items if i["lineas"])
        dudosas = sum(1 for i in items if i["cifras_dudosas"])
        self.stdout.write(self.style.SUCCESS(
            f"{len(items)} imágenes · " + ", ".join(f"{t} {n}" for t, n in cuenta.most_common())
            + f" · con texto OCR {con_texto} · cifras dudosas {dudosas}"))
        self.stdout.write(f"-> {out / 'clasificacion.html'}\n-> {out / 'clasificacion_propuesta.json'}")


def _data_uri(p: str) -> str:
    ext = Path(p).suffix.lower().lstrip(".") or "png"
    mime = {"jpg": "jpeg", "jpeg": "jpeg", "webp": "webp"}.get(ext, "png")
    return f"data:image/{mime};base64," + base64.b64encode(Path(p).read_bytes()).decode()


def _html(doc: dict) -> str:
    imgs = {i["sha"]: _data_uri(i["archivo"]) for i in doc["items"]}
    datos = json.dumps(doc, ensure_ascii=False).replace("</", "<\\/")
    return _PLANTILLA.replace("/*DATOS*/null", datos).replace("/*IMGS*/null", json.dumps(imgs))


_PLANTILLA = r"""<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><title>Clasificación de imágenes A2–A5</title>
<style>
body{font:14px system-ui,sans-serif;margin:0;background:#f4f2ee;color:#222}
header{position:sticky;top:0;background:#1f3a5f;color:#fff;padding:10px 16px;display:flex;gap:16px;align-items:center;flex-wrap:wrap;z-index:5}
header button,header select{font:inherit;padding:4px 10px}
#resumen{font-size:13px;opacity:.9}
.fila{display:grid;grid-template-columns:minmax(260px,420px) 1fr;gap:18px;background:#fff;margin:12px 16px;padding:14px;border-radius:8px;box-shadow:0 1px 3px #0002}
.fila.revisado{outline:3px solid #3a9a5b}
.marco{position:relative;display:inline-block;background:repeating-conic-gradient(#eee 0 25%,#fff 0 50%) 0 0/16px 16px;border:1px solid #ccc}
.marco img{display:block;image-rendering:auto;max-width:400px}
.caja{position:absolute;border:1.5px solid #e0218a;background:#e0218a14;pointer-events:none}
.caja.on{border-color:#ff6a00;background:#ff6a0033}
.meta{font-size:12px;color:#666;margin:4px 0}
.pie{font-size:16px;font-weight:600;margin-bottom:6px}
.tipo{font-size:14px;padding:3px 6px}
.cambiado{background:#fff3c4}
.linea{display:flex;gap:6px;align-items:center;margin:3px 0}
.linea input[type=text]{flex:1;font:15px ui-monospace,monospace;padding:3px 6px}
.linea.quitada input[type=text]{text-decoration:line-through;opacity:.5}
textarea{width:100%;min-height:34px;font:inherit}
.ruido{font-size:12px;color:#999}
.oculto{display:none}
.dudosa{background:#ffe1e1;color:#8a1010;padding:3px 8px;border-radius:4px;font-weight:600;margin:4px 0}
</style></head><body>
<header>
 <strong>Clasificación de imágenes A2–A5 (B1)</strong>
 <label>Filtrar <select id="filtro"><option value="">todas</option><option value="_dudosas">⚠ cifras dudosas</option></select></label>
 <label><input type="checkbox" id="solo_pend"> solo sin revisar</label>
 <span id="resumen"></span>
 <button id="exportar">Exportar clasificacion.json</button>
</header>
<main id="lista"></main>
<script>
const DOC = /*DATOS*/null;
const IMGS = /*IMGS*/null;
const CLAVE = "clasif_b1_" + DOC.generado;
const NOMBRES = {pictograma:"Pictograma (sin texto)",senal_texto:"Señal con texto",diagrama_rotulos:"Diagrama con rótulos",
  demarcacion:"Demarcación",foto:"Foto",mercancia_peligrosa:"Mercancía peligrosa"};
let guardado = {};
try { guardado = JSON.parse(localStorage.getItem(CLAVE) || "{}"); } catch (e) {}
const items = DOC.items.map(it => Object.assign(JSON.parse(JSON.stringify(it)), guardado[it.sha] || {}));
const filtro = document.getElementById("filtro");
DOC.tipos.forEach(t => filtro.add(new Option(NOMBRES[t] || t, t)));
function persistir(){ const g={}; items.forEach(it=>{ g[it.sha]={tipo:it.tipo,lineas:it.lineas,nota:it.nota,revisado:it.revisado}; });
  localStorage.setItem(CLAVE, JSON.stringify(g)); resumen(); }
function resumen(){ const c={}; items.forEach(i=>c[i.tipo]=(c[i.tipo]||0)+1);
  document.getElementById("resumen").textContent = items.length+" imágenes · "+items.filter(i=>i.revisado).length+" revisadas · "+
    Object.entries(c).map(([t,n])=>(NOMBRES[t]||t)+" "+n).join(" · "); }
function esc(s){ return String(s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c])); }
function fila(it, k){
  const f = document.createElement("section"); f.className = "fila" + (it.revisado ? " revisado" : ""); f.dataset.tipo = it.tipo;
  const esc_ = Math.min(4, 400 / it.ancho, 360 / it.alto); const W = Math.round(it.ancho * Math.max(1, esc_));
  f.innerHTML = `<div><div class="marco"><img src="${IMGS[it.sha]}" style="width:${W}px" alt="${esc(it.pie)}"></div>
    <div class="meta">${it.ancho}×${it.alto}px · mostrado ×${(W/it.ancho).toFixed(1)} · ${esc(it.sha.slice(0,10))}</div></div>
    <div><div class="pie">${k+1}. ${esc(it.pie) || "<i>(sin pie)</i>"}</div>
    <div class="meta">${esc(it.cursos)} · ${esc(it.lecciones.join(" | "))}${it.glosario ? " · glosario: "+esc(it.glosario) : ""}</div>
    <div class="meta">Reemplazo: ${esc(it.decision_reemplazo)}</div>
    ${it.cifras_dudosas ? '<div class="dudosa">⚠ Las lecturas del OCR no coinciden en las cifras: verificar con la imagen.</div>' : ""}
    <p><label>Tipo <select class="tipo"></select></label> <span class="meta">propuesto: ${esc(NOMBRES[it.tipo_propuesto]||it.tipo_propuesto)} — ${esc(it.motivo)}</span></p>
    <div class="lineas"></div>
    <button class="agregar">+ línea</button>
    ${it.ocr_alternativas && Object.keys(it.ocr_alternativas).length ? `<div class="ruido">Otras lecturas del OCR (${esc(it.ocr_variante)} elegida): ${Object.entries(it.ocr_alternativas).map(([k,v])=>"<b>"+esc(k)+"</b> "+esc(v.split(String.fromCharCode(10)).join(" / "))).join(" · ")}</div>` : ""}
    ${it.ruido_ocr && it.ruido_ocr.length ? `<div class="ruido">Ruido OCR descartado: ${esc(it.ruido_ocr.join(" · "))}</div>` : ""}
    <p><textarea class="nota" placeholder="Nota (opcional)">${esc(it.nota||"")}</textarea></p>
    <label><input type="checkbox" class="rev" ${it.revisado?"checked":""}> Revisado</label></div>`;
  const sel = f.querySelector(".tipo");
  DOC.tipos.forEach(t => sel.add(new Option(NOMBRES[t]||t, t, false, t === it.tipo)));
  const marcar = () => sel.classList.toggle("cambiado", it.tipo !== it.tipo_propuesto);
  marcar();
  sel.onchange = () => { it.tipo = sel.value; f.dataset.tipo = it.tipo; marcar(); persistir(); };
  const marco = f.querySelector(".marco"), cont = f.querySelector(".lineas");
  function pintar(){
    marco.querySelectorAll(".caja").forEach(c => c.remove()); cont.innerHTML = "";
    it.lineas.forEach((l, j) => {
      let caja = null;
      if (l.w > 0) { caja = document.createElement("div"); caja.className = "caja";
        Object.assign(caja.style, {left:(l.x*100)+"%",top:(l.y*100)+"%",width:(l.w*100)+"%",height:(l.h*100)+"%"});
        if (!l.quitada) marco.appendChild(caja); }
      const d = document.createElement("div"); d.className = "linea" + (l.quitada ? " quitada" : "");
      d.innerHTML = `<input type="text" value="${esc(l.texto)}" title="OCR: ${esc(l.texto_ocr||"")}"> <label title="No es texto (ruido)"><input type="checkbox" ${l.quitada?"checked":""}> quitar</label>`;
      const inp = d.querySelector("input[type=text]"), q = d.querySelector("input[type=checkbox]");
      inp.classList.toggle("cambiado", (l.texto_ocr||"") !== l.texto);
      inp.oninput = () => { l.texto = inp.value; inp.classList.toggle("cambiado", (l.texto_ocr||"") !== l.texto); persistir(); };
      inp.onfocus = () => caja && caja.classList.add("on"); inp.onblur = () => caja && caja.classList.remove("on");
      q.onchange = () => { l.quitada = q.checked; persistir(); pintar(); };
      cont.appendChild(d);
    });
    if (!it.lineas.length) cont.innerHTML = '<div class="meta">El OCR no leyó texto.</div>';
  }
  pintar();
  f.querySelector(".agregar").onclick = () => { it.lineas.push({texto:"",texto_ocr:"",x:0,y:0,w:0,h:0,palabras:[],manual:true}); persistir(); pintar(); };
  f.querySelector(".nota").oninput = e => { it.nota = e.target.value; persistir(); };
  f.querySelector(".rev").onchange = e => { it.revisado = e.target.checked; f.classList.toggle("revisado", it.revisado); persistir(); aplicarFiltro(); };
  f._it = it; return f;
}
const lista = document.getElementById("lista");
items.forEach((it, k) => lista.appendChild(fila(it, k)));
function aplicarFiltro(){ const t = filtro.value, p = document.getElementById("solo_pend").checked;
  lista.querySelectorAll(".fila").forEach(f => f.classList.toggle("oculto", (t === "_dudosas" ? !f._it.cifras_dudosas : (t && f.dataset.tipo !== t)) || (p && f._it.revisado))); }
filtro.onchange = aplicarFiltro; document.getElementById("solo_pend").onchange = aplicarFiltro;
document.getElementById("exportar").onclick = () => {
  const out = Object.assign({}, DOC, {estado:"revisada", exportado: new Date().toISOString(),
    items: items.map(it => Object.assign({}, it, {lineas: it.lineas.filter(l => !l.quitada && l.texto.trim()),
      texto: it.lineas.filter(l => !l.quitada && l.texto.trim()).map(l => l.texto).join("\n")}))});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(out, null, 1)], {type:"application/json"}));
  a.download = "clasificacion.json"; a.click();
};
resumen();
</script></body></html>
"""
