"""Tests del comando `generate_media`, del guion auditado, de TTS y del storage.

El proveedor TTS, el guion con IA y el bucket se mockean: se valida el cableado
(qué lecciones se locutan, fases, guardado incremental, escritura de
url_audio/transcripcion/audio_meta), no la llamada real a ElevenLabs/OpenAI/Claude/S3.
"""
from __future__ import annotations

import json
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from content_pipeline.llm.client import LLMResponse
from content_pipeline.media.narration import (
    NarrationResult,
    GuionCache,
    SeccionesResult,
    audit_script,
    build_narration_sections,
    build_narration_script_meta,
    has_findings,
    narration_system,
    secciones_locutables,
    split_sections,
)
from content_pipeline.media.storage import S3Storage
from content_pipeline.media.tts import (
    AzureTTS,
    ElevenLabsTTS,
    OpenAITTS,
    TTSError,
    _chunk_text,
    audio_hash,
    get_tts_provider,
    mp3_duracion_seg,
)

MOD = "schools.management.commands.generate_media."


class _StubTTS:
    name = "stub"
    voice_id = "v1"
    max_chars = 2000

    def __init__(self, fail_on: int | None = None):
        self.calls = 0
        self.fail_on = fail_on

    def synthesize(self, text: str) -> bytes:
        self.calls += 1
        if self.fail_on and self.calls == self.fail_on:
            raise TTSError("boom")
        return b"ID3" + text[:8].encode("utf-8", "ignore")

    def extension(self) -> str:
        return "mp3"


RELLENO = " Conduce con atención y respeta siempre las normas del tránsito." * 5


def _course_json():
    return {
        "manifest": {"curso": {"nombre": "Curso Demo", "codigo": "DEMO"}, "unidades": []},
        "lessons": [
            {"nombre": "Lección Uno", "tipo": "texto", "posicion": 1,
             "contenido": "# Uno\n\nContenido de la lección uno." + RELLENO, "transcripcion": ""},
            {"nombre": "Quiz Uno", "tipo": "quiz", "posicion": 2,
             "contenido": {"questions": []}, "transcripcion": ""},
            {"nombre": "Lección Dos", "tipo": "texto", "posicion": 3,
             "contenido": "# Dos\n\nLímite de 60 km/h en zona urbana." + RELLENO, "transcripcion": ""},
            {"nombre": "Anexo: Señales", "tipo": "texto", "posicion": 4, "anexo": True,
             "contenido": "# Señales\n\n## Desarrollo\n\n{{figura:F-1}}" + RELLENO, "transcripcion": ""},
        ],
    }


class ChunkTextTests(TestCase):
    def test_texto_corto_un_chunk(self):
        self.assertEqual(_chunk_text("Hola mundo."), ["Hola mundo."])

    def test_trocea_por_oraciones_respetando_tope(self):
        text = " ".join(f"Oración número {i}." for i in range(200))
        chunks = _chunk_text(text, max_chars=100)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 100 for c in chunks))


def _res(script: str) -> SeccionesResult:
    """Resultado del guion por secciones del stub: una sola sección."""
    return SeccionesResult(script, [{"clave": f"k{abs(hash(script))}", "guion": script, "chars_fuente": 300}])


def _guion(base: str, nombre: str) -> str:
    """Guion del stub: distinto por lección (el archivo de audio sale del hash del guion)."""
    return base if nombre == "Lección Uno" else f"{base} Segunda lección."


class _MediaCase(TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.file = self.tmp / "curso.json"
        self.file.write_text(json.dumps(_course_json()), encoding="utf-8")
        self.media = self.tmp / "audio"
        # La caché de secciones va al temporal (nunca a out/audio/cache del repo).
        patcher = patch(MOD + "CACHE_DIR_DEFAULT", str(self.tmp / "cache"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _data(self):
        return json.loads(self.file.read_text(encoding="utf-8"))

    def _run(self, tts=None, guion="Guion de prueba locutado.", **extra):
        tts = tts or _StubTTS()
        with patch("content_pipeline.llm.client.LLMClient.is_available", lambda: False), \
             patch(MOD + "get_tts_provider", return_value=tts), \
             patch(MOD + "build_narration_sections",
                   side_effect=lambda contenido, nombre, client, **kw: _res(_guion(guion, nombre))) as narr:
            call_command(
                "generate_media",
                file=str(self.file),
                media_dir=str(self.media),
                base_url="http://test/media/course_audio/",
                stdout=StringIO(),
                stderr=StringIO(),
                **extra,
            )
        return tts, narr


class GenerateMediaCommandTests(_MediaCase):
    def test_locuta_solo_lecciones_texto(self):
        self._run()
        uno, quiz, dos = self._data()["lessons"][:3]

        for texto in (uno, dos):
            self.assertTrue(texto["url_audio"].startswith("http://test/media/course_audio/"))
            self.assertTrue(texto["url_audio"].endswith(".mp3"))
            self.assertEqual(texto["transcripcion"], _guion("Guion de prueba locutado.", texto["nombre"]))
            self.assertEqual(texto["audio_meta"]["provider"], "stub")

        # El quiz no se locuta.
        self.assertNotIn("url_audio", quiz)
        self.assertEqual(quiz["transcripcion"], "")
        self.assertEqual(len(list(self.media.rglob("*.mp3"))), 2)

    def test_provider_no_configurado_falla(self):
        with patch(MOD + "get_tts_provider", side_effect=TTSError("Falta ELEVENLABS_API_KEY.")):
            with self.assertRaises(CommandError):
                call_command(
                    "generate_media", file=str(self.file), media_dir=str(self.media),
                    stdout=StringIO(),
                )

    def test_no_regenera_si_existe_y_conserva_guion(self):
        self._run()
        primero = next(self.media.rglob("*.mp3"))
        mtime = primero.stat().st_mtime_ns
        # Segunda corrida sin --overwrite: no reescribe el audio ni rehace el guion.
        tts, narr = self._run()
        self.assertEqual(primero.stat().st_mtime_ns, mtime)
        self.assertEqual(tts.calls, 0)
        narr.assert_not_called()
        self.assertEqual(self._data()["lessons"][0]["transcripcion"], "Guion de prueba locutado.")

    def test_rearmar_usa_la_cache_y_rehacer_no(self):
        self._run(solo_guion=True)
        _, narr = self._run(solo_guion=True)
        narr.assert_not_called()                                   # guion vigente: nada que hacer
        _, narr = self._run(solo_guion=True, rearmar=True)
        self.assertEqual(narr.call_count, 2)
        self.assertTrue(all(c.kwargs["cache"] is not None for c in narr.call_args_list))
        _, narr = self._run(solo_guion=True, rehacer_guion=True)
        self.assertTrue(all(c.kwargs["cache"] is None for c in narr.call_args_list))

    def test_solo_guion_no_llama_tts(self):
        with patch(MOD + "get_tts_provider") as prov:
            with patch("content_pipeline.llm.client.LLMClient.is_available", lambda: False), \
                 patch(MOD + "build_narration_sections",
                       return_value=_res("Guion de prueba locutado.")):
                call_command("generate_media", file=str(self.file), solo_guion=True,
                             stdout=StringIO(), stderr=StringIO())
            prov.assert_not_called()
        data = self._data()
        uno = data["lessons"][0]
        self.assertEqual(uno["transcripcion"], "Guion de prueba locutado.")
        self.assertIn("cifras_nuevas", uno["audio_meta"])
        self.assertNotIn("url_audio", uno)
        self.assertEqual(data["auditoria_audio"]["guiones"], 2)

    def test_solo_audio_no_redacta_y_omite_sin_guion(self):
        data = self._data()
        data["lessons"][0]["transcripcion"] = "Guion revisado a mano."
        self.file.write_text(json.dumps(data), encoding="utf-8")

        tts, narr = self._run(solo_audio=True)
        narr.assert_not_called()
        self.assertEqual(tts.calls, 1)
        uno, _, dos = self._data()["lessons"][:3]
        self.assertTrue(uno["url_audio"].endswith(".mp3"))
        self.assertEqual(uno["transcripcion"], "Guion revisado a mano.")
        self.assertNotIn("url_audio", dos)

    def test_estricto_omite_guion_con_hallazgos(self):
        # "99" no está en el contenido → cifra nueva → --estricto no sintetiza.
        tts, _ = self._run(guion="Son 99 kilómetros por hora.", estricto=True)
        self.assertEqual(tts.calls, 0)
        self.assertEqual(self._data()["lessons"][0]["audio_meta"]["cifras_nuevas"], ["99"])

    def test_guardado_incremental_ante_fallo(self):
        with self.assertRaises(CommandError):
            self._run(tts=_StubTTS(fail_on=2))
        uno, _, dos = self._data()["lessons"][:3]
        self.assertTrue(uno["url_audio"].endswith(".mp3"))
        # El guion de la lección que falló quedó guardado para retomar.
        self.assertEqual(dos["transcripcion"], _guion("Guion de prueba locutado.", "Lección Dos"))
        self.assertNotIn("url_audio", dos)


class AuditScriptTests(TestCase):
    def test_detecta_cifra_nueva_e_ignora_presentes(self):
        contenido = "Límite de **60 km/h**; Ley 18.290."
        audit = audit_script("El límite es 60 kilómetros por hora según la Ley 18290, multa 45.", contenido)
        self.assertEqual(audit["cifras_nuevas"], ["45"])
        self.assertTrue(has_findings(audit))

    def test_sin_hallazgos(self):
        contenido = "Frena con 2 segundos de distancia."
        audit = audit_script("Frena con 2 segundos de distancia, siempre.", contenido)
        self.assertEqual(audit["cifras_nuevas"], [])
        self.assertFalse(has_findings(audit))

    def test_guion_corto_se_marca(self):
        audit = audit_script("Breve.", "Texto largo " * 50)
        self.assertTrue(audit["corto"])

    def test_truncado_reintenta_con_mas_tokens(self):
        class _Client:
            def __init__(self):
                self.max_tokens = []

            def complete_meta(self, **kw):
                self.max_tokens.append(kw["max_tokens"])
                stop = "max_tokens" if len(self.max_tokens) == 1 else "end_turn"
                return LLMResponse(text="guion", stop_reason=stop)

        client = _Client()
        res = build_narration_script_meta("# Hola\n\nContenido.", nombre="X", client=client)
        self.assertEqual(client.max_tokens, [4000, 8000])
        self.assertFalse(res.truncado)

    def test_tratamiento_en_el_prompt(self):
        class _Client:
            system = ""

            def complete_meta(self, **kw):
                _Client.system = kw["system"]
                return LLMResponse(text="guion", stop_reason="end_turn")

        build_narration_script_meta("# L\n\nTexto.", nombre="X", client=_Client(), tratamiento="usted")
        self.assertIn("«usted»", _Client.system)
        self.assertNotIn("{tratamiento}", _Client.system)
        build_narration_script_meta("# L\n\nTexto.", nombre="X", client=_Client())
        self.assertIn("(tú)", _Client.system)
        with self.assertRaises(ValueError):
            narration_system("vos")

    def test_leccion_larga_se_locuta_por_tramos(self):
        class _Client:
            def __init__(self):
                self.users = []

            def complete_meta(self, **kw):
                self.users.append(kw["user"])
                return LLMResponse(text=f"tramo {len(self.users)}", stop_reason="end_turn")

        seccion = "Texto de la sección. " * 200            # ~4.200 caracteres
        contenido = f"# L\n\n## Uno\n\n{seccion}\n\n## Dos\n\n{seccion}\n\n## Tres\n\n{seccion}"
        client = _Client()
        res = build_narration_script_meta(contenido, nombre="X", client=client)
        self.assertEqual(len(client.users), 3)
        self.assertNotIn("CONTINUACIÓN", client.users[0])
        self.assertIn("CONTINUACIÓN (parte 2 de 3)", client.users[1])
        self.assertEqual(res.script, "tramo 1\n\ntramo 2\n\ntramo 3")


class SplitSectionsTests(TestCase):
    def test_corto_un_tramo(self):
        self.assertEqual(split_sections("## A\n\nHola."), ["## A\n\nHola."])

    def test_respeta_tope_y_no_pierde_texto(self):
        texto = "\n\n".join(f"## S{i}\n\n" + ("palabra " * 300) for i in range(8))
        tramos = split_sections(texto, max_chars=5000)
        self.assertGreater(len(tramos), 1)
        self.assertTrue(all(len(t) <= 5000 for t in tramos))
        self.assertEqual("".join(tramos).replace("\n", "").replace(" ", ""),
                         texto.replace("\n", "").replace(" ", ""))


class AudioNuevoTests(_MediaCase):
    """Nombre por hash, guion obsoleto, anexos, estimación y duración."""

    def test_nombre_por_hash_en_carpeta_del_curso(self):
        self._run()
        uno = self._data()["lessons"][0]
        archivo = uno["audio_meta"]["archivo"]
        self.assertRegex(archivo, r"^demo/[0-9a-f]{16}\.mp3$")
        self.assertTrue(uno["url_audio"].endswith(archivo))
        self.assertEqual(uno["audio_meta"]["hash_audio"], archivo.split("/")[1][:16])
        self.assertTrue((self.media / archivo).exists())

    def test_otra_voz_genera_otro_archivo(self):
        self._run()
        primero = self._data()["lessons"][0]["audio_meta"]["archivo"]
        otra = _StubTTS()
        otra.voice_id = "v2"
        tts, _ = self._run(tts=otra)
        self.assertEqual(tts.calls, 2)
        segundo = self._data()["lessons"][0]["audio_meta"]["archivo"]
        self.assertNotEqual(primero, segundo)
        self.assertEqual(len(list(self.media.rglob("*.mp3"))), 4)

    def test_no_locuta_anexo(self):
        self._run()
        data = self._data()
        anexo = data["lessons"][3]
        self.assertEqual(anexo["transcripcion"], "")
        self.assertNotIn("url_audio", anexo)
        self.assertEqual(data["auditoria_audio"]["omitidas"],
                         [{"leccion": "Anexo: Señales", "motivo": "anexo"}])

    def test_texto_cambiado_rehace_solo_esa_leccion(self):
        self._run()
        data = self._data()
        data["lessons"][2]["contenido"] += " Nueva regla agregada por la revisión."
        self.file.write_text(json.dumps(data), encoding="utf-8")
        tts, narr = self._run(guion="Guion corregido.")
        self.assertEqual(narr.call_count, 1)
        self.assertEqual(tts.calls, 1)
        uno, _, dos = self._data()["lessons"][:3]
        self.assertEqual(uno["transcripcion"], "Guion de prueba locutado.")
        self.assertEqual(dos["transcripcion"], _guion("Guion corregido.", "Lección Dos"))
        self.assertEqual(self._data()["auditoria_audio"]["obsoletas"], [])

    def test_tratamiento_del_curso_rehace_guiones_en_tu(self):
        self._run(solo_guion=True)                          # guiones viejos, sin el campo (= «tú»)
        data = self._data()
        for l in data["lessons"]:
            (l.get("audio_meta") or {}).pop("tratamiento", None)
        data["manifest"]["curso"]["tratamiento"] = "usted"
        self.file.write_text(json.dumps(data), encoding="utf-8")
        _, narr = self._run(solo_guion=True)
        self.assertEqual(narr.call_count, 2)
        self.assertEqual({c.kwargs["tratamiento"] for c in narr.call_args_list}, {"usted"})
        self.assertEqual({l["audio_meta"]["tratamiento"] for l in self._data()["lessons"]
                          if l.get("audio_meta")}, {"usted"})
        _, narr = self._run(solo_guion=True)                # ya vigentes: no rehace
        narr.assert_not_called()

    def test_solo_audio_no_sintetiza_guion_obsoleto(self):
        self._run(solo_guion=True)
        data = self._data()
        data["lessons"][0]["contenido"] += " Cambio posterior al guion."
        self.file.write_text(json.dumps(data), encoding="utf-8")
        tts, narr = self._run(solo_audio=True)
        narr.assert_not_called()
        self.assertEqual(tts.calls, 1)                      # solo la lección dos
        self.assertNotIn("url_audio", self._data()["lessons"][0])
        self.assertEqual(self._data()["auditoria_audio"]["obsoletas"], ["Lección Uno"])

    def test_solo_estimar_no_escribe(self):
        antes = self.file.read_text(encoding="utf-8")
        out = StringIO()
        with patch(MOD + "get_tts_provider", return_value=_StubTTS()):
            call_command("generate_media", file=str(self.file), solo_estimar=True, stdout=out)
        self.assertEqual(self.file.read_text(encoding="utf-8"), antes)
        self.assertIn("Pendiente: 2 guiones · 2 audios", out.getvalue())

    def test_estimar_descuenta_audios_existentes(self):
        self._run()
        out = StringIO()
        with patch(MOD + "get_tts_provider", return_value=_StubTTS()):
            call_command("generate_media", file=str(self.file), solo_estimar=True, stdout=out)
        self.assertIn("Pendiente: 0 guiones · 0 audios", out.getvalue())

    def test_duracion_del_mp3(self):
        # Frame MPEG-1 Layer III a 128 kbps: 16.000 bytes ≈ 1 segundo.
        frame = bytes([0xFF, 0xFB, 0x90, 0x00])
        audio = frame + b"\x00" * (16000 * 3 - 4)
        self.assertEqual(mp3_duracion_seg(audio), 3)
        self.assertIsNone(mp3_duracion_seg(b"no es mp3"))

        class _TTS(_StubTTS):
            def synthesize(self, text):
                self.calls += 1
                return audio

        self._run(tts=_TTS())
        uno = self._data()["lessons"][0]
        self.assertEqual(uno["audio_meta"]["duracion_seg"], 3)
        rec = next(r for r in uno["recursos"] if r["tipo"] == "audio")
        self.assertEqual(rec["meta"]["duracion_seg"], 3)


class OpenAITTSTests(TestCase):
    def test_trocea_y_envia_payload(self):
        calls = []

        class _Resp:
            status_code = 200
            content = b"MP3"

        def fake_post(url, json=None, headers=None, timeout=None):
            calls.append((url, json, headers))
            return _Resp()

        tts = OpenAITTS(api_key="k", voice_id="coral", model="gpt-4o-mini-tts")
        text = " ".join(f"Oración número {i}." for i in range(600))
        with patch("requests.post", fake_post):
            audio = tts.synthesize(text)
        self.assertGreater(len(calls), 1)
        self.assertTrue(all(len(c[1]["input"]) <= 4000 for c in calls))
        self.assertEqual(calls[0][1]["voice"], "coral")
        self.assertIn("instructions", calls[0][1])
        self.assertEqual(calls[0][2]["Authorization"], "Bearer k")
        self.assertEqual(audio, b"MP3" * len(calls))

    def test_sin_key_falla(self):
        with patch("content_pipeline.media.tts._conf", return_value=""):
            with self.assertRaises(TTSError):
                OpenAITTS()


class AzureTTSTests(TestCase):
    def _tts(self, **kw):
        return AzureTTS(api_key="k", region="brazilsouth", **kw)

    def test_trocea_y_envia_ssml(self):
        calls = []

        class _Resp:
            status_code = 200
            content = b"MP3"

        def fake_post(url, data=None, headers=None, timeout=None):
            calls.append((url, data.decode("utf-8"), headers))
            return _Resp()

        tts = self._tts()
        text = " ".join(f"Oración número {i} de la Ley 18.290 & <otras>." for i in range(300))
        with patch("requests.post", fake_post):
            audio = tts.synthesize(text)
        self.assertGreater(len(calls), 1)
        self.assertEqual(audio, b"MP3" * len(calls))
        url, ssml, headers = calls[0]
        self.assertEqual(url, "https://brazilsouth.tts.speech.microsoft.com/cognitiveservices/v1")
        self.assertEqual(headers["Ocp-Apim-Subscription-Key"], "k")
        self.assertEqual(headers["Content-Type"], "application/ssml+xml")
        self.assertEqual(headers["X-Microsoft-OutputFormat"], "audio-24khz-96kbitrate-mono-mp3")
        # SSML bien formado, con voz, idioma, ritmo y el texto escapado.
        import xml.etree.ElementTree as ET
        raiz = ET.fromstring(ssml)
        self.assertEqual(raiz.get("{http://www.w3.org/XML/1998/namespace}lang"), "es-CL")
        ns = "{http://www.w3.org/2001/10/synthesis}"
        voz = raiz.find(f"{ns}voice")
        self.assertEqual(voz.get("name"), "es-CL-CatalinaNeural")
        prosodia = voz.find(f"{ns}prosody")
        self.assertEqual(prosodia.get("rate"), "0%")
        self.assertIn("& <otras>.", prosodia.text)
        self.assertLessEqual(len(prosodia.text), 3000)

    def test_voz_y_formato_cambian_el_hash(self):
        catalina, lorenzo = self._tts(), self._tts(voice_id="es-CL-LorenzoNeural")
        self.assertNotEqual(audio_hash("Guion.", catalina), audio_hash("Guion.", lorenzo))
        hd = self._tts(model="audio-48khz-192kbitrate-mono-mp3")
        self.assertNotEqual(audio_hash("Guion.", catalina), audio_hash("Guion.", hd))
        self.assertEqual(lorenzo._lang(), "es-CL")

    def test_sin_key_o_region_falla(self):
        with patch("content_pipeline.media.tts._conf", return_value=""):
            with self.assertRaises(TTSError):
                AzureTTS(region="brazilsouth")
            with self.assertRaises(TTSError):
                AzureTTS(api_key="k")

    def test_proveedor_registrado(self):
        with patch("content_pipeline.media.tts._conf",
                   side_effect=lambda n, d="": {"AZURE_SPEECH_KEY": "k", "AZURE_SPEECH_REGION": "eastus"}.get(n, d)):
            tts = get_tts_provider("azure")
        self.assertEqual((tts.name, tts.voice_id, tts.region), ("azure", "es-CL-CatalinaNeural", "eastus"))

    def test_duracion_mp3_mpeg2_24khz_96kbps(self):
        # Header MPEG-2 Layer III, 96 kbps (índice 10 de la tabla V2), 24 kHz.
        frame = bytes([0xFF, 0xF3, 0xA4, 0x00])
        audio = frame + b"\x00" * (12000 * 5 - 4)          # 96 kbps = 12.000 bytes/s
        self.assertEqual(mp3_duracion_seg(audio), 5)


class S3StorageTests(TestCase):
    def _storage(self, client):
        return S3Storage(client=client, bucket="b", public_base_url="https://cdn.test",
                         prefix="course_audio/")

    def test_save_sube_y_devuelve_url_publica(self):
        class _Client:
            def put_object(self, **kw):
                self.kw = kw

        client = _Client()
        url = self._storage(client).save("a4_01_x.mp3", b"ID3")
        self.assertEqual(url, "https://cdn.test/course_audio/a4_01_x.mp3")
        self.assertEqual(client.kw["Key"], "course_audio/a4_01_x.mp3")
        self.assertEqual(client.kw["ContentType"], "audio/mpeg")

    def test_exists_404_es_false(self):
        class _NotFound(Exception):
            response = {"Error": {"Code": "404"}}

        class _Client:
            def head_object(self, **kw):
                raise _NotFound()

        self.assertFalse(self._storage(_Client()).exists("x.mp3"))


class ElevenLabsV4Tests(TestCase):
    def _tts(self, **ajustes):
        return ElevenLabsTTS(api_key="k", voice_id="voz", model="eleven_v4", ajustes=ajustes)

    def test_payload_y_url_de_v4(self):
        calls = []

        class _Resp:
            status_code = 200
            content = b"MP3"

        def fake_post(url, json=None, headers=None, timeout=None):
            calls.append((url, json))
            return _Resp()

        tts = self._tts(stability=0.3, seed=7, normalizacion="on", etiqueta="[tono sereno]")
        with patch("requests.post", fake_post):
            tts.synthesize("Primera frase. " * 10, previous_text="sección anterior", next_text="sección siguiente")
        url, payload = calls[0]
        self.assertTrue(url.endswith("/voz?output_format=mp3_44100_128"))
        self.assertEqual(payload["model_id"], "eleven_v4")
        self.assertEqual(payload["voice_settings"], {"stability": 0.3, "similarity_boost": 0.75})
        self.assertEqual((payload["language_code"], payload["apply_text_normalization"], payload["seed"]),
                         ("es", "on", 7))
        self.assertTrue(payload["text"].startswith("[tono sereno] Primera frase."))
        self.assertEqual((payload["previous_text"], payload["next_text"]), ("sección anterior", "sección siguiente"))
        self.assertNotIn("style", payload["voice_settings"])

    def test_sin_language_code(self):
        self.assertNotIn("language_code", self._tts(language="no").payload("Hola."))

    def test_firma_cambia_el_archivo(self):
        base, otra = self._tts(), self._tts(stability=0.7)
        self.assertNotEqual(base.firma, otra.firma)
        self.assertNotEqual(audio_hash("Guion.", base), audio_hash("Guion.", otra))
        self.assertEqual(audio_hash("Guion.", base), audio_hash("Guion.", self._tts()))


class SeccionesTests(TestCase):
    def test_secciones_estables_y_sin_marcadores(self):
        relleno = "Texto de la sección con contenido suficiente para no unirse. " * 8
        contenido = (f"# Lección\n\n## Objetivo\n\n{relleno}\n\n{{{{modelo:motor:2}}}}\n\n"
                     f"## Desarrollo\n\n{{{{figura:F-1}}}}\n\n{relleno}\n\n### Detalle\n\nCorto.")
        secciones = secciones_locutables(contenido)
        self.assertEqual(secciones, secciones_locutables(contenido))
        self.assertEqual(len(secciones), 2)                   # «# Lección» y «### Detalle» se unen
        self.assertTrue(secciones[0].startswith("# Lección"))
        self.assertTrue(secciones[1].rstrip().endswith("Corto."))
        self.assertFalse(any("{{" in s for s in secciones))

    def test_no_locuta_puntos_clave_ni_fuente(self):
        relleno = "Texto de la sección con contenido suficiente para no unirse. " * 8
        contenido = (f"# L\n\n## Desarrollo\n\n{relleno}\n\n## Puntos clave\n\n- Repite 1.\n- Repite 2.\n\n"
                     f"### Sub de puntos\n\nTambién fuera.\n\n## Resumen\n\n{relleno}\n\n"
                     f"## Fuente\n\nLibro, páginas 164-164.")
        unido = "\n".join(secciones_locutables(contenido))
        self.assertNotIn("Repite", unido)
        self.assertNotIn("También fuera", unido)
        self.assertNotIn("164", unido)
        self.assertIn("## Resumen", unido)

    def test_resumen_se_lee_literal_sin_ia(self):
        class _Client:
            llamadas = 0

            def complete_meta(self, **kw):
                _Client.llamadas += 1
                return LLMResponse(text="guion IA", stop_reason="end_turn")

        relleno = "Texto de la sección con contenido suficiente para no unirse. " * 8
        contenido = (f"# L\n\n## Desarrollo\n\n{relleno}\n\n## Resumen\n\n"
                     f"Esta lección aborda la **velocidad**: a 50 km/h y el 30% de los casos. {relleno}")
        cache = GuionCache(Path(tempfile.mkdtemp()) / "guiones.json")
        r = build_narration_sections(contenido, nombre="L", client=_Client(), cache=cache)
        self.assertEqual(_Client.llamadas, 1)                      # solo el Desarrollo va a la IA
        self.assertTrue(r.secciones[-1]["literal"])
        self.assertIn("a 50 kilómetros por hora y el 30 por ciento", r.secciones[-1]["guion"])
        self.assertNotIn("Resumen", r.secciones[-1]["guion"])

    def test_resumen_corto_no_se_une_con_otra_seccion(self):
        relleno = "Texto de la sección con contenido suficiente para no unirse. " * 8
        contenido = (f"# L\n\n## Desarrollo\n\n{relleno}\n\n## Actividad breve\n\n¿Pregunta?\n\n"
                     f"## Resumen\n\nResumen corto.\n\n## Fuente\n\nLibro.")
        secciones = secciones_locutables(contenido)
        self.assertEqual(secciones[-1].strip(), "## Resumen\n\nResumen corto.")
        self.assertIn("¿Pregunta?", secciones[-2])                 # lo corto se une hacia atrás

    def test_cache_compartida_entre_cursos(self):
        class _Client:
            llamadas = 0

            def complete_meta(self, **kw):
                _Client.llamadas += 1
                return LLMResponse(text=f"guion {_Client.llamadas}", stop_reason="end_turn")

        relleno = "Contenido común de la sección que se repite entre licencias. " * 8
        a2 = f"# L\n\n## Objetivo\n\nLicencia A2. {relleno}\n\n## Desarrollo\n\n{relleno}"
        a3 = f"# L\n\n## Objetivo\n\nLicencia A3. {relleno}\n\n## Desarrollo\n\n{relleno}"
        cache = GuionCache(Path(tempfile.mkdtemp()) / "guiones.json")
        r2 = build_narration_sections(a2, nombre="L", client=_Client(), tratamiento="usted", cache=cache)
        r3 = build_narration_sections(a3, nombre="L", client=_Client(), tratamiento="usted", cache=cache)
        self.assertEqual((r2.nuevas, r3.nuevas), (2, 1))       # el Desarrollo de A3 sale de la caché
        self.assertEqual(r2.secciones[1]["guion"], r3.secciones[1]["guion"])
        # Otro tratamiento = otra clave.
        r4 = build_narration_sections(a3, nombre="L", client=_Client(), tratamiento="tu", cache=cache)
        self.assertEqual(r4.nuevas, 2)
        # La caché persiste en disco.
        self.assertEqual(len(GuionCache(cache.path).datos), 5)

    def test_primera_seccion_puede_presentar_y_las_demas_no(self):
        class _Client:
            users = []

            def complete_meta(self, **kw):
                _Client.users.append(kw["user"])
                return LLMResponse(text="g", stop_reason="end_turn")

        relleno = "Contenido de la sección para que tenga largo suficiente. " * 9
        build_narration_sections(f"# L\n\n## Uno\n\n{relleno}\n\n## Dos\n\n{relleno}", nombre="L", client=_Client())
        self.assertIn("PRIMERA sección", _Client.users[0])
        self.assertIn("no saludes", _Client.users[1])


class AudioPorSeccionesTests(_MediaCase):
    def _run_secciones(self, data, tts):
        self.file.write_text(json.dumps(data), encoding="utf-8")
        with patch(MOD + "get_tts_provider", return_value=tts):
            call_command("generate_media", file=str(self.file), solo_audio=True, media_dir=str(self.media),
                         base_url="http://test/a/", stdout=StringIO(), stderr=StringIO())
        return self._data()

    def _con_secciones(self, guiones):
        data = self._data()
        uno = data["lessons"][0]
        uno["transcripcion"] = "\n\n".join(guiones)
        uno["audio_meta"] = {"secciones": [{"clave": f"k{i}", "guion": g} for i, g in enumerate(guiones)]}
        return data

    def test_sintetiza_por_seccion_y_reutiliza(self):
        tts = _StubTTS()
        self._run_secciones(self._con_secciones(["Sección común.", "Parte A2."]), tts)
        self.assertEqual(tts.calls, 2)
        # Otro curso (otro JSON) con una sección igual: solo sintetiza la distinta.
        tts2 = _StubTTS()
        data = self._run_secciones(self._con_secciones(["Sección común.", "Parte A3."]), tts2)
        self.assertEqual(tts2.calls, 1)
        uno = data["lessons"][0]
        self.assertTrue(uno["url_audio"].endswith(".mp3"))
        self.assertEqual(len(list((self.tmp / "cache" / "mp3").glob("*.mp3"))), 3)

    def test_guion_editado_a_mano_se_sintetiza_entero(self):
        data = self._con_secciones(["Sección uno.", "Sección dos."])
        data["lessons"][0]["transcripcion"] = "Guion corregido a mano."
        tts = _StubTTS()
        self._run_secciones(data, tts)
        self.assertEqual(tts.calls, 1)

    def test_velocidad_fuera_de_rango_se_marca(self):
        frame = bytes([0xFF, 0xFB, 0x90, 0x00])

        class _Lenta(_StubTTS):
            def synthesize(self, text):
                self.calls += 1
                return frame + b"\x00" * (16000 * 60 - 4)      # 60 s para un guion de ~25 caracteres

        data = self._run_secciones(self._con_secciones(["Un guion muy corto aquí."]), _Lenta())
        meta = data["lessons"][0]["audio_meta"]
        self.assertTrue(meta["audio_sospechoso"])
        self.assertEqual(data["auditoria_audio"]["audio_sospechoso"][0]["leccion"], "Lección Uno")
