"""Muestreo de voces de ElevenLabs con escucha a ciegas (casting y ajustes).

Sintetiza la matriz voz × variante de ajustes sobre los MISMOS fragmentos de guion y arma
una hoja ``escucha.html`` con etiquetas aleatorias (la clave queda aparte en ``clave.json``).
Quien escucha califica cada muestra de 1 a 5 y descarga ``calificaciones.json``; con
``--resultado`` el comando muestra el ranking por voz y variante.

    # 1. Casting: 4-5 voces × 3 fragmentos (B «tú», A4 «usted», una «Cómo funciona…»)
    python manage.py muestras_voz --voces "Ana=abc123,Luis=def456" \\
        --fragmento "out/audio/b/b_bd.json::Velocidad" --fragmento "out/audio/a4/a4_bd.json::Tabla" \\
        --fragmento "out/audio/b/b_bd.json::Cómo funciona" --chars 1500 --out out/audio/muestras/casting
    # 2. Ajustes sobre las 2 mejores (variantes en JSON)
    python manage.py muestras_voz --voces "Ana=abc123" --variantes out/audio/muestras/variantes.json \\
        --fragmento "out/audio/b/b_bd.json::Velocidad" --out out/audio/muestras/ajustes
    # 3. Ranking
    python manage.py muestras_voz --out out/audio/muestras/casting --resultado calificaciones.json

Variantes: lista de ajustes de ``ElevenLabsTTS`` (``model``, ``stability``, ``similarity``,
``language``, ``normalizacion``, ``etiqueta``, ``seed``, ``formato``) con un ``nombre``. Sin
``--variantes`` se usa una sola: la configuración de ``.env``. Re-correr no vuelve a pagar
las muestras ya generadas (nombre por hash del texto, la voz y los ajustes).
"""
from __future__ import annotations

import html
import json
import random
import re
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.media.narration import strip_markdown
from content_pipeline.media.tts import ElevenLabsTTS, TTSError, audio_hash, mp3_duracion_seg, usd_por_1k

CRITERIOS = [
    ("claridad", "Claridad"),
    ("acento", "Acento chileno"),
    ("cifras", "Cifras y siglas"),
    ("tono", "Tono de instructor"),
    ("naturalidad", "Naturalidad"),
]


def recortar(texto: str, max_chars: int) -> str:
    """Primeras oraciones completas hasta ``max_chars``."""
    texto = re.sub(r"\s+", " ", texto or "").strip()
    if len(texto) <= max_chars:
        return texto
    corte = texto[:max_chars]
    fin = max(corte.rfind(". "), corte.rfind("? "), corte.rfind("! "))
    return corte[: fin + 1] if fin > max_chars // 3 else corte


def cargar_fragmento(spec: str, max_chars: int) -> dict:
    """``archivo.json::texto del nombre`` → ``{id, curso, leccion, texto}`` (guion o texto limpio)."""
    if "::" not in spec:
        raise CommandError(f"Fragmento «{spec}»: usa archivo.json::parte del nombre de la lección.")
    archivo, buscar = spec.split("::", 1)
    ruta = Path(archivo)
    if not ruta.exists():
        raise CommandError(f"No existe {ruta}.")
    data = json.loads(ruta.read_text(encoding="utf-8"))
    codigo = ((data.get("manifest") or {}).get("curso") or {}).get("codigo", ruta.stem)
    for lesson in data.get("lessons") or []:
        if lesson.get("tipo") == "texto" and buscar.lower() in (lesson.get("nombre") or "").lower():
            fuente = (lesson.get("transcripcion") or "").strip() or strip_markdown(lesson.get("contenido") or "")
            texto = recortar(fuente, max_chars)
            if texto:
                return {"curso": codigo, "leccion": lesson.get("nombre"), "texto": texto,
                        "guion": bool((lesson.get("transcripcion") or "").strip())}
    raise CommandError(f"No hay lección de texto con «{buscar}» en {ruta}.")


def parse_voces(spec: str) -> list[tuple[str, str]]:
    voces = []
    for parte in (spec or "").split(","):
        parte = parte.strip()
        if not parte:
            continue
        nombre, _, vid = parte.partition("=")
        voces.append((nombre.strip(), vid.strip()) if vid else (parte, parte))
    if not voces:
        raise CommandError("Indica --voces «Nombre=voice_id,…».")
    return voces


class Command(BaseCommand):
    help = "Muestras de voz de ElevenLabs (voz × ajustes) con hoja de escucha a ciegas."

    def add_arguments(self, parser):
        parser.add_argument("--voces", default="", help="«Nombre=voice_id,…» (o solo ids).")
        parser.add_argument("--variantes", default=None, help="JSON con la lista de ajustes a probar.")
        parser.add_argument("--fragmento", action="append", default=[],
                            help="archivo.json::parte del nombre de la lección (repetible).")
        parser.add_argument("--chars", type=int, default=1500, help="Largo de cada fragmento (default 1500).")
        parser.add_argument("--out", required=True, help="Carpeta de salida (mp3, clave.json, escucha.html).")
        parser.add_argument("--solo-estimar", action="store_true", help="Solo informa caracteres y costo.")
        parser.add_argument("--resultado", default=None,
                            help="calificaciones.json exportado de la hoja: muestra el ranking.")
        parser.add_argument("--semilla", type=int, default=2026, help="Orden aleatorio de las muestras.")

    def handle(self, *args, **o):
        out = Path(o["out"])
        if o["resultado"]:
            return self._ranking(out, Path(o["resultado"]))
        voces = parse_voces(o["voces"])
        variantes = [{"nombre": "env"}]
        if o["variantes"]:
            variantes = json.loads(Path(o["variantes"]).read_text(encoding="utf-8"))
            if not isinstance(variantes, list) or not variantes:
                raise CommandError("--variantes debe ser una lista JSON de ajustes.")
        if not o["fragmento"]:
            raise CommandError("Indica al menos un --fragmento.")
        fragmentos = [cargar_fragmento(f, o["chars"]) for f in o["fragmento"]]
        for k, f in enumerate(fragmentos, start=1):
            f["id"] = f"F{k}"
            if not f["guion"]:
                self.stderr.write(self.style.WARNING(
                    f"  {f['id']} «{f['leccion']}»: sin guion, se usa el texto limpio de la lección."))

        total = sum(len(f["texto"]) for f in fragmentos) * len(voces) * len(variantes)
        precio = usd_por_1k("elevenlabs") or 0
        self.stdout.write(f"{len(voces)} voces × {len(variantes)} variantes × {len(fragmentos)} fragmentos = "
                          f"{len(voces) * len(variantes) * len(fragmentos)} muestras · ~{total:,} caracteres "
                          f"(~US${total / 1000 * precio:,.2f}, tope sin descontar las ya generadas).")
        if o["solo_estimar"]:
            return

        out.mkdir(parents=True, exist_ok=True)
        rng = random.Random(o["semilla"])
        muestras: list[dict] = []
        nuevas = 0
        for vnombre, vid in voces:
            for var in variantes:
                ajustes = {k: v for k, v in var.items() if k not in ("nombre", "model")}
                try:
                    tts = ElevenLabsTTS(voice_id=vid, model=var.get("model") or None, ajustes=ajustes)
                except TTSError as exc:
                    raise CommandError(str(exc)) from exc
                for f in fragmentos:
                    h = audio_hash(f["texto"], tts)
                    archivo = out / f"{h}.mp3"
                    if not archivo.exists():
                        self.stdout.write(f"  {vnombre} · {var.get('nombre', '?')} · {f['id']} …")
                        try:
                            archivo.write_bytes(tts.synthesize(f["texto"]))
                        except TTSError as exc:
                            raise CommandError(f"{vnombre}/{f['id']}: {exc}") from exc
                        nuevas += 1
                    muestras.append({"archivo": archivo.name, "voz": vnombre, "voice_id": vid,
                                     "variante": var.get("nombre") or json.dumps(var, ensure_ascii=False),
                                     "firma": tts.firma, "fragmento": f["id"],
                                     "duracion_seg": mp3_duracion_seg(archivo.read_bytes())})
        etiquetas = rng.sample(range(100, 1000), len(muestras))
        for m, e in zip(muestras, etiquetas):
            m["etiqueta"] = f"M{e}"
        (out / "clave.json").write_text(json.dumps({"fragmentos": fragmentos, "muestras": muestras},
                                                   ensure_ascii=False, indent=2), encoding="utf-8")
        (out / "escucha.html").write_text(self._html(fragmentos, muestras, rng), encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(
            f"{len(muestras)} muestras ({nuevas} nuevas) → {out / 'escucha.html'} "
            f"(la clave va aparte en clave.json: no la abras antes de calificar)."))

    # ------------------------------------------------------------------
    def _html(self, fragmentos, muestras, rng) -> str:
        bloques = []
        for f in fragmentos:
            propias = [m for m in muestras if m["fragmento"] == f["id"]]
            rng.shuffle(propias)
            filas = []
            for m in propias:
                selects = "".join(
                    f'<label>{html.escape(titulo)} <select data-m="{m["etiqueta"]}" data-c="{c}">'
                    f'<option value=""></option>' + "".join(f"<option>{n}</option>" for n in range(1, 6))
                    + "</select></label>" for c, titulo in CRITERIOS)
                filas.append(
                    f'<div class="m"><b>{m["etiqueta"]}</b><audio controls preload="none" '
                    f'src="{html.escape(m["archivo"])}"></audio><div class="c">{selects}</div>'
                    f'<input data-m="{m["etiqueta"]}" data-c="comentario" placeholder="Comentario"></div>')
            bloques.append(
                f'<section><h2>{f["id"]} · {html.escape(f["curso"])} · {html.escape(f["leccion"] or "")}</h2>'
                f'<details><summary>Texto leído</summary><p>{html.escape(f["texto"])}</p></details>'
                + "".join(filas) + "</section>")
        return """<!doctype html><html lang="es"><meta charset="utf-8"><title>Escucha a ciegas</title>
<style>body{font:15px system-ui;max-width:980px;margin:24px auto;padding:0 16px;color:#222}
section{border:1px solid #ddd;border-radius:8px;padding:12px 16px;margin:16px 0}
.m{display:grid;grid-template-columns:60px 320px 1fr;gap:8px;align-items:center;padding:8px 0;border-top:1px solid #eee}
.m input{grid-column:2/4;padding:4px}.c label{margin-right:10px;font-size:13px;white-space:nowrap}
button{padding:8px 14px;font-size:15px}</style>
<h1>Escucha a ciegas</h1><p>Califica cada muestra de 1 (mal) a 5 (excelente) con audífonos. Las etiquetas
son aleatorias: no sabes qué voz o ajuste es cada una. Lo que marcas se guarda en este navegador;
al terminar, descarga las calificaciones.</p>
<button id="bajar">Descargar calificaciones.json</button>
""" + "".join(bloques) + """
<script>
const K='escucha:'+location.pathname;const s=JSON.parse(localStorage.getItem(K)||'{}');
document.querySelectorAll('[data-m]').forEach(el=>{const v=(s[el.dataset.m]||{})[el.dataset.c];if(v!==undefined)el.value=v;
el.addEventListener('change',()=>{(s[el.dataset.m]=s[el.dataset.m]||{})[el.dataset.c]=el.value;localStorage.setItem(K,JSON.stringify(s));});});
document.getElementById('bajar').onclick=()=>{const filas=Object.entries(s).map(([e,v])=>({etiqueta:e,...v}));
const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(filas,null,2)],{type:'application/json'}));
a.download='calificaciones.json';a.click();};
</script></html>"""

    def _ranking(self, out: Path, archivo: Path):
        if not archivo.is_absolute() and not archivo.exists():
            archivo = out / archivo
        clave = json.loads((out / "clave.json").read_text(encoding="utf-8"))
        notas = {n["etiqueta"]: n for n in json.loads(archivo.read_text(encoding="utf-8"))}
        grupos: dict[tuple[str, str], dict[str, list[float]]] = {}
        comentarios: dict[tuple[str, str], list[str]] = {}
        for m in clave["muestras"]:
            n = notas.get(m["etiqueta"])
            if not n:
                continue
            g = grupos.setdefault((m["voz"], m["variante"]), {c: [] for c, _ in CRITERIOS})
            for c, _ in CRITERIOS:
                if str(n.get(c, "")).strip():
                    g[c].append(float(n[c]))
            if n.get("comentario"):
                comentarios.setdefault((m["voz"], m["variante"]), []).append(f"{m['fragmento']}: {n['comentario']}")
        if not grupos:
            raise CommandError("Las calificaciones no coinciden con ninguna muestra de clave.json.")
        filas = []
        for (voz, var), g in grupos.items():
            prom = {c: (sum(v) / len(v) if v else 0.0) for c, v in g.items()}
            filas.append((sum(prom.values()) / len(prom), voz, var, prom))
        filas.sort(reverse=True)
        self.stdout.write(f"{'Voz':<18}{'Variante':<22}{'Total':>6}  " + "  ".join(f"{t[:9]:>9}" for _, t in CRITERIOS))
        for total, voz, var, prom in filas:
            self.stdout.write(f"{voz[:17]:<18}{var[:21]:<22}{total:>6.2f}  "
                              + "  ".join(f"{prom[c]:>9.2f}" for c, _ in CRITERIOS))
            for com in comentarios.get((voz, var), []):
                self.stdout.write(f"    · {com}")
        ganador = filas[0]
        self.stdout.write(self.style.SUCCESS(f"Mejor: {ganador[1]} · {ganador[2]} ({ganador[0]:.2f})."))
