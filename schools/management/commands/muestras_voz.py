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
    # 3. Hoja para auditores por correo (un solo HTML con el audio adentro, pensada para el teléfono)
    python manage.py muestras_voz --out out/audio/muestras/casting --exportar out/audio/muestras/casting_auditores.html
    # 4. Ranking (uno o varios auditores: calificaciones.json o el texto del correo pegado en un .txt)
    python manage.py muestras_voz --out out/audio/muestras/casting --resultado ana.txt luis.txt calificaciones.json

Variantes: lista de ajustes de ``ElevenLabsTTS`` (``model``, ``stability``, ``similarity``,
``language``, ``normalizacion``, ``etiqueta``, ``seed``, ``formato``) con un ``nombre``. Sin
``--variantes`` se usa una sola: la configuración de ``.env``. Re-correr no vuelve a pagar
las muestras ya generadas (nombre por hash del texto, la voz y los ajustes).
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import random
import re
import shutil
import subprocess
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


CABECERA_CORREO = "CASTING AUTOTEST v1"


def leer_calificaciones(texto: str) -> tuple[str, list[dict]]:
    """Calificaciones de un auditor: el JSON de la hoja o el texto del correo.

    Correo: líneas ``M221;5;4;5;4;5;comentario`` (criterios en el orden de ``CRITERIOS``;
    vacío = sin nota) y ``Auditor: nombre``. Tolera citas del cliente de correo (``> ``).
    """
    texto = (texto or "").lstrip("\ufeff")
    try:
        datos = json.loads(texto)
    except ValueError:
        datos = None
    if isinstance(datos, dict):
        return str(datos.get("auditor") or ""), list(datos.get("notas") or [])
    if isinstance(datos, list):
        return "", datos
    auditor, filas = "", []
    for linea in texto.splitlines():
        linea = linea.strip().lstrip(">").strip()
        m = re.match(r"(?i)^auditor\s*:\s*(.+)$", linea)
        if m:
            auditor = m.group(1).strip()
            continue
        m = re.match(r"^(M\d+);(.*)$", linea)
        if not m:
            continue
        partes = m.group(2).split(";")
        fila = {"etiqueta": m.group(1)}
        for (c, _), v in zip(CRITERIOS, partes):
            if v.strip() in {"1", "2", "3", "4", "5"}:
                fila[c] = v.strip()
        comentario = ";".join(partes[len(CRITERIOS):]).strip()
        if comentario:
            fila["comentario"] = comentario
        filas.append(fila)
    if not filas:
        raise CommandError("No encontré calificaciones (ni JSON ni líneas «M123;…» del correo).")
    return auditor, filas


def comprimir_mp3(origen: Path, destino: Path, kbps: int) -> bytes:
    """MP3 mono a ``kbps`` (voz): achica ~3× para que la hoja quepa en un correo."""
    if not destino.exists():
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise CommandError("--exportar necesita ffmpeg en el PATH para comprimir el audio.")
        destino.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", str(origen), "-ac", "1", "-ar", "24000",
                        "-b:a", f"{kbps}k", str(destino)], check=True)
    return destino.read_bytes()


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
        parser.add_argument("--resultado", nargs="+", default=None,
                            help="Uno o varios archivos de calificaciones (calificaciones.json o el texto del "
                                 "correo en un .txt): muestra el ranking sumando a todos los auditores.")
        parser.add_argument("--exportar", default=None,
                            help="Arma UN HTML autocontenido para auditores (audio comprimido adentro, "
                                 "pensado para el teléfono, con envío de notas por correo) desde clave.json.")
        parser.add_argument("--correo", default="contacto@auto-test.cl",
                            help="Destinatario del botón «Enviar por correo» de --exportar.")
        parser.add_argument("--kbps", type=int, default=48,
                            help="Bitrate del audio en --exportar (mono; default 48).")
        parser.add_argument("--semilla", type=int, default=2026, help="Orden aleatorio de las muestras.")

    def handle(self, *args, **o):
        out = Path(o["out"])
        if o["resultado"]:
            archivos = [o["resultado"]] if isinstance(o["resultado"], str) else o["resultado"]
            return self._ranking(out, [Path(a) for a in archivos])
        if o["exportar"]:
            return self._exportar(out, Path(o["exportar"]), o["correo"], o["kbps"], o["semilla"])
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

    def _ranking(self, out: Path, archivos: list[Path]):
        clave = json.loads((out / "clave.json").read_text(encoding="utf-8"))
        hojas: list[tuple[str, dict]] = []
        for archivo in archivos:
            if not archivo.is_absolute() and not archivo.exists():
                archivo = out / archivo
            if not archivo.exists():
                raise CommandError(f"No existe {archivo}.")
            auditor, filas = leer_calificaciones(archivo.read_text(encoding="utf-8"))
            hojas.append((auditor or archivo.stem, {n["etiqueta"]: n for n in filas}))
        self.stdout.write(f"{len(hojas)} auditor(es): {', '.join(a for a, _ in hojas)}")
        grupos: dict[tuple[str, str], dict[str, list[float]]] = {}
        comentarios: dict[tuple[str, str], list[str]] = {}
        for auditor, notas in hojas:
            for m in clave["muestras"]:
                n = notas.get(m["etiqueta"])
                if not n:
                    continue
                g = grupos.setdefault((m["voz"], m["variante"]), {c: [] for c, _ in CRITERIOS})
                for c, _ in CRITERIOS:
                    if str(n.get(c, "")).strip():
                        g[c].append(float(n[c]))
                if n.get("comentario"):
                    comentarios.setdefault((m["voz"], m["variante"]), []).append(
                        f"{m['fragmento']} ({auditor}): {n['comentario']}")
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


    # ------------------------------------------------------------------
    def _exportar(self, out: Path, destino: Path, correo: str, kbps: int, semilla: int):
        ruta_clave = out / "clave.json"
        if not ruta_clave.exists():
            raise CommandError(f"No existe {ruta_clave}: genera primero las muestras.")
        clave = json.loads(ruta_clave.read_text(encoding="utf-8"))
        fragmentos, muestras = clave["fragmentos"], clave["muestras"]
        rng = random.Random(semilla)
        cache = out / f"movil_{kbps}k"
        audio, total = {}, 0
        for m in muestras:
            datos = comprimir_mp3(out / m["archivo"], cache / m["archivo"], kbps)
            total += len(datos)
            audio[m["etiqueta"]] = "data:audio/mpeg;base64," + base64.b64encode(datos).decode("ascii")
        orden = []
        for f in fragmentos:
            propias = [m["etiqueta"] for m in muestras if m["fragmento"] == f["id"]]
            rng.shuffle(propias)
            orden.append({"id": f["id"], "curso": f["curso"], "leccion": f.get("leccion") or "",
                          "texto": f["texto"], "muestras": propias})
        hoja_id = hashlib.sha1(json.dumps([m["etiqueta"] for m in muestras]).encode()).hexdigest()[:10]
        datos = {"id": hoja_id, "correo": correo, "cabecera": CABECERA_CORREO,
                 "criterios": [{"c": c, "t": tt} for c, tt in CRITERIOS], "fragmentos": orden}
        pagina = (HOJA_MOVIL.replace("__DATOS__", json.dumps(datos, ensure_ascii=False).replace("</", "<\\/"))
                  .replace("__AUDIO__", json.dumps(audio)))
        destino.parent.mkdir(parents=True, exist_ok=True)
        destino.write_text(pagina, encoding="utf-8")
        mb = destino.stat().st_size / 1e6
        self.stdout.write(self.style.SUCCESS(
            f"{len(muestras)} muestras · audio {total / 1e6:.1f} MB ({kbps} kbps mono) → {destino} ({mb:.1f} MB)."))
        if mb > 18:
            self.stdout.write(self.style.WARNING(
                "  Pesa más de 18 MB: Gmail limita los adjuntos a 25 MB (≈18 MB reales). Baja --kbps o "
                "comparte un enlace."))


# Hoja para auditores (teléfono primero). __DATOS__ y __AUDIO__ los rellena ``_exportar``.
HOJA_MOVIL = r"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>AutoTest · Escucha de voces</title>
<style>
:root{--azul:#1f4e8c;--borde:#d9dee7;--suave:#f4f6fa}
*{box-sizing:border-box}body{margin:0;font:16px/1.45 -apple-system,system-ui,Segoe UI,Roboto,sans-serif;color:#1b1f27;background:#fff}
header{position:sticky;top:0;z-index:5;background:#fff;border-bottom:1px solid var(--borde);padding:10px 16px calc(10px) 16px}
header b{font-size:15px}.barra{height:6px;background:var(--suave);border-radius:3px;margin-top:6px;overflow:hidden}
.barra i{display:block;height:100%;background:var(--azul);width:0;transition:width .2s}
main{max-width:640px;margin:0 auto;padding:12px 16px 40px}
h1{font-size:20px;margin:8px 0}h2{font-size:17px;margin:28px 0 4px}
.nota{background:var(--suave);border-radius:10px;padding:10px 12px;font-size:15px}
details{margin:6px 0 10px}summary{color:var(--azul);cursor:pointer;padding:6px 0}
details p{font-size:14px;color:#444;background:var(--suave);padding:10px;border-radius:8px}
.m{border:1px solid var(--borde);border-radius:12px;padding:12px;margin:12px 0}
.m.ok{border-color:#2e7d32}.m h3{margin:0 0 8px;font-size:16px;display:flex;justify-content:space-between}
.m h3 span{font-weight:400;font-size:13px;color:#2e7d32}
audio{width:100%;margin-bottom:6px}
.cr{margin:10px 0 0}.cr div{font-size:14px;margin-bottom:4px}
.es{display:grid;grid-template-columns:repeat(5,1fr);gap:6px}
.es label{position:relative}.es input{position:absolute;opacity:0;inset:0}
.es span{display:block;text-align:center;padding:10px 0;border:1px solid var(--borde);border-radius:8px;font-weight:600;min-height:44px}
.es input:checked+span{background:var(--azul);border-color:var(--azul);color:#fff}
.es input:focus-visible+span{outline:2px solid var(--azul);outline-offset:2px}
textarea,input[type=text]{width:100%;font:inherit;padding:10px;border:1px solid var(--borde);border-radius:8px;margin-top:10px}
textarea{min-height:56px}
.envio{border-top:2px solid var(--azul);margin-top:28px;padding-top:12px}
button{display:block;width:100%;font:inherit;font-weight:600;padding:14px;margin:10px 0;border-radius:10px;border:1px solid var(--azul);background:#fff;color:var(--azul)}
button.prim{background:var(--azul);color:#fff}
#aviso{font-size:14px;color:#2e7d32;min-height:20px}
</style></head><body>
<header><b>Escucha de voces · AutoTest</b> <span id="cuenta"></span><div class="barra"><i id="prog"></i></div></header>
<main>
<h1>Elige la voz de los cursos</h1>
<div class="nota">Vas a escuchar la misma lectura con distintas voces. Las etiquetas (M123…) son al azar: nadie sabe
qué voz es cuál. Usa <b>audífonos</b>, escucha al menos 30 segundos de cada una y califica de <b>1</b> (mal) a <b>5</b>
(excelente). Lo que marcas queda guardado en este teléfono aunque cierres la página. Al final, toca
<b>Enviar por correo</b>.</div>
<input type="text" id="auditor" placeholder="Tu nombre" autocomplete="name">
<div id="lista"></div>
<section class="envio">
<h2>Enviar</h2>
<p id="faltan" class="nota"></p>
<button class="prim" id="enviar">Enviar por correo</button>
<button id="copiar">Copiar el texto (si el correo no se abre)</button>
<button id="bajar">Descargar archivo (computador)</button>
<div id="aviso"></div>
</section>
</main>
<script>
const D=__DATOS__;const A=__AUDIO__;
const K='casting:'+D.id;let S={};try{S=JSON.parse(localStorage.getItem(K)||'{}')}catch(e){}
const guardar=()=>{try{localStorage.setItem(K,JSON.stringify(S))}catch(e){}};
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const todas=D.fragmentos.flatMap(f=>f.muestras);
let html='';D.fragmentos.forEach((f,i)=>{
 html+=`<h2>Lectura ${i+1} de ${D.fragmentos.length}</h2><details><summary>Ver el texto que se lee</summary><p>${esc(f.texto)}</p></details>`;
 f.muestras.forEach(m=>{html+=`<div class="m" id="c-${m}"><h3>${m}<span></span></h3><audio controls preload="none" src="${A[m]}"></audio>`;
  D.criterios.forEach(c=>{html+=`<div class="cr"><div>${esc(c.t)}</div><div class="es" role="radiogroup" aria-label="${esc(c.t)} ${m}">`;
   for(let n=1;n<=5;n++)html+=`<label><input type="radio" name="${m}:${c.c}" value="${n}"><span>${n}</span></label>`;
   html+='</div></div>';});
  html+=`<textarea data-m="${m}" placeholder="Comentario (opcional): cómo lee las cifras, pausas raras, si suena a aviso…"></textarea></div>`;});
});
document.getElementById('lista').innerHTML=html;
const nombre=document.getElementById('auditor');nombre.value=S._auditor||'';
nombre.addEventListener('input',()=>{S._auditor=nombre.value;guardar();});
document.querySelectorAll('input[type=radio]').forEach(r=>{const[m,c]=r.name.split(':');
 if((S[m]||{})[c]===r.value)r.checked=true;
 r.addEventListener('change',()=>{(S[m]=S[m]||{})[c]=r.value;guardar();progreso();});});
document.querySelectorAll('textarea[data-m]').forEach(t=>{const m=t.dataset.m;t.value=(S[m]||{}).comentario||'';
 t.addEventListener('input',()=>{(S[m]=S[m]||{}).comentario=t.value;guardar();});});
document.querySelectorAll('audio').forEach(a=>a.addEventListener('play',()=>document.querySelectorAll('audio').forEach(b=>{if(b!==a)b.pause();})));
const completa=m=>D.criterios.every(c=>(S[m]||{})[c.c]);
function progreso(){const hechas=todas.filter(completa).length;
 document.getElementById('cuenta').textContent=`${hechas}/${todas.length}`;
 document.getElementById('prog').style.width=(100*hechas/todas.length)+'%';
 todas.forEach(m=>{const el=document.getElementById('c-'+m);const ok=completa(m);el.classList.toggle('ok',ok);el.querySelector('h3 span').textContent=ok?'✓ completa':'';});
 const falt=todas.filter(m=>!completa(m));
 document.getElementById('faltan').textContent=falt.length?`Te faltan ${falt.length}: ${falt.join(', ')}. Puedes enviar igual.`:'¡Listo! Calificaste todas las muestras.';}
progreso();
function texto(){const l=[D.cabecera,'Auditor: '+(S._auditor||'').trim(),'Hoja: '+D.id,
 'Formato: etiqueta;'+D.criterios.map(c=>c.c).join(';')+';comentario'];
 todas.forEach(m=>{const v=S[m]||{};const com=(v.comentario||'').replace(/[;\r\n]+/g,' ').trim();
  if(!D.criterios.some(c=>v[c.c])&&!com)return;
  l.push([m,...D.criterios.map(c=>v[c.c]||''),com].join(';'));});
 return l.join('\n');}
const aviso=t=>{document.getElementById('aviso').textContent=t;};
document.getElementById('enviar').onclick=()=>{if(!(S._auditor||'').trim()){nombre.focus();aviso('Escribe tu nombre arriba antes de enviar.');return;}
 location.href='mailto:'+D.correo+'?subject='+encodeURIComponent('Escucha de voces · '+S._auditor.trim())+'&body='+encodeURIComponent(texto());};
document.getElementById('copiar').onclick=async()=>{const t=texto();
 try{await navigator.clipboard.writeText(t);aviso('Copiado. Pégalo en un correo a '+D.correo+'.');}
 catch(e){const ta=document.createElement('textarea');ta.value=t;document.body.appendChild(ta);ta.select();document.execCommand('copy');ta.remove();aviso('Copiado. Pégalo en un correo a '+D.correo+'.');}};
document.getElementById('bajar').onclick=()=>{const filas=todas.filter(m=>S[m]).map(m=>({etiqueta:m,...S[m]}));
 const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify({auditor:S._auditor||'',notas:filas},null,2)],{type:'application/json'}));
 a.download='calificaciones_'+((S._auditor||'auditor').trim().replace(/\s+/g,'_'))+'.json';a.click();};
</script></body></html>"""
