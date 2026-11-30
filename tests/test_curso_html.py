"""Cursos HTML interactivos → curso + banco (curso_html) y presentación inicial (presentacion_curso)."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from accounts.models import EstudianteLeccion
from accounts.tests import make_user
from content_pipeline.exporters.django_importer import import_a2_course, import_ejercicios, importar_presentacion
from content_pipeline.processors import curso_html as H
from content_pipeline.processors import presentacion as P
from content_pipeline.processors.content_blocks import parse_blocks
from content_pipeline.processors.validators import validate_generated_course
from schools.models import Categoria, Curso, Ejercicio, EjercicioUnidad, Leccion, Unidad
from schools.services import ejercicios_de_unidad

PNG = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
       "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")

HTML = """<!doctype html><title>Curso</title><script>
const SIGNS={"137": "%s"};
const SVG = {
lights:`<svg viewBox="0 0 100 50"><rect x="${2*5}" y="5" width="40" height="40" fill="var(--accent)"/></svg>`
};
const fig=(k,cap)=>`<figure class="plate" style="margin:0"><div class="svgbox">${SVG[k]}</div><figcaption>${cap}</figcaption></figure>`;
const INTRO_C=()=>`<p>intro</p>`;
const MODULES=[
{id:'mp',group:'intro',title:'Requisitos',short:'x',html:`${INTRO_C()}`},
{id:'m1',group:'core',title:'Normas de circulación',short:'1',html:`
<p>Texto inicial con <b>negrita</b>.</p>
<h3>Los semáforos</h3>
${fig('lights','Significado de cada luz.')}
<ul><li><b>Verde:</b> paso.</li><li>Rojo: detención.</li></ul>
<h3>La velocidad</h3>
<div class="tbl"><table class="t"><tr><th>Lugar</th><th>Máximo</th></tr><tr><td>Urbana</td><td>50 km/h</td></tr></table></div>
<div class="key"><strong>Recuerda</strong><p>La velocidad debe ser razonable.</p></div>
<table class="t"><tr><td>1. Detener</td><td>2. Ayudar</td></tr></table>`},
{id:'x1',group:'extra',title:'Tractor',short:'t',html:`<h3>Partes</h3><p>Cabina y motor.</p>`}
];
const OWN=[
['m1','¿Cuál es la velocidad máxima urbana?',['40 km/h','50 km/h','60 km/h'],1,'Es 50 km/h.'],
['x1','¿Qué tiene un tractor?',['Cabina','Alas'],0,'Cabina.']
];
const OFFICIAL=[{"n": 137, "mod": "m1", "off": 1, "q": "¿Qué señal es?", "o": ["Pare", "Ceda"], "a": 0, "e": "Pare.", "img": 137}];
const Q=OWN.map((a,i)=>({id:'p'+i,mod:a[0],q:a[1],o:a[2],a:a[3],e:a[4]}));
OFFICIAL.forEach(q=>{q.id='o'+q.n;Q.push(q)});
/* ---------- Estado ---------- */
document.body.innerHTML='no se ejecuta';
</script>""" % PNG


@unittest.skipUnless(shutil.which("node"), "requiere node")
class CursoHtmlTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.TemporaryDirectory()
        path = Path(cls.tmp.name) / "curso.html"
        path.write_text(HTML, encoding="utf-8")
        cls.datos = H.extraer(path)
        cls.curso, cls.ejercicios, cls.figuras, cls.mod_unidad = H.armar_curso(
            cls.datos, nombre="Curso C", codigo="C", precio=7000, profesional=False, fuente="Material C",
            libro="Libro moto", paginas_unidad={1: (6, 10)}, titulo_extras="Otras")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()
        super().tearDownClass()

    def test_extrae_datos_sin_ejecutar_el_dom(self):
        self.assertEqual([m["id"] for m in self.datos["modules"]], ["mp", "m1", "x1"])
        self.assertIn('x="10"', self.datos["svg"]["lights"])        # plantilla evaluada
        self.assertEqual(len(self.datos["q"]), 3)

    def test_estructura_unidades_y_lecciones(self):
        self.assertEqual(self.mod_unidad, {"m1": 1, "x1": 2})        # intro fuera; extra = unidad final
        nombres = [(l["unidad_orden"], l["tipo"], l["nombre"]) for l in self.curso["lessons"]]
        self.assertEqual(nombres[0], (1, "texto", "Normas de circulación"))
        self.assertEqual([n for n in nombres if n[1] == "quiz"],
                         [(1, "quiz", "Evaluación de la unidad 1"), (2, "quiz", "Evaluación de la unidad 2")])
        l = self.curso["lessons"][0]
        self.assertEqual((l["fuentes"][0]["pagina_inicio"], l["fuentes"][0]["pagina_fin"]), (6, 10))
        self.assertEqual(self.curso["lessons"][2]["fuentes"][0]["fuente_nombre"], "Material C")

    def test_html_a_markdown(self):
        c = self.curso["lessons"][0]["contenido"]
        self.assertIn("Texto inicial con **negrita**.", c)
        self.assertIn("### Los semáforos", c)
        self.assertIn("- **Verde:** paso.", c)
        self.assertIn("- 1. Detener\n- 2. Ayudar", c)                 # tabla de una fila → lista
        bloques = parse_blocks(c)
        self.assertEqual([b["header"] for b in bloques if b["t"] == "table"], [["Lugar", "Máximo"]])
        recuadro = [b for b in bloques if b["t"] == "callout"][0]
        self.assertEqual((recuadro["tipo"], recuadro["titulo"]), ("DEBES_SABER", "Recuerda"))

    def test_lamina_svg_rasterizada_como_figura(self):
        l = self.curso["lessons"][0]
        rec = l["recursos"][0]
        self.assertIn(f"{{{{figura:{rec['clave']}}}}}", l["contenido"])
        self.assertEqual(rec["meta"]["pie"], "Significado de cada luz.")
        png = next(f for f in self.figuras if f["archivo"] == rec["archivo_local"])
        self.assertTrue(png["data"].startswith(b"\x89PNG"))

    def test_banco_con_unidad_imagen_y_quiz_embebido(self):
        por_num = {e["numero"]: e for e in self.ejercicios}
        self.assertEqual(por_num["p0"]["respuestas"], ["b"])
        self.assertEqual(por_num["p1"]["unidad_orden"], 2)
        oficial = por_num["o137"]
        self.assertTrue(oficial["imagen_archivo"].endswith(".png"))
        self.assertIn("CONASET", oficial["fuente"])
        quiz = next(l for l in self.curso["lessons"] if l["tipo"] == "quiz")
        self.assertEqual([q["question"] for q in quiz["contenido"]["questions"]],
                         ["¿Cuál es la velocidad máxima urbana?"])     # sin la de imagen

    def test_valida_tras_completar_secciones(self):
        class FakeLLM:
            def complete(self, **kw):
                return "- Identificar la velocidad máxima urbana."

        curso = json.loads(json.dumps(self.curso))
        from content_pipeline.processors.guia_docx import completar_secciones
        completar_secciones(curso, FakeLLM(), log=lambda *_: None)
        val = validate_generated_course(curso["manifest"], curso["lessons"])
        self.assertEqual(val["errores"], [])


LAMINA = ('<svg viewBox="0 0 200 50" width="200" height="50"><rect x="0" y="0" width="200" height="50" '
          'fill="var(--accent)"/><text x="196" y="30" text-anchor="end" font-family="Arial">Borde</text></svg>')


class RenderLaminaTests(SimpleTestCase):
    def test_motor_elegido(self):
        from unittest.mock import patch

        self.assertEqual(H.motor_lamina("pymupdf"), "pymupdf")
        with patch.object(H, "navegador", return_value=None):
            self.assertEqual(H.motor_lamina("auto"), "pymupdf")     # sin navegador → respaldo
            self.assertEqual(H.motor_lamina("chrome"), "pymupdf")
        with patch.object(H, "navegador", return_value="C:/chrome.exe"):
            self.assertEqual(H.motor_lamina("auto"), "chrome")
            self.assertEqual(H.motor_lamina("chrome"), "chrome")
        with self.assertRaises(ValueError):
            H.motor_lamina("inkscape")

    def test_auto_usa_chrome_si_hay_navegador(self):
        from unittest.mock import patch

        with patch.object(H, "navegador", return_value="C:/chrome.exe"), \
                patch.object(H, "_rasterizar_chrome", return_value=b"png-chrome") as chrome, \
                patch.object(H, "_rasterizar_pymupdf") as pymupdf:
            self.assertEqual(H.rasterizar_svg(LAMINA), b"png-chrome")
        pymupdf.assert_not_called()
        svg, _escala, vb, exe = chrome.call_args.args
        self.assertEqual(exe, "C:/chrome.exe")
        self.assertEqual(vb, (-4, -1, 208, 52))
        self.assertNotIn("var(", svg)                                  # tema claro resuelto

    def test_margen_amplia_el_viewbox(self):
        s, vb = H.con_margen(LAMINA, 0.02)
        self.assertEqual(vb, (-4, -1, 208, 52))
        self.assertIn('viewBox="-4 -1 208 52"', s)
        self.assertIn('width="208" height="52"', s.split(">")[0])     # tamaño de la raíz = viewBox nuevo
        self.assertNotIn('height="50"', s.split(">")[0])
        self.assertEqual(H.con_margen("<svg><rect/></svg>")[1], None)  # sin viewBox: igual

    def test_pymupdf_con_y_sin_margen(self):
        import pymupdf

        sin = pymupdf.Pixmap(H.rasterizar_svg(LAMINA, motor="pymupdf", margen=0))
        con = pymupdf.Pixmap(H.rasterizar_svg(LAMINA, motor="pymupdf"))
        self.assertEqual((sin.width, sin.height), (400, 100))
        self.assertEqual((con.width, con.height), (416, 104))
        self.assertEqual(con.pixel(2, 2), (255, 255, 255))            # margen blanco

    @unittest.skipUnless(H.navegador(), "sin Chrome/Edge instalado")
    def test_chrome_tamano_y_fondo(self):
        import pymupdf

        pix = pymupdf.Pixmap(H.rasterizar_svg(LAMINA, motor="chrome"))
        self.assertEqual((pix.width, pix.height), (416, 104))          # ceil(viewBox × 1,04) × 2
        self.assertEqual(pix.pixel(2, 2)[:3], (255, 255, 255))
        self.assertEqual(pix.pixel(208, 52)[:3], (232, 164, 0))        # --accent

    def test_rerender_reemplaza_por_clave_sin_tocar_el_texto(self):
        from schools.management.commands.rerender_laminas import clave_de, rerender

        clave = clave_de(H.rasterizar_svg(LAMINA, motor="pymupdf", margen=0))
        contenido = f"# L\n\n## Desarrollo\n\n{{{{figura:{clave}}}}}\n"
        curso = {"lessons": [{"nombre": "L", "contenido": contenido, "recursos": [
            {"tipo": "imagen", "rol": "figura", "clave": clave, "url": "https://x/old.png",
             "meta": {"pie": "Pie", "hash": "viejo"}, "archivo_local": "figuras_C/old.png"},
            {"tipo": "imagen", "rol": "figura", "clave": "F-otra", "url": "https://x/s.webp", "meta": {}},
        ]}]}
        with tempfile.TemporaryDirectory() as tmp:
            info = rerender(curso, {"lam": LAMINA}, motor="pymupdf", carpeta=Path(tmp) / "figuras_C",
                            prefijo="figuras_C")
            r = curso["lessons"][0]["recursos"][0]
            self.assertTrue((Path(tmp) / r["archivo_local"]).is_file())
        self.assertEqual(info["recursos"], 1)
        self.assertEqual(r["clave"], clave)
        self.assertEqual(r["url"], "")                                # publish_media lo vuelve a subir
        self.assertEqual(r["meta"]["pie"], "Pie")
        self.assertEqual(r["meta"]["lamina"], "lam")
        self.assertNotEqual(r["meta"]["hash"], "viejo")
        self.assertEqual(curso["lessons"][0]["contenido"], contenido)
        self.assertEqual(curso["lessons"][0]["recursos"][1]["url"], "https://x/s.webp")


class PresentacionTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.carpeta = Path(self.tmp.name)
        for nombre in ("comun_declaracion.md", "comun_salud_faq.md",
                       "comun_declaracion_usted.md", "comun_salud_faq_usted.md"):
            shutil.copy(P.CARPETA / nombre, self.carpeta / nombre)
        (self.carpeta / "B.md").write_text(
            '---\nlicencia: B\nrenovacion: "Cada 6 años."\nfuentes:\n  - "Ley 18.290"\n---\n'
            "Intro.\n\n### Requisitos para postular\n\n| Requisito | Detalle |\n| --- | --- |\n| Edad | 18 |\n\n"
            "### El camino a la licencia\n\n1. Examen médico.\n", encoding="utf-8")
        self.urls = {"pdf_salud": "https://m.example/s.pdf", "pdf_drogas": "https://m.example/d.pdf"}
        self.curso = Curso.objects.create(nombre="Curso B", descripcion="d", codigo="B")
        self.u1 = Unidad.objects.create(curso=self.curso, nombre="U1", orden=1)
        self.l1 = Leccion.objects.create(curso=self.curso, unidad=self.u1, nombre="L1", posicion=1, tipo="texto")
        self.l2 = Leccion.objects.create(curso=self.curso, unidad=self.u1, nombre="L2", posicion=2, tipo="texto")

    def tearDown(self):
        self.tmp.cleanup()

    def test_componer_inserta_partes_comunes(self):
        spec = P.componer("B", self.urls, self.carpeta)
        c = spec["contenido"]
        self.assertLess(c.index("### Requisitos para postular"), c.index("### La declaración jurada"))
        self.assertLess(c.index("### La declaración jurada"), c.index("### El camino a la licencia"))
        self.assertIn("(https://m.example/s.pdf)", c)
        self.assertIn("**¿Cada cuánto se renueva?**\n\nCada 6 años.", c)
        self.assertTrue(c.rstrip().endswith("- Ley 18.290"))
        self.assertEqual(P.archivo_licencia("B1", self.carpeta).name, "B.md")
        self.assertIn("### Si tienes alguna condición de salud", c)        # sin `tratamiento`: «tú»

    def test_componer_con_tratamiento_usted(self):
        (self.carpeta / "A4.md").write_text(
            '---\nlicencia: A4\ntratamiento: usted\nrenovacion: "Cada 4 años."\nfuentes:\n  - "Guía A4"\n---\n'
            "Bienvenido.\n\n{{declaracion}}\n\n{{salud_faq}}\n", encoding="utf-8")
        spec = P.componer("A4", self.urls, self.carpeta)
        c = spec["contenido"]
        self.assertEqual((spec["tratamiento"], P.componer("B", self.urls, self.carpeta)["tratamiento"]), ("usted", "tu"))
        self.assertIn("### Si tiene alguna condición de salud", c)
        self.assertIn("Es un documento que usted firma", c)
        for tu in ("Si tienes", "firmas en", "consulta antes", "Puedes usar", "tu Dirección"):
            self.assertNotIn(tu, c)

    def test_importar_idempotente_con_avance_y_prune(self):
        completo = make_user("c@a.com", is_estudiante=True)
        parcial = make_user("p@a.com", is_estudiante=True)
        for l in (self.l1, self.l2):
            EstudianteLeccion.objects.create(estudiante=completo, leccion=l, curso=self.curso)
        EstudianteLeccion.objects.create(estudiante=parcial, leccion=self.l1, curso=self.curso)
        spec = P.componer("B", self.urls, self.carpeta)
        r = importar_presentacion(self.curso, spec)
        self.assertEqual(r.counters["avance_completado"], 1)
        r = importar_presentacion(self.curso, spec)
        self.assertEqual((r.counters["leccion_update"], r.counters["avance_completado"]), (1, 0))
        pres = Leccion.objects.get(curso=self.curso, unidad__orden=0)
        self.assertEqual((pres.nombre, pres.posicion, pres.unidad.nombre),
                         ("Requisitos y exámenes", 1, "Antes de empezar"))
        self.assertTrue(EstudianteLeccion.objects.filter(estudiante=completo, leccion=pres).exists())
        self.assertFalse(EstudianteLeccion.objects.filter(estudiante=parcial, leccion=pres).exists())
        # Re-importar el curso con --prune no borra la unidad 0.
        manifest = {"curso": {"nombre": "Curso B", "codigo": "B", "descripcion": "d", "costo": 1},
                    "unidades": [{"orden": 1, "nombre": "U1", "categoria": "General"}]}
        lessons = [{"unidad_orden": 1, "posicion": 1, "nombre": "L1", "tipo": "texto", "contenido": "x",
                    "categoria": "General", "fuentes": []}]
        dry = import_a2_course(manifest, lessons, dry_run=True, prune=True)
        self.assertEqual((dry.counters["leccion_delete"], dry.counters["unidad_delete"]), (1, 0))
        import_a2_course(manifest, lessons, prune=True)
        self.assertTrue(Leccion.objects.filter(id=pres.id).exists())
        self.assertFalse(Leccion.objects.filter(id=self.l2.id).exists())

    def _entrada(self, spec, **extra):
        return {"hash_texto": P.hash_texto(spec), "transcripcion": "Guion de la presentación.",
                "url": "https://m.example/presentacion/abc.mp3", "archivo": "presentacion/abc.mp3",
                "provider": "stub", "voz": "v1", "duracion_seg": 300, **extra}

    def test_audio_vigente_se_enlaza_al_importar(self):
        spec = P.componer("B", self.urls, self.carpeta)
        P.guardar_audio_cache({"B": self._entrada(spec)}, self.carpeta)
        entrada, vigente = P.audio_vigente(spec, self.carpeta)
        self.assertTrue(vigente)
        importar_presentacion(self.curso, P.aplicar_audio(spec, entrada))
        pres = Leccion.objects.get(curso=self.curso, unidad__orden=0)
        self.assertEqual(pres.transcripcion, "Guion de la presentación.")
        self.assertEqual(pres.url_audio, "https://m.example/presentacion/abc.mp3")
        self.assertEqual(pres.recursos.get(clave="audio").meta["duracion_seg"], 300)
        # Re-importar sin audio (texto cambiado) conserva la narración publicada.
        importar_presentacion(self.curso, spec)
        pres.refresh_from_db()
        self.assertEqual(pres.url_audio, "https://m.example/presentacion/abc.mp3")
        self.assertEqual(pres.transcripcion, "Guion de la presentación.")

    def test_audio_con_texto_cambiado_no_esta_vigente(self):
        spec = P.componer("B", self.urls, self.carpeta)
        P.guardar_audio_cache({"B": self._entrada(spec, hash_texto="otro")}, self.carpeta)
        entrada, vigente = P.audio_vigente(spec, self.carpeta)
        self.assertIsNotNone(entrada)
        self.assertFalse(vigente)

    def test_comando_audio_genera_y_reutiliza(self):
        from io import StringIO
        from unittest.mock import patch

        from content_pipeline.media.narration import NarrationResult
        from content_pipeline.media.storage import LocalStorage

        class _TTS:
            name, voice_id, model = "stub", "v1", "m"
            calls = 0

            def synthesize(self, text):
                _TTS.calls += 1
                return b"ID3audio"

            def extension(self):
                return "mp3"

        cache = {}
        storage = LocalStorage(media_dir=self.carpeta / "audio", base_url="https://m.example/a/")
        with patch.object(P, "audio_cache", lambda carpeta=None: dict(cache)), \
             patch.object(P, "guardar_audio_cache", lambda datos, carpeta=None: cache.update(datos) or "audio.json"), \
             patch("content_pipeline.media.tts.get_tts_provider", return_value=_TTS()), \
             patch("content_pipeline.media.storage.get_audio_storage", return_value=storage), \
             patch("content_pipeline.llm.client.LLMClient.is_available", lambda: True), \
             patch("content_pipeline.media.narration.build_narration_script_meta",
                   return_value=NarrationResult("Guion locutado.")) as narr:
            for _ in range(2):
                call_command("presentacion_curso", "--curso", "B", "--audio", stdout=StringIO(), stderr=StringIO())
        self.assertEqual((narr.call_count, _TTS.calls), (1, 1))     # la 2.ª corrida reutiliza
        self.assertEqual(cache["B"]["transcripcion"], "Guion locutado.")
        pres = Leccion.objects.get(curso=self.curso, unidad__orden=0)
        self.assertEqual(pres.url_audio, cache["B"]["url"])
        self.assertTrue(cache["B"]["archivo"].startswith("presentacion/"))


class ImagenBancoTests(TestCase):
    def test_imagen_se_guarda_y_no_entra_al_quiz_de_unidad(self):
        curso = Curso.objects.create(nombre="Curso C", descripcion="d", codigo="C")
        u = Unidad.objects.create(curso=curso, nombre="U1", orden=1)
        base = {"respuestas": ["a"], "multi": False, "categoria": "Señales de Tránsito", "unidad_orden": 1}
        items = [{**base, "pregunta": "¿Qué señal es?", "opciones": {"a": "Pare", "b": "Ceda"},
                  "imagen": "https://m.example/137.webp"},
                 {**base, "pregunta": "¿Velocidad urbana?", "opciones": {"a": "50", "b": "60"}}]
        import_ejercicios(items, curso=curso)
        con = Ejercicio.objects.get(pregunta="¿Qué señal es?")
        self.assertEqual(con.imagen, "https://m.example/137.webp")
        self.assertEqual(EjercicioUnidad.objects.filter(unidad=u).count(), 2)
        self.assertEqual(list(ejercicios_de_unidad(u).values_list("pregunta", flat=True)), ["¿Velocidad urbana?"])
        # Re-importar con imagen completa una fila que tenía el placeholder.
        sin = Ejercicio.objects.get(pregunta="¿Velocidad urbana?")
        import_ejercicios([{**items[1], "imagen": "https://m.example/x.png"}], curso=curso)
        sin.refresh_from_db()
        self.assertEqual(sin.imagen, "https://m.example/x.png")
        self.assertTrue(Categoria.objects.filter(nombre="Señales de Tránsito").exists())

    def test_comando_falla_sin_medios(self):
        Curso.objects.create(nombre="Curso X", descripcion="d", codigo="ZZ")
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            call_command("presentacion_curso", "--curso", "ZZ", "--dry-run")
