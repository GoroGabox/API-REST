"""Glosario: modelo, API (id o slug, filtros), términos por lección, offline e import.

Correr:  manage.py test schools.tests_glosario
"""
import json
import tempfile
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.tests import make_user
from schools.glosario import terminos_en_leccion
from schools.models import Categoria, Curso, Glosario, Leccion, LeccionRecurso, Unidad

BASE = "/api/v1/schools"


def cliente(user):
    c = APIClient()
    c.force_authenticate(user)
    return c


CONTENIDO = (
    "# Frenos\n\n## Desarrollo\n\nEl **freno motor** reduce la velocidad. Usa el freno motor en bajadas.\n\n"
    "Respeta la distancia de seguridad en la vía.\n\n## Fuente\n\nLibro de la berma, p. 3."
)


class GlosarioTests(TestCase):
    def setUp(self):
        self.curso = Curso.objects.create(nombre="Curso B", codigo="B", descripcion="d")
        self.unidad = Unidad.objects.create(curso=self.curso, nombre="U", orden=1)
        self.leccion = Leccion.objects.create(curso=self.curso, unidad=self.unidad, nombre="Frenos", posicion=1,
                                              tipo="texto", contenido=CONTENIDO)
        self.cat = Categoria.objects.create(nombre="Conducción Defensiva")
        self.fm = Glosario.objects.create(termino="Freno motor", significado="Freno que usa el motor.",
                                          formas=["freno motor", "freno de motor"], categoria=self.cat,
                                          imagen_url="https://media.x/fm.png", imagen_pie="Freno motor")
        self.ds = Glosario.objects.create(termino="Distancia de seguridad", significado="Espacio para frenar.")
        self.via = Glosario.objects.create(termino="Vía", significado="Calle o camino.", enlazar=False)
        self.berma = Glosario.objects.create(termino="Berma", significado="Faja lateral.")
        self.oculto = Glosario.objects.create(termino="Oculto", significado="x", activo=False)
        self.admin = make_user("admin@x.com", is_staff=True)
        self.alumno = make_user("al@x.com", is_estudiante=True)

    def test_slug_y_formas_por_defecto(self):
        self.assertEqual(self.ds.slug, "distancia-de-seguridad")
        self.assertEqual(self.ds.formas, ["Distancia de seguridad"])
        otro = Glosario.objects.create(termino="Distancia de seguridad", significado="dup")
        self.assertEqual(otro.slug, "distancia-de-seguridad-2")

    def test_terminos_en_leccion(self):
        ts = terminos_en_leccion(CONTENIDO)
        # orden de 1.ª aparición; sin términos no enlazables (Vía) ni de la sección Fuente (Berma)
        self.assertEqual([t["slug"] for t in ts], ["freno-motor", "distancia-de-seguridad"])
        self.assertEqual(ts[0]["imagen_url"], "https://media.x/fm.png")
        self.assertEqual(ts[0]["categoria_nombre"], "Conducción Defensiva")

    def test_indice_se_invalida_al_editar(self):
        self.assertEqual(len(terminos_en_leccion(CONTENIDO)), 2)
        self.via.enlazar = True
        self.via.save()
        self.assertEqual([t["slug"] for t in terminos_en_leccion(CONTENIDO)],
                         ["freno-motor", "distancia-de-seguridad", "via"])

    def test_detalle_de_leccion_trae_glosario(self):
        r = cliente(self.admin).get(f"{BASE}/lessons/{self.leccion.id}/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual([t["slug"] for t in r.json()["glosario"]], ["freno-motor", "distancia-de-seguridad"])

    def test_lista_completa_sin_paginar_y_solo_activos(self):
        r = cliente(self.alumno).get(f"{BASE}/glosary/")
        self.assertEqual(r.status_code, 200)
        nombres = [t["termino"] for t in r.json()]
        self.assertEqual(nombres, ["Berma", "Distancia de seguridad", "Freno motor", "Vía"])   # orden sin tildes
        self.assertEqual(len(cliente(self.admin).get(f"{BASE}/glosary/").json()), 5)
        paginada = cliente(self.alumno).get(f"{BASE}/glosary/?page=1").json()
        self.assertEqual(paginada["count"], 4)

    def test_filtros(self):
        c = cliente(self.alumno)
        self.assertEqual([t["termino"] for t in c.get(f"{BASE}/glosario/?q=via").json()], ["Vía"])
        self.assertEqual([t["termino"] for t in c.get(f"{BASE}/glosary/?q=MOTOR").json()], ["Freno motor"])
        self.assertEqual([t["termino"] for t in c.get(f"{BASE}/glosary/?letra=v").json()], ["Vía"])
        self.assertEqual([t["termino"] for t in c.get(f"{BASE}/glosary/?categoria={self.cat.id}").json()],
                         ["Freno motor"])
        call_command("reindexar_glosario", stdout=open(__import__("os").devnull, "w"))
        por_curso = {t["termino"] for t in c.get(f"{BASE}/glosary/?curso={self.curso.slug}").json()}
        self.assertEqual(por_curso, {"Freno motor", "Distancia de seguridad", "Vía"})

    def test_detalle_por_slug_con_lecciones(self):
        call_command("reindexar_glosario", stdout=open(__import__("os").devnull, "w"))
        r = cliente(self.alumno).get(f"{BASE}/glosary/freno-motor/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["id"], self.fm.id)
        self.assertEqual(r.json()["lecciones"][0]["leccion_id"], self.leccion.id)
        self.assertEqual(cliente(self.alumno).get(f"{BASE}/glosary/{self.fm.id}/").json()["slug"], "freno-motor")
        self.assertEqual(cliente(self.alumno).get(f"{BASE}/glosary/oculto/").status_code, 404)

    def test_escritura_solo_admin(self):
        datos = {"termino": "Cuneta", "significado": "Ángulo calzada-acera.", "formas": ["cuneta", "cunetas"]}
        self.assertEqual(cliente(self.alumno).post(f"{BASE}/glosary/", datos, format="json").status_code, 403)
        r = cliente(self.admin).post(f"{BASE}/glosary/", datos, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["slug"], "cuneta")
        self.assertEqual(r.json()["origen"], "manual")

    def test_manifest_offline_incluye_glosario(self):
        from offline.services import manifiesto
        m = manifiesto(self.curso, request=None)
        self.assertEqual([t["slug"] for t in m["glosario"]], ["distancia-de-seguridad", "freno-motor"])
        img = [a for a in m["archivos"] if a.get("glosario")]
        self.assertEqual(len(img), 1)
        self.assertEqual(img[0]["glosario"], self.fm.id)
        self.assertEqual(img[0]["leccion"], self.leccion.id)


class ImportGlosarioTests(TestCase):
    def setUp(self):
        self.curso = Curso.objects.create(nombre="Curso B", codigo="B", descripcion="d")
        u = Unidad.objects.create(curso=self.curso, nombre="U", orden=1)
        self.lec = Leccion.objects.create(curso=self.curso, unidad=u, nombre="L", posicion=1, tipo="texto",
                                          contenido="## Desarrollo\n\nLa berma y el tacógrafo.")
        self.rec = LeccionRecurso.objects.create(leccion=self.lec, tipo="imagen", rol="figura", clave="F-1",
                                                 url="https://media.x/berma.png")
        self.manual = Glosario.objects.create(termino="Berma", significado="Definición del admin.")

    def _importar(self, terminos, *args):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "g.json"
            p.write_text(json.dumps({"terminos": terminos}, ensure_ascii=False), encoding="utf-8")
            call_command("import_glosario", "--file", str(p), *args, stdout=open(__import__("os").devnull, "w"))

    def test_import_crea_actualiza_y_no_pisa_manual(self):
        terminos = [
            {"termino": "berma", "significado": "Faja lateral.", "formas": ["Berma", "bermas"], "origen": "libro",
             "fuentes": [{"tipo": "libro", "pagina": 3}], "categoria": "Señales de Tránsito",
             "imagen": {"url": "https://media.x/berma.png", "pie": "Berma"}},
            {"termino": "Tacógrafo", "significado": "Registra la marcha.", "formas": ["Tacógrafo"], "origen": "guia",
             "fuentes": [{"tipo": "guia"}], "categoria": "Transporte Profesional (Carga y Pasajeros)"},
        ]
        self._importar(terminos, "--dry-run")
        self.assertFalse(Glosario.objects.filter(termino="Tacógrafo").exists())
        self._importar(terminos)
        self.manual.refresh_from_db()
        self.assertEqual(self.manual.significado, "Definición del admin.")       # manual intacto
        self.assertIn("bermas", self.manual.formas)
        self.assertEqual(self.manual.imagen_recurso, self.rec)
        t = Glosario.objects.get(termino="Tacógrafo")
        self.assertEqual(t.origen, "guia")
        self.assertEqual(t.categoria.nombre, "Transporte Profesional (Carga y Pasajeros)")
        self.assertEqual(list(t.cursos.all()), [self.curso])
        # re-importar con otra definición actualiza (no manual) y no duplica
        terminos[1]["significado"] = "Nueva."
        self._importar(terminos)
        self.assertEqual(Glosario.objects.filter(termino="Tacógrafo").count(), 1)
        self.assertEqual(Glosario.objects.get(termino="Tacógrafo").significado, "Nueva.")

    def test_formas_filtradas_y_frecuentes_sin_enlace(self):
        # «Berma» (manual) aparece en la única lección (100 %) pero no se toca; «Tacógrafo» de una palabra
        # sí se apaga con un umbral bajo. El fragmento «seguro» no entra como forma.
        self._importar([{"termino": "Tacógrafo", "significado": "x", "origen": "guia"},
                        {"termino": "Seguro del tacógrafo", "significado": "y", "origen": "leccion",
                         "formas": ["seguro", "Seguro del tacógrafo"]}], "--max-frecuencia", "0.5")
        self.assertFalse(Glosario.objects.get(termino="Tacógrafo").enlazar)
        self.assertTrue(Glosario.objects.get(termino="Berma").enlazar)
        self.assertNotIn("seguro", Glosario.objects.get(termino="Seguro del tacógrafo").formas)

    def test_desactivar_ausentes(self):
        viejo = Glosario.objects.create(termino="Viejo", significado="x", origen="leccion")
        self._importar([{"termino": "Nuevo", "significado": "y", "origen": "leccion"}], "--desactivar-ausentes")
        viejo.refresh_from_db()
        self.manual.refresh_from_db()
        self.assertFalse(viejo.activo)
        self.assertTrue(self.manual.activo)


ROTULOS = [{"t": "Freno motor", "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.05, "size": 0.03, "anchor": "middle"}]


class RotulosGlosarioTests(TestCase):
    """Figura con rótulos (docs/contenido_lecciones.md): base sin texto + capa, desde imagen_recurso.meta."""

    def setUp(self):
        self.curso = Curso.objects.create(nombre="Curso B", codigo="B", descripcion="d")
        unidad = Unidad.objects.create(curso=self.curso, nombre="U", orden=1)
        self.leccion = Leccion.objects.create(curso=self.curso, unidad=unidad, nombre="Frenos", posicion=1,
                                              tipo="texto", contenido=CONTENIDO)
        self.rec = LeccionRecurso.objects.create(
            leccion=self.leccion, tipo="imagen", rol="figura", clave="F-1", url="https://media.x/fm.png",
            meta={"pie": "Freno motor", "base_sin_texto": "https://media.x/fm_base.png", "rotulos": ROTULOS})
        self.fm = Glosario.objects.create(termino="Freno motor", significado="Freno que usa el motor.",
                                          formas=["freno motor"], imagen_url="https://media.x/fm.png",
                                          imagen_recurso=self.rec)
        self.alumno = make_user("al@x.com", is_estudiante=True)

    def test_api_expone_base_y_rotulos(self):
        d = cliente(self.alumno).get(f"{BASE}/glosary/freno-motor/").json()
        self.assertEqual(d["imagen_url"], "https://media.x/fm.png")
        self.assertEqual(d["imagen_base_sin_texto"], "https://media.x/fm_base.png")
        self.assertEqual(d["imagen_rotulos"], ROTULOS)
        lista = cliente(self.alumno).get(f"{BASE}/glosary/").json()
        self.assertEqual(lista[0]["imagen_rotulos"], ROTULOS)

    def test_tarjeta_de_la_leccion_tambien(self):
        t = terminos_en_leccion(CONTENIDO)[0]
        self.assertEqual((t["imagen_base_sin_texto"], t["imagen_rotulos"]), ("https://media.x/fm_base.png", ROTULOS))

    def test_sin_capa_valida_quedan_vacios(self):
        casos = [
            {"pie": "x"},                                                              # sin rótulos
            {"base_sin_texto": "https://media.x/b.png", "rotulos": [{"t": "", "x": 2}]},  # inválidos
            {"base_sin_texto": "fm_base.png", "rotulos": ROTULOS},                     # base sin URL
        ]
        for meta in casos:
            with self.subTest(meta):
                self.rec.meta = meta
                self.rec.save()
                d = cliente(self.alumno).get(f"{BASE}/glosary/freno-motor/").json()
                self.assertEqual((d["imagen_base_sin_texto"], d["imagen_rotulos"]), ("", []))
        sin_recurso = Glosario.objects.create(termino="Berma", significado="Faja.", imagen_url="https://media.x/b.png")
        d = cliente(self.alumno).get(f"{BASE}/glosary/{sin_recurso.slug}/").json()
        self.assertEqual((d["imagen_base_sin_texto"], d["imagen_rotulos"]), ("", []))

    def test_imagen_cambiada_a_mano_no_usa_la_capa_vieja(self):
        self.fm.imagen_url = "https://media.x/otra.png"
        self.fm.save()
        d = cliente(self.alumno).get(f"{BASE}/glosary/freno-motor/").json()
        self.assertEqual((d["imagen_base_sin_texto"], d["imagen_rotulos"]), ("", []))

    def test_manifest_offline_incluye_las_bases(self):
        from offline.services import manifiesto
        m = manifiesto(self.curso, request=None)
        bases = {a["id"]: a for a in m["archivos"] if a.get("variante") == "base_sin_texto"}
        self.assertEqual(set(bases), {f"r{self.rec.id}-base", f"g{self.fm.id}-base"})
        self.assertEqual(bases[f"r{self.rec.id}-base"]["url_original"], "https://media.x/fm_base.png")
        self.assertEqual(bases[f"g{self.fm.id}-base"]["glosario"], self.fm.id)
        self.assertEqual(bases[f"g{self.fm.id}-base"]["leccion"], self.leccion.id)
        self.assertEqual(m["glosario"][0]["imagen_rotulos"], ROTULOS)
        # la imagen completa sigue en el manifest (clientes sin soporte)
        self.assertIn(f"r{self.rec.id}", {a["id"] for a in m["archivos"]})
