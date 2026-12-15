"""Genera el AUDIO de un curso ya generado (`generate_course`) y lo enlaza.

Toma el JSON `{manifest, lessons}`, redacta un guion locutado por lección con
Claude, lo sintetiza con el proveedor TTS configurado y escribe `transcripcion` +
`url_audio` en cada lección. No toca la base de datos: el JSON resultante se sube
luego con `import_course`.

Flujo en dos fases (recomendado, el TTS es lo caro):
  1. `--solo-guion`: redacta y audita los guiones (cifras nuevas, truncado, largo)
     → `transcripcion` + `audio_meta`. Revisar/editar antes de seguir.
  2. `--solo-audio`: sintetiza SOLO los guiones existentes y los guarda en el
     storage (`--storage local|s3`).
Sin esos flags hace ambas fases en una pasada. El JSON se guarda tras cada
lección: si algo falla a mitad, re-correr retoma donde quedó.

- El audio se nombra por contenido (``{codigo}/{sha1(guion|proveedor|voz|modelo)}.mp3``):
  re-correr no re-sintetiza y otro guion o voz genera otro archivo.
- ``audio_meta.hash_contenido`` guarda la huella del texto de la lección: si el
  texto cambió (corrección posterior), el guion queda obsoleto y se rehace.
- Las lecciones ``anexo`` (solo figuras) y las de texto muy corto no se locutan.
- ``--solo-estimar`` imprime lo pendiente (guiones, caracteres y USD aprox.) sin escribir.
- Guion y audio van por SECCIÓN (``##``/``###``) con caché compartida entre cursos
  (``--cache-dir``, def. ``out/audio/cache``: ``guiones.json`` + ``mp3/<hash>.mp3``): una
  sección igual en A2 y A3 se redacta y se sintetiza una vez. Si se edita ``transcripcion``
  a mano, el audio de esa lección se sintetiza entero (ya no calza con sus secciones).
- Control del audio: velocidad (caracteres/segundo) fuera de 11-19 ⇒ ``audio_sospechoso``
  (corte, repetición o texto inventado por la voz).
"""
from __future__ import annotations

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.exporters.json_exporter import read_json, write_json
from content_pipeline.llm.client import LLMClient, draft_model
from content_pipeline.media.narration import (
    audit_script,
    TRATAMIENTO_DEFAULT,
    VERSION_PROMPT,
    GuionCache,
    build_narration_sections,
    clave_seccion,
    secciones_locutables,
    normalizar_tratamiento,
    content_hash,
    has_findings,
    strip_markdown,
)
from content_pipeline.media.recursos import upsert_recurso
from content_pipeline.media.storage import StorageError, get_audio_storage
from content_pipeline.media.tts import (
    TTSError,
    audio_filename,
    audio_hash,
    get_tts_provider,
    mp3_duracion_seg,
    usd_por_1k,
)

# Texto locutable mínimo: por debajo (portadas, anexos de figuras) no se narra.
MIN_CHARS_LOCUTABLE = 200
# Velocidad normal de la voz en español (caracteres del guion por segundo de audio).
VELOCIDAD_MIN_CPS = 11
VELOCIDAD_MAX_CPS = 19
CACHE_DIR_DEFAULT = "out/audio/cache"


def _secciones_vigentes(script: str, meta: dict) -> list[dict] | None:
    """Secciones del guion si su unión es el guion actual (no editado a mano)."""
    secciones = meta.get("secciones") if isinstance(meta.get("secciones"), list) else None
    if not secciones or not all(isinstance(x, dict) and x.get("guion") for x in secciones):
        return None
    return secciones if "\n\n".join(x["guion"] for x in secciones).strip() == script.strip() else None


def _velocidad(script: str, duracion: int | None) -> tuple[float | None, bool]:
    if not duracion:
        return None, False
    cps = round(len(script) / duracion, 1)
    return cps, not (VELOCIDAD_MIN_CPS <= cps <= VELOCIDAD_MAX_CPS)


def _audio_actual(lesson: dict) -> dict | None:
    """Recurso de narración ya enlazado en la lección (o ``None``)."""
    for r in lesson.get("recursos") or []:
        if isinstance(r, dict) and r.get("tipo") == "audio" and (r.get("url") or "").startswith("http"):
            return r
    return None


def _motivo_omitir(lesson: dict) -> str | None:
    if lesson.get("anexo"):
        return "anexo"
    contenido = lesson.get("contenido")
    if not isinstance(contenido, str) or len(strip_markdown(contenido)) < MIN_CHARS_LOCUTABLE:
        return "texto_corto"
    return None


def _guion_obsoleto(lesson: dict, tratamiento: str | None = None) -> bool:
    """Hay guion, pero cambió el texto de la lección o (si se indica) el trato al estudiante."""
    meta = lesson.get("audio_meta") if isinstance(lesson.get("audio_meta"), dict) else {}
    if not (lesson.get("transcripcion") or "").strip():
        return False
    previo = meta.get("hash_contenido")
    if previo and previo != content_hash(lesson.get("contenido")):
        return True
    # Guion de la pipeline con un prompt anterior (sin el campo = v1). Uno escrito a mano
    # (sin hash_contenido) se respeta.
    if previo and int(meta.get("version_prompt") or 1) != VERSION_PROMPT:
        return True
    # Guiones previos al campo se redactaron en «tú».
    return bool(tratamiento) and meta.get("tratamiento", TRATAMIENTO_DEFAULT) != tratamiento


def _resumen_auditoria(lessons: list[dict], omitidas: list[dict], tratamiento: str | None = None) -> dict:
    metas = [l["audio_meta"] for l in lessons if isinstance(l.get("audio_meta"), dict)]
    return {
        "guiones": len(metas),
        "con_cifras_nuevas": [
            {"leccion": l.get("nombre"), "cifras": l["audio_meta"].get("cifras_nuevas")}
            for l in lessons
            if isinstance(l.get("audio_meta"), dict) and l["audio_meta"].get("cifras_nuevas")
        ],
        "truncados": sum(1 for m in metas if m.get("truncado")),
        "cortos": sum(1 for m in metas if m.get("corto")),
        "obsoletas": [l.get("nombre") for l in lessons if _guion_obsoleto(l, tratamiento)],
        "omitidas": omitidas,
        "con_audio": sum(1 for l in lessons if _audio_actual(l)),
        "duracion_total_seg": sum(int(m.get("duracion_seg") or 0) for m in metas),
        "audio_sospechoso": [
            {"leccion": l.get("nombre"), "velocidad_cps": l["audio_meta"].get("velocidad_cps")}
            for l in lessons
            if isinstance(l.get("audio_meta"), dict) and l["audio_meta"].get("audio_sospechoso")
        ],
    }


def _set_audio(lesson: dict, url: str, fname: str, duracion: int | None) -> None:
    """Narración como recurso de la lección (clave ``audio``) + espejo ``url_audio``."""
    lesson["url_audio"] = url        # espejo de compatibilidad (JSON/clientes previos)
    meta: dict = {"archivo": fname}
    if duracion:
        meta["duracion_seg"] = duracion
    upsert_recurso(lesson, {"tipo": "audio", "rol": "narracion", "clave": "audio", "url": url,
                            "orden": 1000, "titulo": "Narración de la lección", "meta": meta})


class Command(BaseCommand):
    help = (
        "Genera el guion y el audio (TTS) de un curso ya generado y escribe "
        "transcripcion + url_audio en el JSON. No toca la BD; luego import_course."
    )

    def add_arguments(self, parser):
        parser.add_argument("--file", required=True, help="JSON del curso ({manifest, lessons}).")
        parser.add_argument("--out", default=None, help="JSON de salida (por defecto, sobrescribe --file).")
        fase = parser.add_mutually_exclusive_group()
        fase.add_argument("--solo-guion", action="store_true",
                          help="Solo redacta y audita guiones (sin TTS). Fase 1.")
        fase.add_argument("--solo-audio", action="store_true",
                          help="Solo sintetiza los guiones ya existentes (sin LLM). Fase 2.")
        fase.add_argument("--solo-estimar", action="store_true",
                          help="Solo informa lo pendiente (guiones, caracteres TTS, USD aprox.). No escribe.")
        parser.add_argument("--rehacer-guion", action="store_true",
                            help="Redacta el guion aunque la lección ya tenga transcripcion vigente.")
        parser.add_argument("--rearmar", action="store_true",
                            help="Vuelve a armar el guion de cada lección desde la caché por sección (la IA "
                                 "solo redacta lo que falte). Sirve tras cambiar cómo se arma (p. ej. el "
                                 "Resumen literal) sin pagar ni cambiar las secciones ya revisadas.")
        parser.add_argument("--tratamiento", default=None, choices=["tu", "usted"],
                            help="Trato al estudiante en el guion (default: manifest.curso.tratamiento o «tu»). "
                                 "Cambiarlo rehace los guiones redactados con otro.")
        parser.add_argument("--estricto", action="store_true",
                            help="No sintetiza lecciones cuyo guion tiene hallazgos (cifras nuevas/truncado/corto).")
        parser.add_argument("--provider", default=None,
                            help="Proveedor TTS: elevenlabs | openai | azure (default: TTS_PROVIDER).")
        parser.add_argument("--voice", default=None, help="Override del id de voz del proveedor.")
        parser.add_argument("--storage", default=None,
                            help="Destino de los audios: local | s3 (default: MEDIA_STORAGE o local).")
        parser.add_argument("--tipos", default="texto",
                            help="Tipos de lección a locutar, separados por coma (default: texto).")
        parser.add_argument("--media-dir", default=None,
                            help="[local] Carpeta destino (default: MEDIA_ROOT/course_audio).")
        parser.add_argument("--base-url", default=None,
                            help="[local] Prefijo URL de url_audio (default: http://127.0.0.1:8000/media/course_audio/).")
        parser.add_argument("--limit", type=int, default=None, help="Solo las primeras N lecciones (para probar).")
        parser.add_argument("--overwrite", action="store_true", help="Regenera el audio aunque ya exista.")
        parser.add_argument("--cache-dir", default=CACHE_DIR_DEFAULT,
                            help=f"Caché de guiones y audios por sección, compartida entre cursos "
                                 f"(default: {CACHE_DIR_DEFAULT}).")

    # ------------------------------------------------------------------
    def _proveedor(self, opts, *, requerido: bool):
        try:
            provider = get_tts_provider(opts["provider"])
        except TTSError as exc:
            if requerido:
                raise CommandError(str(exc)) from exc
            return None
        if opts["voice"]:
            provider.voice_id = opts["voice"]  # type: ignore[attr-defined]
        return provider

    def _estimar(self, objetivo, provider, opts) -> None:
        """Imprime guiones y audios pendientes, caracteres de TTS ÚNICOS y USD aproximados.

        Cuenta por sección: lo que ya está en la caché (de este u otro curso) o se repite
        dentro de la corrida no se cobra dos veces.
        """
        guiones = audios = chars = 0
        vistas: set[str] = set()
        mp3_dir = Path(opts["cache_dir"]) / "mp3"

        def pendiente(guion: str, fuente_chars: int) -> int:
            if provider is not None:
                h = audio_hash(guion, provider)
                if h in vistas or (not opts["overwrite"] and (mp3_dir / f"{h}.mp3").exists()):
                    return 0
                vistas.add(h)
            return fuente_chars

        for _, lesson in objetivo:
            script = (lesson.get("transcripcion") or "").strip()
            meta = lesson.get("audio_meta") if isinstance(lesson.get("audio_meta"), dict) else {}
            rehacer = (not script or opts["rehacer_guion"] or opts["rearmar"]
                       or _guion_obsoleto(lesson, self._tratamiento))
            if rehacer:
                if opts["solo_audio"]:
                    continue                   # --solo-audio no redacta: no se sintetiza
                guiones += 1
                nombre = lesson.get("nombre", "")
                total = 0
                for k, texto in enumerate(secciones_locutables(lesson.get("contenido") or "")):
                    clave = clave_seccion(texto, nombre=nombre, primera=k == 0, tratamiento=self._tratamiento)
                    guardado = self._cache.get(clave) if not opts["rehacer_guion"] else None
                    guion = guardado["guion"] if guardado else f"[pendiente]{clave}"
                    total += pendiente(guion, len(guardado["guion"]) if guardado else len(strip_markdown(texto)))
                if total:
                    audios += 1
                    chars += total
                continue
            if not opts["overwrite"] and provider is not None:
                actual = _audio_actual(lesson)
                if actual and (actual.get("meta") or {}).get("archivo") == audio_filename(
                        self._codigo, script, provider):
                    continue
            secciones = _secciones_vigentes(script, meta)
            total = (sum(pendiente(x["guion"], len(x["guion"])) for x in secciones) if secciones
                     else pendiente(script, len(script)))
            if total:
                audios += 1
                chars += total
        linea = f"Pendiente: {guiones} guiones · {audios} audios · ~{chars:,} caracteres de TTS (únicos)"
        nombre = provider.name if provider is not None else (opts["provider"] or "")
        precio = usd_por_1k(nombre) if nombre else None
        if precio is not None:
            linea += (f" · ~US${chars / 1000 * precio:,.2f} con {nombre} "
                      f"(US${precio}/1k car.; ajustable con TTS_USD_1K_{nombre.upper()})")
        self.stdout.write(linea)

    def _sintetizar(self, provider, texto: str, previo: str = "", siguiente: str = "") -> bytes:
        if getattr(provider, "acepta_contexto", False):
            return provider.synthesize(texto, previous_text=previo, next_text=siguiente)
        return provider.synthesize(texto)

    def _audio_por_secciones(self, provider, secciones: list[dict], overwrite: bool) -> tuple[bytes, int, int]:
        """MP3 de la lección uniendo el de cada sección (de la caché o sintetizado).

        Devuelve ``(audio, secciones_sintetizadas, caracteres_sintetizados)``.
        """
        mp3_dir = Path(self._cache_dir) / "mp3"
        mp3_dir.mkdir(parents=True, exist_ok=True)
        partes: list[bytes] = []
        nuevas = chars = 0
        for k, sec in enumerate(secciones):
            ruta = mp3_dir / f"{audio_hash(sec['guion'], provider)}.mp3"
            if ruta.exists() and not overwrite:
                partes.append(ruta.read_bytes())
                continue
            previo = secciones[k - 1]["guion"] if k > 0 else ""
            siguiente = secciones[k + 1]["guion"] if k + 1 < len(secciones) else ""
            audio = self._sintetizar(provider, sec["guion"], previo, siguiente)
            ruta.write_bytes(audio)
            partes.append(audio)
            nuevas += 1
            chars += len(sec["guion"])
        return b"".join(partes), nuevas, chars

    # ------------------------------------------------------------------
    def handle(self, *args, **opts):
        file_path = Path(opts["file"])
        if not file_path.exists():
            raise CommandError(f"No existe el archivo: {file_path}")
        data = read_json(file_path)
        if not isinstance(data, dict) or "lessons" not in data:
            raise CommandError("El JSON debe tener las claves 'manifest' y 'lessons'.")
        out_path = Path(opts["out"]) if opts["out"] else file_path

        tipos = {t.strip() for t in opts["tipos"].split(",") if t.strip()}
        curso_meta = (data.get("manifest") or {}).get("curso") or {}
        self._codigo = curso_meta.get("codigo", "curso")
        try:
            self._tratamiento = normalizar_tratamiento(opts.get("tratamiento") or curso_meta.get("tratamiento"))
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        self._cache_dir = opts["cache_dir"]
        self._cache = GuionCache(Path(self._cache_dir) / "guiones.json")
        lessons = data["lessons"]
        omitidas_info: list[dict] = []
        objetivo = []
        for i, lesson in enumerate(lessons, start=1):
            if lesson.get("tipo") not in tipos:
                continue
            motivo = _motivo_omitir(lesson)
            if motivo:
                omitidas_info.append({"leccion": lesson.get("nombre"), "motivo": motivo})
                continue
            objetivo.append((i, lesson))
        if opts["limit"]:
            objetivo = objetivo[: opts["limit"]]
        self.stdout.write(
            f"Lecciones objetivo: {len(objetivo)} (tipos: {sorted(tipos)}; "
            f"sin locutar por anexo/texto corto: {len(omitidas_info)})."
        )

        if opts["solo_estimar"]:
            self._estimar(objetivo, self._proveedor(opts, requerido=False), opts)
            return

        hacer_guion = not opts["solo_audio"]
        hacer_audio = not opts["solo_guion"]

        provider = storage = None
        if hacer_audio:
            provider = self._proveedor(opts, requerido=True)
            storage_opts = {}
            if opts["media_dir"]:
                storage_opts["media_dir"] = opts["media_dir"]
            if opts["base_url"]:
                storage_opts["base_url"] = opts["base_url"]
            try:
                storage = get_audio_storage(opts["storage"], **storage_opts)
            except StorageError as exc:
                raise CommandError(str(exc)) from exc

        narration_client = None
        if hacer_guion:
            if LLMClient.is_available():
                narration_client = LLMClient()
                self.stdout.write(f"Guion locutado con IA ({draft_model()}).")
            else:
                self.stdout.write("Sin IA: guion = Markdown limpiado (calidad menor).")

        if hacer_audio:
            self.stdout.write(
                f"TTS: {provider.name} (voz {provider.voice_id}) -> {storage.name} ({storage.describe()})."
            )
            self._estimar(objetivo, provider, opts)

        def _guardar():
            data["auditoria_audio"] = _resumen_auditoria(lessons, omitidas_info, self._tratamiento)
            write_json(out_path, data)

        guiones = audios = enlazados = omitidas = 0
        for index, lesson in objetivo:
            nombre = lesson.get("nombre", f"leccion_{index}")
            meta = lesson.get("audio_meta") if isinstance(lesson.get("audio_meta"), dict) else {}
            hash_c = content_hash(lesson.get("contenido"))

            # ---- Fase 1: guion ------------------------------------------------
            script = (lesson.get("transcripcion") or "").strip()
            obsoleto = _guion_obsoleto(lesson, self._tratamiento)
            if hacer_guion and (not script or opts["rehacer_guion"] or opts["rearmar"] or obsoleto):
                motivo = " (cambió el texto o el tratamiento)" if obsoleto else ""
                self.stdout.write(f"  [{index}] {nombre} — redactando guion{motivo}…")
                res = build_narration_sections(
                    lesson.get("contenido", ""), nombre=nombre, client=narration_client,
                    tratamiento=self._tratamiento,
                    cache=None if opts["rehacer_guion"] else self._cache,
                )
                if opts["rehacer_guion"] and res.secciones:
                    for sec in res.secciones:       # la versión nueva reemplaza la de la caché
                        self._cache.put(sec["clave"], {"guion": sec["guion"], "truncado": res.truncado,
                                                       "modelo": draft_model()})
                script = res.script
                if not script:
                    self.stderr.write("      sin contenido locutable, omito.")
                    omitidas += 1
                    continue
                # Guion nuevo: la meta de audio previa ya no aplica.
                meta = {**audit_script(script, lesson.get("contenido", ""), truncado=res.truncado),
                        "hash_contenido": hash_c, "tratamiento": self._tratamiento,
                        "version_prompt": VERSION_PROMPT, "secciones": res.secciones,
                        "secciones_de_cache": len(res.secciones) - res.nuevas}
                lesson["transcripcion"] = script
                lesson["audio_meta"] = meta
                obsoleto = False
                guiones += 1
                if has_findings(meta):
                    self.stdout.write(self.style.WARNING(
                        f"      [!] revisar guion: cifras nuevas {meta['cifras_nuevas'] or '—'}, "
                        f"truncado={meta['truncado']}, ratio={meta['ratio_largo']}"
                    ))
                _guardar()
            elif script and not meta.get("hash_contenido"):
                # Guion previo a la huella (o escrito a mano): se asume vigente.
                meta = {**meta, "hash_contenido": hash_c, "version_prompt": VERSION_PROMPT}
                lesson["audio_meta"] = meta

            if not hacer_audio:
                continue

            # ---- Fase 2: audio ------------------------------------------------
            if not script:
                self.stderr.write(f"  [{index}] {nombre} — sin guion (corre antes --solo-guion), omito.")
                omitidas += 1
                continue
            if obsoleto:
                self.stderr.write(
                    f"  [{index}] {nombre} — guion obsoleto (cambió el texto o el tratamiento; corre --solo-guion), omito.")
                omitidas += 1
                continue
            if opts["estricto"] and has_findings(meta):
                self.stderr.write(f"  [{index}] {nombre} — guion con hallazgos (--estricto), omito.")
                omitidas += 1
                continue

            fname = audio_filename(self._codigo, script, provider)
            actual = _audio_actual(lesson)
            if not opts["overwrite"] and actual and (actual.get("meta") or {}).get("archivo") == fname:
                continue                                   # ya enlazado: nada que hacer
            duracion = meta.get("duracion_seg") if meta.get("archivo") == fname else None
            try:
                if not opts["overwrite"] and storage.exists(fname):
                    self.stdout.write(f"  [{index}] audio ya existe, lo enlazo: {fname}")
                    url = storage.url(fname)
                    enlazados += 1
                else:
                    secciones = _secciones_vigentes(script, meta)
                    if secciones:
                        audio, nuevas, chars = self._audio_por_secciones(provider, secciones, opts["overwrite"])
                        self.stdout.write(f"  [{index}] {nombre} — {len(secciones)} secciones "
                                          f"({nuevas} sintetizadas, {chars:,} chars; el resto de la caché)")
                    else:
                        self.stdout.write(f"  [{index}] {nombre} — sintetizando ({len(script):,} chars)…")
                        audio = self._sintetizar(provider, script)
                    url = storage.save(fname, audio)
                    duracion = mp3_duracion_seg(audio) if fname.endswith(".mp3") else None
                    audios += 1
                    self.stdout.write(self.style.SUCCESS(f"      -> {fname} ({len(audio)//1024} KB)"))
            except (TTSError, StorageError) as exc:
                _guardar()
                raise CommandError(
                    f"Fallo en lección {index} ({nombre}): {exc}. "
                    f"Progreso guardado en {out_path}; re-corre para retomar."
                ) from exc

            _set_audio(lesson, url, fname, duracion)
            cps, sospechoso = _velocidad(script, duracion)
            lesson["audio_meta"] = {
                **meta, "provider": provider.name, "voz": provider.voice_id,
                "modelo": getattr(provider, "model", ""), "firma": getattr(provider, "firma", ""),
                "chars": len(script), "archivo": fname, "hash_audio": audio_hash(script, provider),
                "duracion_seg": duracion, "velocidad_cps": cps, "audio_sospechoso": sospechoso,
            }
            if sospechoso:
                self.stdout.write(self.style.WARNING(
                    f"      [!] velocidad {cps} car/s (normal {VELOCIDAD_MIN_CPS}-{VELOCIDAD_MAX_CPS}): escuchar"))
            _guardar()

        _guardar()
        resumen = data["auditoria_audio"]
        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(
            f"Guiones redactados: {guiones} · audios generados: {audios} · re-enlazados: {enlazados} · "
            f"omitidas: {omitidas} -> {out_path}"
        ))
        self.stdout.write(
            f"Auditoría de guiones: {len(resumen['con_cifras_nuevas'])} con cifras nuevas · "
            f"{resumen['truncados']} truncados · {resumen['cortos']} cortos · "
            f"{len(resumen['obsoletas'])} obsoletos · {resumen['con_audio']} lecciones con audio · "
            f"{len(resumen['audio_sospechoso'])} audios a escuchar."
        )
        if opts["solo_guion"]:
            self.stdout.write("Siguiente: revisa los guiones marcados y corre con --solo-audio.")
