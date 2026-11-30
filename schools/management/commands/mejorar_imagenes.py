"""Mejora las imágenes raster chicas de un curso (A2–A5) según su clasificación revisada.

Dos pasos, sin tocar la BD ni subir nada:

1. **Procesar** (necesita ComfyUI local con RealESRGAN): por cada ítem de ``clasificacion.json``
   (revisado por una persona en ``clasificacion.html``) aplica ``mejora_raster.mejorar`` y deja
   ``<salida>/<sha16>.png`` (+ ``_base.png`` en los diagramas) y ``<salida>/resultado.json``
   (pasos, SSIM contra el original, tamaño, rótulos). Re-correr no rehace lo ya hecho
   (``--rehacer`` sí). Además escribe ``<salida>/aprobacion.html``: antes/después de cada
   imagen con una casilla «aprobar» que exporta ``aprobacion.json``.

       python manage.py mejorar_imagenes --clasificacion out/prof/mejora_imagenes/clasificacion.json \\
           --salida out/prof/mejora_imagenes/resultado [--solo <sha>…] [--limit N]

2. **Aplicar** al JSON del curso (sin IA ni ComfyUI): cada recurso cuyo ``meta.hash`` es de un
   ítem procesado y aprobado pasa a la imagen mejorada (``archivo_local`` nuevo, ``url`` a
   ``meta.url_anterior``, ``meta.mejora``; diagramas: ``meta.rotulos`` + ``archivo_base_sin_texto``)
   y toma el pie corregido (``pie_revisado``). Luego ``publish_media`` → ``import_course``.

       python manage.py mejorar_imagenes --aplicar --clasificacion … --salida … \\
           --aprobacion out/prof/mejora_imagenes/resultado/aprobacion.json \\
           --course out/prof/A2/a2_img.json --out out/prof/A2/a2_mej.json
"""
from __future__ import annotations

import base64
import html
import io
import json
import os
import time
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

SSIM_REVISAR = 0.85        # bajo esto la hoja propone no aprobar
RESTOS_REVISAR = 0.01      # tinta del texto original que quedó tras borrar (mejora_raster.restos)


class Command(BaseCommand):
    help = "Mejora (escalado + texto reescrito) las imágenes chicas de A2–A5 según su clasificación revisada."

    def add_arguments(self, parser):
        parser.add_argument("--clasificacion", required=True)
        parser.add_argument("--salida", required=True, help="Carpeta de las imágenes mejoradas y resultado.json.")
        parser.add_argument("--solo", nargs="*", help="Solo estos sha (prefijos).")
        parser.add_argument("--limit", type=int)
        parser.add_argument("--tipos", nargs="*", help="Solo estos tipos de la clasificación.")
        parser.add_argument("--modo", choices=["auto", "planos"], default="auto",
                            help="planos: señales con colores uniformes (escalar + paleta), sin reescribir el texto.")
        parser.add_argument("--rehacer", action="store_true")
        parser.add_argument("--aplicar", action="store_true", help="Aplica lo aprobado a un JSON de curso.")
        parser.add_argument("--aprobacion", help="aprobacion.json exportado de aprobacion.html (con --aplicar).")
        parser.add_argument("--course")
        parser.add_argument("--out")

    def handle(self, *args, **o):
        clas = json.loads(Path(o["clasificacion"]).read_text(encoding="utf-8"))
        salida = Path(o["salida"])
        if o["aplicar"]:
            return self._aplicar(clas, salida, o)
        return self._procesar(clas, salida, o)

    # ------------------------------------------------------------------
    def _procesar(self, clas, salida: Path, o):
        from PIL import Image

        from content_pipeline.media import comfyui
        from content_pipeline.media import mejora_raster as M

        if clas.get("estado") != "revisada":
            raise CommandError("La clasificación no está revisada (estado != «revisada»).")
        if not comfyui.disponible():
            raise CommandError(f"ComfyUI no responde en {comfyui.API}: iniciarlo antes (run_nvidia_gpu.bat).")
        salida.mkdir(parents=True, exist_ok=True)
        res_path = salida / "resultado.json"
        res = json.loads(res_path.read_text(encoding="utf-8")) if res_path.exists() else {}
        items = [x for x in clas["items"] if not o["solo"] or any(x["sha"].startswith(s) for s in o["solo"])]
        if o.get("tipos"):
            items = [x for x in items if x["tipo"] in o["tipos"]]
        hechos = 0
        for x in items:
            if o["limit"] is not None and hechos >= o["limit"]:
                break
            if x["sha"] in res and not o["rehacer"]:
                continue
            orig = Image.open(x["archivo"])
            t0 = time.time()
            r = M.mejorar(x, orig, comfyui.escalar, o.get("modo") or "auto")
            k = x["sha"][:16]
            e = {"tipo": x["tipo"], "pasos": r["pasos"], "ancho_original": orig.width, "alto_original": orig.height}
            if r["figura"] is not None:
                r["figura"].save(salida / f"{k}.png", optimize=True)
                e.update({"archivo": f"{k}.png", "ancho": r["figura"].width, "alto": r["figura"].height,
                          "ssim": round(M.ssim_contra_original(r["figura"], orig), 4)})
                if r.get("restos") is not None:
                    e["restos"] = r["restos"]
            if r.get("paleta"):
                e["paleta"] = r["paleta"]
            if r["base"] is not None:
                r["base"].save(salida / f"{k}_base.png", optimize=True)
                e.update({"base": f"{k}_base.png", "rotulos": r["rotulos"]})
            res[x["sha"]] = e
            hechos += 1
            res_path.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
            self.stdout.write(f"  {x['tipo']:19} {x['pie'][:45]:45} {', '.join(r['pasos'])} "
                              f"{e.get('ssim', '')} ({time.time() - t0:.1f} s)")
        self._hoja(clas, res, salida)
        self.stdout.write(self.style.SUCCESS(f"{hechos} procesadas; {len(res)} en {res_path}; hoja {salida / 'aprobacion.html'}"))

    def _hoja(self, clas, res, salida: Path, nombre: str = "aprobacion.html"):
        from PIL import Image

        def b64(im, w):
            im = im.convert("RGBA")
            f = Image.new("RGB", im.size, "white")
            f.paste(im, mask=im.getchannel("A"))
            f = f.resize((w, max(1, int(im.height * w / im.width))), Image.LANCZOS if w < im.width else Image.BICUBIC)
            b = io.BytesIO()
            f.save(b, "PNG")
            return "data:image/png;base64," + base64.b64encode(b.getvalue()).decode()

        filas = []
        orden = {t: i for i, t in enumerate(("senal_texto", "mercancia_peligrosa", "diagrama_rotulos", "demarcacion",
                                             "pictograma", "foto"))}
        for x in sorted(clas["items"], key=lambda i: (orden.get(i["tipo"], 9), i["pie"])):
            e = res.get(x["sha"])
            if not e:
                continue
            orig = Image.open(x["archivo"])
            sin = "archivo" not in e
            ok = not sin and e.get("ssim", 1) >= SSIM_REVISAR and e.get("restos", 0) <= RESTOS_REVISAR
            nueva = orig if sin else Image.open(salida / e["archivo"])
            w = 300 if orig.width <= orig.height * 1.5 else 520
            ssim_txt = "" if sin else f" · SSIM {e['ssim']:.3f}" + (f" · restos {e['restos']:.1%}" if e.get("restos") else "")
            filas.append(
                f"<div class='f{'' if ok else ' r'}' data-sha='{x['sha']}'><label><input type=checkbox {'checked' if ok else ''}"
                f"{' disabled' if sin else ''}> aprobar</label> <b>{html.escape(x['pie'][:100])}</b> "
                f"<span class=c>· {x['tipo']} · {', '.join(e['pasos'])}"
                f"{ssim_txt}</span><br>"
                f"<img src='{b64(orig, w)}'><img src='{b64(nueva, w)}'>"
                + (f"<img src='{b64(Image.open(salida / e['base']), w)}' title='base sin texto (capa)'>" if e.get("base") else "")
                + (f"<div class=c>Texto: {html.escape((x.get('texto') or '').replace(chr(10), ' / '))}</div>" if x.get("texto") else "")
                + "</div>")
        (salida / nombre).write_text(
            "<!DOCTYPE html><meta charset=utf-8><title>Aprobación de imágenes mejoradas A2–A5</title><style>"
            "body{font-family:Arial;margin:14px;background:#eef0f3;max-width:1200px}.f{background:#fff;margin:8px 0;padding:8px;"
            "border-radius:6px;border-left:5px solid #3a9a5b}.f.r{border-left-color:#d08a2c}.f img{border:1px solid #ddd;"
            "margin:4px 8px 0 0;vertical-align:top}.c{font-size:12px;color:#555}label{font-weight:bold}"
            "button{font-size:15px;padding:8px 16px;background:#1f5fa8;color:#fff;border:0;border-radius:4px}</style>"
            f"<h2>Imágenes mejoradas A2–A5 ({len(filas)})</h2><p>Izquierda: original ampliado (lo que hace hoy el navegador). "
            "Derecha: mejorada. Los diagramas muestran además la base sin texto de la capa. Vienen marcadas las de SSIM ≥ "
            f"{SSIM_REVISAR} y sin restos visibles del texto original (borde verde); las naranjas conviene mirarlas. Desmarca las que no quieras y pulsa "
            "<b>Exportar</b>: se descarga <code>aprobacion.json</code> (déjalo en esta carpeta).</p>"
            "<p><button onclick=exportar()>Exportar aprobación</button></p>" + "".join(filas) +
            "<p><button onclick=exportar()>Exportar aprobación</button></p><script>function exportar(){"
            "const a=[...document.querySelectorAll('.f')].map(d=>({sha:d.dataset.sha,aprobada:d.querySelector('input').checked}));"
            "const b=new Blob([JSON.stringify({version:1,exportado:new Date().toISOString(),items:a},null,1)],{type:'application/json'});"
            "const l=document.createElement('a');l.href=URL.createObjectURL(b);l.download='aprobacion.json';l.click();}</script>",
            encoding="utf-8")

    # ------------------------------------------------------------------
    def _aplicar(self, clas, salida: Path, o):
        for k in ("course", "out", "aprobacion"):
            if not o.get(k):
                raise CommandError(f"--aplicar requiere --{k}")
        res = json.loads((salida / "resultado.json").read_text(encoding="utf-8"))
        aprob = {a["sha"] for a in json.loads(Path(o["aprobacion"]).read_text(encoding="utf-8"))["items"] if a["aprobada"]}
        items = {x["sha"]: x for x in clas["items"]}
        src, out = Path(o["course"]), Path(o["out"])
        curso = json.loads(src.read_text(encoding="utf-8"))
        cambiados = pies = 0
        for lec in curso.get("lessons") or []:
            for r in lec.get("recursos") or []:
                meta = r.get("meta") or {}
                h = meta.get("hash")
                x, e = items.get(h), res.get(h)
                if not x:
                    continue
                if x.get("pie_revisado") and meta.get("pie") != x["pie_revisado"]:
                    meta["pie_anterior"] = meta.get("pie")
                    meta["pie"] = meta["alt"] = x["pie_revisado"]
                    pies += 1
                if h not in aprob or not e or "archivo" not in e:
                    continue
                rel = lambda nombre: os.path.relpath(salida / nombre, out.parent).replace("\\", "/")
                if r.get("url"):
                    meta["url_anterior"] = r.pop("url")
                elif r.get("archivo_local"):
                    meta.setdefault("archivo_anterior", r["archivo_local"])
                r["archivo_local"] = rel(e["archivo"])
                meta.update({"ancho": e["ancho"], "alto": e["alto"], "ext": "png",
                             "mejora": {"tipo": e["tipo"], "pasos": e["pasos"], "ssim": e.get("ssim")}})
                if e.get("rotulos"):
                    meta["rotulos"] = e["rotulos"]
                    meta["rotulos_origen"] = "ocr_revisado"
                    r["archivo_base_sin_texto"] = rel(e["base"])
                r["meta"] = meta
                cambiados += 1
        if out.parent.resolve() != src.parent.resolve():
            for lec in curso.get("lessons") or []:
                for r in lec.get("recursos") or []:
                    a = r.get("archivo_local")
                    if a and not (salida.resolve() / Path(a).name).exists() and (src.parent / a).exists():
                        r["archivo_local"] = os.path.relpath(src.parent / a, out.parent).replace("\\", "/")
        out.write_text(json.dumps(curso, ensure_ascii=False, indent=2), encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(f"{out}: {cambiados} recursos con la imagen mejorada; {pies} pies corregidos"))
