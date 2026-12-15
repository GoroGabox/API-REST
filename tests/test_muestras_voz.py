"""Tests de `muestras_voz` (TTS stub, sin red)."""
from __future__ import annotations

import json
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from schools.management.commands.muestras_voz import leer_calificaciones, recortar

MOD = "schools.management.commands.muestras_voz."


class _TTS:
    llamadas = 0

    def __init__(self, *, voice_id, model=None, ajustes=None):
        self.name, self.voice_id, self.model = "elevenlabs", voice_id, model or "eleven_v4"
        self.ajustes = ajustes or {}
        self.firma = f"{self.model}|{json.dumps(self.ajustes, sort_keys=True)}"

    def synthesize(self, text):
        _TTS.llamadas += 1
        return b"ID3" + text[:5].encode()

    def extension(self):
        return "mp3"


class MuestrasVozTests(SimpleTestCase):
    def setUp(self):
        _TTS.llamadas = 0
        self.tmp = Path(tempfile.mkdtemp())
        curso = {"manifest": {"curso": {"codigo": "B"}}, "lessons": [
            {"tipo": "texto", "nombre": "Velocidad máxima", "contenido": "# V\n\nTexto de la lección.",
             "transcripcion": "El límite urbano es de 50 kilómetros por hora. " * 60},
            {"tipo": "texto", "nombre": "Cómo funciona el freno", "contenido": "# F\n\nEl freno de disco… " * 20,
             "transcripcion": ""},
        ]}
        self.curso = self.tmp / "b.json"
        self.curso.write_text(json.dumps(curso), encoding="utf-8")
        self.out = self.tmp / "m"

    def _run(self, **kw):
        out = StringIO()
        with patch(MOD + "ElevenLabsTTS", _TTS):
            call_command("muestras_voz", voces="Ana=a1,Luis=l2",
                         fragmento=[f"{self.curso}::velocidad", f"{self.curso}::freno"],
                         chars=500, out=str(self.out), stdout=out, stderr=StringIO(), **kw)
        return out.getvalue()

    def test_recortar_en_oracion(self):
        self.assertEqual(recortar("Uno dos. Tres cuatro. Cinco seis.", 22), "Uno dos. Tres cuatro.")

    def test_matriz_clave_y_hoja(self):
        variantes = self.tmp / "v.json"
        variantes.write_text(json.dumps([{"nombre": "s05", "stability": 0.5}, {"nombre": "s07", "stability": 0.7}]))
        self._run(variantes=str(variantes))
        clave = json.loads((self.out / "clave.json").read_text(encoding="utf-8"))
        self.assertEqual(len(clave["muestras"]), 2 * 2 * 2)
        self.assertEqual(_TTS.llamadas, 8)
        self.assertTrue(all(len(f["texto"]) <= 500 for f in clave["fragmentos"]))
        self.assertFalse(clave["fragmentos"][1]["guion"])           # sin guion: texto limpio
        hoja = (self.out / "escucha.html").read_text(encoding="utf-8")
        self.assertNotIn("Ana", hoja)                               # a ciegas: sin nombres de voz
        self.assertIn(clave["muestras"][0]["etiqueta"], hoja)
        # Re-correr no vuelve a sintetizar.
        self._run(variantes=str(variantes))
        self.assertEqual(_TTS.llamadas, 8)

    def test_solo_estimar_no_sintetiza(self):
        salida = self._run(solo_estimar=True)
        self.assertEqual(_TTS.llamadas, 0)
        self.assertIn("4 muestras", salida)
        self.assertFalse(self.out.exists())

    def test_ranking(self):
        self._run()
        clave = json.loads((self.out / "clave.json").read_text(encoding="utf-8"))
        notas = [{"etiqueta": m["etiqueta"], "claridad": "5" if m["voz"] == "Luis" else "2", "acento": "4",
                  "comentario": "muy clara" if m["voz"] == "Luis" else ""} for m in clave["muestras"]]
        (self.out / "calificaciones.json").write_text(json.dumps(notas), encoding="utf-8")
        out = StringIO()
        call_command("muestras_voz", out=str(self.out), resultado="calificaciones.json", stdout=out)
        self.assertIn("Mejor: Luis", out.getvalue())
        self.assertIn("muy clara", out.getvalue())

    def test_fragmento_inexistente(self):
        with self.assertRaises(CommandError):
            with patch(MOD + "ElevenLabsTTS", _TTS):
                call_command("muestras_voz", voces="a", fragmento=[f"{self.curso}::no existe"],
                             out=str(self.out), stdout=StringIO())

    def test_leer_correo_con_citas(self):
        texto = ("Hola, van mis notas\n> CASTING AUTOTEST v1\n> Auditor: Ana Pérez\n"
                 "> M221;5;4;;3;5;lee bien km/h\n> M427;2;2;2;2;2;\n")
        auditor, filas = leer_calificaciones(texto)
        self.assertEqual(auditor, "Ana Pérez")
        self.assertEqual(filas[0], {"etiqueta": "M221", "claridad": "5", "acento": "4", "tono": "3",
                                    "naturalidad": "5", "comentario": "lee bien km/h"})
        self.assertNotIn("comentario", filas[1])

    def test_ranking_varios_auditores(self):
        self._run()
        clave = json.loads((self.out / "clave.json").read_text(encoding="utf-8"))
        luis = [m["etiqueta"] for m in clave["muestras"] if m["voz"] == "Luis"]
        ana = [m["etiqueta"] for m in clave["muestras"] if m["voz"] == "Ana"]
        (self.out / "a.txt").write_text("Auditor: Uno\n" + "\n".join(f"{e};5;5;5;5;5;" for e in luis)
                                        + "\n" + "\n".join(f"{e};1;1;1;1;1;" for e in ana), encoding="utf-8")
        (self.out / "b.json").write_text(json.dumps({"auditor": "Dos", "notas": [
            {"etiqueta": e, "claridad": "4", "comentario": "bien"} for e in luis]}), encoding="utf-8")
        out = StringIO()
        call_command("muestras_voz", out=str(self.out), resultado=["a.txt", "b.json"], stdout=out)
        self.assertIn("2 auditor(es): Uno, Dos", out.getvalue())
        self.assertIn("Mejor: Luis", out.getvalue())
        self.assertIn("(Dos): bien", out.getvalue())

    def test_exportar_hoja_movil(self):
        self._run()
        destino = self.tmp / "auditores.html"
        with patch(MOD + "comprimir_mp3", return_value=b"ID3audio"):
            salida = StringIO()
            call_command("muestras_voz", out=str(self.out), exportar=str(destino), correo="x@y.cl", stdout=salida)
        hoja = destino.read_text(encoding="utf-8")
        self.assertIn('name="viewport"', hoja)
        self.assertIn("data:audio/mpeg;base64,", hoja)
        self.assertIn("x@y.cl", hoja)
        self.assertNotIn("Ana", hoja)                               # a ciegas
        self.assertNotIn("Luis", hoja)
        self.assertNotIn(".mp3", hoja)                              # nada externo: un solo archivo
        clave = json.loads((self.out / "clave.json").read_text(encoding="utf-8"))
        self.assertTrue(all(m["etiqueta"] in hoja for m in clave["muestras"]))

