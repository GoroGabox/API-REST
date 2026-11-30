"""Regenera content_pipeline/review/fixtures_glosario.json desde glosario_match.py.

Uso (desde la raíz del repo): python -m content_pipeline.review.fixtures_glosario
Correr al cambiar las reglas de enlace (docs/contenido_lecciones.md, «Términos del glosario»)
y actualizar los clientes (copian content_pipeline/review/glosario_md.js).
"""
import json
from pathlib import Path

from content_pipeline.processors.glosario_match import marcar_contenido

TERMINOS = [
    {"slug": "distancia-de-seguridad", "formas": ["distancia de seguridad", "distancias de seguridad"]},
    {"slug": "seguridad-vial", "formas": ["Seguridad vial"]},
    {"slug": "freno-motor", "formas": ["freno motor", "freno de motor"]},
    {"slug": "pare", "formas": ["PARE"]},
    {"slug": "via", "formas": ["vía", "vías"]},
    {"slug": "abs", "formas": ["ABS", "ab"]},
    {"slug": "tara", "formas": ["Tara"]},
    {"slug": "tacografo", "formas": ["tacógrafo"]},
]

CASOS = {
    "primera_aparicion": "La vía es angosta. Otra vía más.",
    "mas_larga_primero": "Mantén la distancia de seguridad; la seguridad vial lo exige.",
    "sin_tildes_ni_mayusculas": "El TACOGRAFO registra. La Via se cierra.",
    "limite_de_palabra": "La taradura no es Tara. Pareja no es PARE.",
    "consumo_de_repetidas": "Usa freno de motor. Luego el freno de motor otra vez y la vía.",
    "negrita_y_cursiva": "Respeta el **PARE** y la *distancia de seguridad*.",
    "codigo_y_enlace_no": "`PARE` y [vía](https://ejemplo.cl) no; la vía sí.",
    "titulos_no": "# Vía\n\n## Desarrollo\n\n### Tara\nLa tara del camión.",
    "fuente_no": "## Desarrollo\n\nNada.\n\n## Fuente\n\nLibro de la vía, p. 3.",
    "despues_de_fuente_si": "## Fuente\n\nLa vía.\n\n## Resumen\n\nLa vía otra vez.",
    "tabla_y_lista": ("| Término | Definición |\n|---|---|\n| Tara | Peso sin carga |\n\n"
                      "- El tacógrafo registra.\n- El ABS evita bloqueos."),
    "recuadro": "> [!DEBES_SABER] Vía segura\n> Señal **PARE** obligatoria.",
    "forma_corta_ignorada": "El ab no se enlaza, el ABS sí.",
    "plural": "Las distancias de seguridad cambian.",
    "puntuacion": "¿Freno motor? (freno motor).",
}


def main():
    out = {"terminos": TERMINOS,
           "casos": {k: {"contenido": v, "segmentos": marcar_contenido(v, TERMINOS)} for k, v in CASOS.items()}}
    path = Path(__file__).with_name("fixtures_glosario.json")
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{path}: {len(CASOS)} casos")


if __name__ == "__main__":
    main()
