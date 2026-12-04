"""Vuelve a renderizar las láminas SVG de un curso HTML (C, D) con un motor de navegador.

Las láminas de ``build_curso_html`` se rasterizaban con PyMuPDF: fuente serif de
reemplazo, la lámina de señales rota (PARE, Ceda el paso) y rótulos cortados en el
borde. Este comando las vuelve a dibujar con Chrome/Edge headless
(``curso_html.rasterizar_svg(motor="chrome")``, margen de 2 % alrededor del
``viewBox``) y reemplaza **por ``clave``** el archivo de cada recurso de lámina en el
JSON del curso. No usa IA ni toca la BD.

- La lámina de cada recurso se reconoce reproduciendo el render anterior (PyMuPDF,
  sin margen): su ``clave`` es ``F-`` + sha1 del PNG. La ``clave`` **no cambia**, así
  los marcadores ``{{figura:…}}`` del texto siguen valiendo: el texto de las lecciones
  no se toca.
- Cada recurso reemplazado queda con ``archivo_local`` nuevo, ``meta.hash`` nuevo,
  ``meta.render`` y ``url`` vacía, para que ``publish_media`` suba el PNG nuevo.

    python manage.py rerender_laminas --html out/cd/zip/Curso-Licencia-Clase-C.html \
        --course out/c/c_pub.json --out out/c/c_rerender.json

Después: ``publish_media --file <out> --storage s3`` e ``import_course``.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.processors import curso_html as H


def clave_de(png: bytes) -> str:
    return "F-" + hashlib.sha1(png).hexdigest()[:10]


def rerender(curso: dict, svgs: dict[str, str], *, motor: str = "chrome", escala: float = 2.0,
             carpeta: Path, prefijo: str, escribir: bool = True, rotulos: bool = False) -> dict:
    """Reemplaza en ``curso`` (in place) los recursos de lámina. Devuelve el informe.

    ``carpeta``: dónde se escriben los PNG; ``prefijo``: ruta relativa (al JSON de
    salida) que queda en ``archivo_local``.
    """
    efectivo = H.motor_lamina(motor)
    if motor == "chrome" and efectivo != "chrome":
        raise CommandError("No hay Chrome ni Edge instalados (o define LAMINAS_NAVEGADOR).")
    # clave anterior → lámina
    por_clave: dict[str, str] = {}
    for k, svg in svgs.items():
        por_clave[clave_de(H.rasterizar_svg(svg, motor="pymupdf", margen=0))] = k

    recursos = [(l, r) for l in curso.get("lessons", []) for r in (l.get("recursos") or [])
                if r.get("tipo") == "imagen" and r.get("clave") in por_clave]
    nuevas: dict[str, dict] = {}
    for k in sorted({por_clave[r["clave"]] for _, r in recursos}):
        png = H.rasterizar_svg(svgs[k], escala=escala, motor=efectivo)
        h = hashlib.sha1(png).hexdigest()
        nombre = f"{h[:16]}.png"
        if escribir:
            carpeta.mkdir(parents=True, exist_ok=True)
            (carpeta / nombre).write_bytes(png)
        nuevas[k] = {"hash": h, "archivo": f"{prefijo}/{nombre}", "bytes": len(png)}
        if rotulos:
            # Capa interactiva: los textos que no son parte de una señal salen de la imagen
            # y van a meta.rotulos; la base se dibuja con el mismo encuadre (mismo margen).
            rot, quitar = H.rotulos_svg(svgs[k])
            if rot:
                base = H.rasterizar_svg(H.svg_sin_textos(svgs[k], quitar), escala=escala, motor=efectivo)
                nb = f"{hashlib.sha1(base).hexdigest()[:16]}.png"
                if escribir:
                    (carpeta / nb).write_bytes(base)
                nuevas[k].update(rotulos=rot, base=f"{prefijo}/{nb}")

    detalle = []
    for l, r in recursos:
        k = por_clave[r["clave"]]
        n = nuevas[k]
        antes = r.get("archivo_local") or r.get("url") or ""
        r["archivo_local"] = n["archivo"]
        r["url"] = ""
        r["meta"] = {**(r.get("meta") or {}), "hash": n["hash"], "ext": "png", "render": efectivo,
                     "margen": H.MARGEN_LAMINA, "lamina": k}
        if n.get("rotulos"):
            r["meta"]["rotulos"] = n["rotulos"]
            r["archivo_base_sin_texto"] = n["base"]
            r["meta"].pop("base_sin_texto", None)          # la URL la pone publish_media
        detalle.append({"leccion": l.get("nombre"), "clave": r["clave"], "lamina": k,
                        "antes": antes, "ahora": n["archivo"]})
    usadas = {d["lamina"] for d in detalle}
    return {"motor": efectivo, "laminas_svg": len(svgs), "laminas_usadas": len(usadas),
            "laminas_sin_recurso": sorted(set(svgs) - usadas), "recursos": len(detalle),
            "detalle": detalle, "archivos": nuevas}


def _render(svg: str, *, escala: float, motor: str, carpeta: Path, prefijo: str, rotulos: bool) -> dict:
    png = H.rasterizar_svg(svg, escala=escala, motor=motor)
    h = hashlib.sha1(png).hexdigest()
    carpeta.mkdir(parents=True, exist_ok=True)
    (carpeta / f"{h[:16]}.png").write_bytes(png)
    n = {"hash": h, "archivo": f"{prefijo}/{h[:16]}.png"}
    if rotulos:
        rot, quitar = H.rotulos_svg(svg)
        if rot:
            base = H.rasterizar_svg(H.svg_sin_textos(svg, quitar), escala=escala, motor=motor)
            nb = f"{hashlib.sha1(base).hexdigest()[:16]}.png"
            (carpeta / nb).write_bytes(base)
            n.update(rotulos=rot, base=f"{prefijo}/{nb}")
    return n


def redibujar(curso: dict, svg_dir: Path, *, motor: str = "chrome", escala: float = 2.0, carpeta: Path,
              prefijo: str, rotulos: bool = True) -> dict:
    """Láminas redibujadas a mano: ``<svg_dir>/<meta.lamina>.svg`` reemplaza el dibujo del recurso
    (misma ``clave``; ``url`` → ``meta.url_anterior``). ``divisiones.json`` reparte una lámina en
    varias figuras, una por elemento (como las señales): marcador → figuras + ``**Nombre.**``."""
    import re

    efectivo = H.motor_lamina(motor)
    if motor == "chrome" and efectivo != "chrome":
        raise CommandError("No hay Chrome ni Edge instalados (o define LAMINAS_NAVEGADOR).")
    div_path = svg_dir / "divisiones.json"
    divisiones = {k: v for k, v in (json.loads(div_path.read_text(encoding="utf-8")) if div_path.exists() else {}).items()
                  if not k.startswith("_")}
    cache: dict[str, dict] = {}

    def render(nombre: str) -> dict:
        if nombre not in cache:
            svg = (svg_dir / f"{nombre}.svg").read_text(encoding="utf-8")
            cache[nombre] = _render(svg, escala=escala, motor=efectivo, carpeta=carpeta, prefijo=prefijo, rotulos=rotulos)
        return cache[nombre]

    hechos, divididos = [], []
    for lec in curso.get("lessons") or []:
        nuevos = []
        for r in lec.get("recursos") or []:
            m = r.get("meta") or {}
            k = m.get("lamina")
            if r.get("tipo") != "imagen" or not k:
                nuevos.append(r)
                continue
            if k in divisiones:
                d, bloques = divisiones[k], []
                for i, p in enumerate(d["partes"], start=1):
                    n = render(p["svg"])
                    clave = f"{r['clave']}-{i}"
                    nuevos.append({"tipo": "imagen", "rol": "figura", "clave": clave, "orden": r.get("orden"), "titulo": "",
                                   "archivo_local": n["archivo"], "url": "",
                                   "meta": {"pie": p["nombre"], "alt": p["nombre"], "origen": "html", "hash": n["hash"],
                                            "ext": "png", "render": efectivo, "lamina": p["svg"], "division": k,
                                            "senal": {"nombre": p["nombre"].upper()}}})
                    bloques.append(f"{{{{figura:{clave}}}}}\n\n**{p['nombre'].upper()}.**")
                texto = (d.get("texto") + "\n\n") if d.get("texto") else ""
                lec["contenido"] = lec["contenido"].replace(f"{{{{figura:{r['clave']}}}}}", texto + "\n\n".join(bloques))
                divididos.append({"leccion": lec.get("nombre"), "clave": r["clave"], "partes": len(d["partes"])})
                continue
            if not (svg_dir / f"{k}.svg").exists():
                nuevos.append(r)
                continue
            n = render(k)
            if r.get("url"):
                m["url_anterior"] = r["url"]
            r["url"] = ""
            r["archivo_local"] = n["archivo"]
            m.update({"hash": n["hash"], "ext": "png", "render": efectivo, "margen": H.MARGEN_LAMINA, "redibujada": True})
            m.pop("base_sin_texto", None)
            m.pop("rotulos", None)
            r.pop("archivo_base_sin_texto", None)
            if n.get("rotulos"):
                m["rotulos"] = n["rotulos"]
                r["archivo_base_sin_texto"] = n["base"]
            r["meta"] = m
            nuevos.append(r)
            hechos.append({"leccion": lec.get("nombre"), "clave": r["clave"], "lamina": k, "rotulos": len(n.get("rotulos") or [])})
        if "recursos" in lec:
            lec["recursos"] = nuevos
    return {"motor": efectivo, "redibujadas": hechos, "divididas": divididos}


class Command(BaseCommand):
    help = "Re-renderiza con Chrome/Edge las láminas SVG de un curso HTML y las reemplaza por clave en el JSON."

    def add_arguments(self, parser):
        parser.add_argument("--html", help="Curso HTML de origen (out/cd/zip/…).")
        parser.add_argument("--svg-dir", help="Láminas redibujadas (<meta.lamina>.svg + divisiones.json), "
                                              "p. ej. content_pipeline/laminas; reemplaza a --html.")
        parser.add_argument("--course", required=True, help="JSON del curso (publicado o no).")
        parser.add_argument("--out", required=True, help="JSON de salida.")
        parser.add_argument("--motor", default="chrome", choices=["chrome", "auto", "pymupdf"])
        parser.add_argument("--escala", type=float, default=2.0)
        parser.add_argument("--rotulos", action="store_true",
                            help="Capa interactiva: rótulos (meta.rotulos) + imagen sin esos textos (archivo_base_sin_texto).")
        parser.add_argument("--dry-run", action="store_true", help="Solo informa; no escribe PNG ni JSON.")

    def handle(self, *args, **o):
        src, out = Path(o["course"]), Path(o["out"])
        if not src.is_file():
            raise CommandError(f"No existe {src}")
        if out.resolve() == src.resolve():
            raise CommandError("--out debe ser distinto de --course (el original se conserva).")
        curso = copy.deepcopy(json.loads(src.read_text(encoding="utf-8")))
        codigo = (curso.get("manifest", {}).get("curso", {}).get("codigo") or "X").strip()
        prefijo = f"figuras_{codigo}"
        if o.get("svg_dir"):
            prefijo = f"{out.stem}_laminas"
            info = redibujar(curso, Path(o["svg_dir"]), motor=o["motor"], escala=o["escala"],
                             carpeta=out.parent / prefijo, prefijo=prefijo, rotulos=o["rotulos"])
            for d in info["redibujadas"]:
                self.stdout.write(f"  {d['lamina']:<12} {d['clave']}  rótulos: {d['rotulos']}  ({d['leccion']})")
            for d in info["divididas"]:
                self.stdout.write(f"  dividida {d['clave']} en {d['partes']} figuras ({d['leccion']})")
            curso.setdefault("revision_humana", []).append({
                "tipo": "redibujar_laminas", "svg_dir": str(o["svg_dir"]), "motor": info["motor"],
                "redibujadas": len(info["redibujadas"]), "divididas": len(info["divididas"])})
            out.write_text(json.dumps(curso, ensure_ascii=False, indent=2), encoding="utf-8")
            self.stdout.write(self.style.SUCCESS(
                f"Escrito {out}: {len(info['redibujadas'])} redibujadas, {len(info['divididas'])} divididas"))
            return
        if not o.get("html"):
            raise CommandError("Falta --html (o --svg-dir).")
        datos = H.extraer(o["html"])
        info = rerender(curso, datos["svg"], motor=o["motor"], escala=o["escala"],
                        carpeta=out.parent / prefijo, prefijo=prefijo, escribir=not o["dry_run"],
                        rotulos=o["rotulos"])
        self.stdout.write(f"Motor: {info['motor']} | láminas en el HTML: {info['laminas_svg']} | "
                          f"usadas en el curso: {info['laminas_usadas']} | recursos reemplazados: {info['recursos']}")
        if o["rotulos"]:
            con = {k: len(v.get("rotulos") or []) for k, v in info["archivos"].items() if v.get("rotulos")}
            self.stdout.write(f"Rótulos: {len(con)} láminas, {sum(con.values())} textos -> capa")
        if info["laminas_sin_recurso"]:
            self.stdout.write(self.style.WARNING(
                "Láminas sin recurso en el JSON: " + ", ".join(info["laminas_sin_recurso"])))
        for d in info["detalle"]:
            self.stdout.write(f"  {d['lamina']:<12} {d['clave']}  {d['antes']} -> {d['ahora']}")
        if o["dry_run"]:
            self.stdout.write("(dry-run: no se escribió nada)")
            return
        curso.setdefault("revision_humana", []).append({
            "tipo": "rerender_laminas", "motor": info["motor"], "margen": H.MARGEN_LAMINA,
            "html": str(o["html"]), "recursos": info["recursos"], "laminas": sorted(info["archivos"]),
        })
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(curso, ensure_ascii=False, indent=2), encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(f"Escrito {out}"))
