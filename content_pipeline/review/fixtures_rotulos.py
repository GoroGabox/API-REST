"""Regenera content_pipeline/review/fixtures_rotulos.json desde figura_rotulos.py.

Uso (desde la raíz del repo): python -m content_pipeline.review.fixtures_rotulos
Correr al cambiar las reglas de figuras con rótulos (docs/contenido_lecciones.md,
«Figuras con rótulos») y actualizar los clientes (copian content_pipeline/review/figura_rotulos.js).
"""
import json
from pathlib import Path

from content_pipeline.processors.figura_rotulos import posiciones, validar

# Pantallas: celular (360) y escritorio / pantalla completa (1024). Alto según el aspecto del caso.
ANCHOS = (360, 1024)

TABLERO = [  # lámina ancha con rótulos chicos: capa en escritorio, leyenda en celular
    {"t": "Tacómetro", "x": 0.62, "y": 0.18, "w": 0.16, "h": 0.05, "size": 0.022, "color": "#1a1a1a",
     "peso": "bold", "anchor": "middle"},
    {"t": "Velocímetro", "x": 0.2, "y": 0.181, "w": 0.18, "h": 0.05, "size": 0.022, "anchor": "middle"},
    {"t": "Testigo de freno de mano", "x": 0.05, "y": 0.8, "w": 0.3, "h": 0.04, "size": 0.018,
     "color": "#c00"},
]

CASOS_POSICIONES = {
    "tablero_leyenda_en_celular": {"aspecto": 0.5, "rotulos": TABLERO},
    "rotulos_grandes_capa_siempre": {"aspecto": 0.75, "rotulos": [
        {"t": "Zona de detención", "x": 0.1, "y": 0.1, "w": 0.5, "h": 0.08, "size": 0.04},
        {"t": "Paso de cebra", "x": 0.55, "y": 0.6, "w": 0.4, "h": 0.08, "size": 0.035, "anchor": "end"},
    ]},
    "justo_en_el_limite": {"aspecto": 1, "rotulos": [   # 11/360 px exactos en celular
        {"t": "Berma", "x": 0, "y": 0, "w": 0.2, "h": 0.05, "size": 11 / 360},
    ]},
    "orden_de_lectura_por_filas": {"aspecto": 0.6, "rotulos": [
        {"t": "C", "x": 0.7, "y": 0.5, "w": 0.1, "h": 0.05, "size": 0.05},
        {"t": "B", "x": 0.6, "y": 0.105, "w": 0.1, "h": 0.05, "size": 0.05},
        {"t": "A", "x": 0.1, "y": 0.11, "w": 0.1, "h": 0.05, "size": 0.05},
        {"t": "D", "x": 0.1, "y": 0.5, "w": 0.1, "h": 0.05, "size": 0.05},
    ]},
    "omite_invalidos": {"aspecto": 0.5, "rotulos": [
        {"t": "", "x": 0.1, "y": 0.1, "w": 0.1, "h": 0.1, "size": 0.001},
        {"t": "Válido", "x": 0.3, "y": 0.3, "w": 0.2, "h": 0.1, "size": 0.05},
        {"t": "Fuera", "x": 1.2, "y": 0.3, "w": 0.2, "h": 0.1, "size": 0.001},
    ]},
    "sin_rotulos": {"aspecto": 0.5, "rotulos": []},
    "oracion_en_lineas": {"aspecto": 0.5, "rotulos": [   # «Tacómetro: / Velocidad del motor en / revoluciones…»
        {"t": "Tacómetro:", "x": 0.02, "y": 0.02, "w": 0.15, "h": 0.05, "size": 0.015, "peso": "bold", "g": 0},
        {"t": "Velocidad del motor en", "x": 0.02, "y": 0.07, "w": 0.2, "h": 0.05, "size": 0.015, "g": 0},
        {"t": "revoluciones por minuto.", "x": 0.02, "y": 0.12, "w": 0.21, "h": 0.05, "size": 0.015, "g": 0},
        {"t": "Indicador de", "x": 0.4, "y": 0.8, "w": 0.12, "h": 0.05, "size": 0.015, "g": 1},
        {"t": "Combustible", "x": 0.4, "y": 0.85, "w": 0.12, "h": 0.05, "size": 0.015, "g": 1},
        # «En estos casos, es ne- / cesario el uso de un / Sistema de Retención / Infantil (SRI).»
        {"t": "En estos casos, es ne-", "x": 0.7, "y": 0.6, "w": 0.2, "h": 0.05, "size": 0.015, "g": 2},
        {"t": "cesario el uso de un", "x": 0.7, "y": 0.65, "w": 0.2, "h": 0.05, "size": 0.015, "g": 2},
        {"t": "Sistema de Retención", "x": 0.7, "y": 0.7, "w": 0.2, "h": 0.05, "size": 0.015, "g": 2},
        {"t": "Infantil (SRI).", "x": 0.7, "y": 0.75, "w": 0.15, "h": 0.05, "size": 0.015, "g": 2},
    ]},
    "grupos_de_lineas": {"aspecto": 0.3, "rotulos": [   # semáforo: «Verde / Paso» = un número
        {"t": "Verde", "x": 0.05, "y": 0.7, "w": 0.1, "h": 0.08, "size": 0.02, "anchor": "middle", "g": 0},
        {"t": "Paso", "x": 0.06, "y": 0.8, "w": 0.08, "h": 0.08, "size": 0.02, "anchor": "middle", "peso": "bold",
         "g": 0},
        {"t": "Amarilla", "x": 0.25, "y": 0.7, "w": 0.12, "h": 0.08, "size": 0.02, "anchor": "middle", "g": 1},
        {"t": "Prevención", "x": 0.24, "y": 0.8, "w": 0.14, "h": 0.08, "size": 0.02, "anchor": "middle",
         "peso": "bold", "g": 1},
        {"t": "Sin grupo", "x": 0.6, "y": 0.1, "w": 0.2, "h": 0.08, "size": 0.02},
    ]},
}

CASOS_VALIDAR = {
    "valido_completo": TABLERO,
    "valido_minimo": [{"t": "A", "x": 0, "y": 0, "w": 1, "h": 1, "size": 0.05}],
    "roza_el_borde_tolerado": [{"t": "A", "x": 0.9, "y": 0.95, "w": 0.105, "h": 0.055, "size": 0.05}],
    "no_es_lista": {"t": "A"},
    "no_es_objeto": ["A", None],
    "faltan_campos": [{"x": 0.1}],
    "fuera_de_rango_y_cero": [{"t": "A", "x": -0.1, "y": 1.5, "w": 0, "h": 0.1, "size": 0}],
    "booleano_no_es_numero": [{"t": "A", "x": True, "y": 0, "w": 0.1, "h": 0.1, "size": 0.05}],
    "se_sale": [{"t": "A", "x": 0.8, "y": 0.9, "w": 0.3, "h": 0.2, "size": 0.05}],
    "estilos_invalidos": [{"t": "A", "x": 0, "y": 0, "w": 0.1, "h": 0.1, "size": 0.05,
                           "color": "rojo", "peso": "700", "anchor": "left"}],
    "grupo_invalido": [{"t": "A", "x": 0, "y": 0, "w": 0.1, "h": 0.1, "size": 0.05, "g": -1},
                       {"t": "B", "x": 0, "y": 0, "w": 0.1, "h": 0.1, "size": 0.05, "g": 1.5},
                       {"t": "C", "x": 0, "y": 0, "w": 0.1, "h": 0.1, "size": 0.05, "g": True}],
    "estilos_nulos_son_por_defecto": [{"t": "A", "x": 0, "y": 0, "w": 0.1, "h": 0.1, "size": 0.05,
                                       "color": None, "peso": None, "anchor": None}],
}


def main():
    out = {"anchos": list(ANCHOS), "validar": [], "posiciones": []}
    for nombre, rotulos in CASOS_VALIDAR.items():
        out["validar"].append({"nombre": nombre, "rotulos": rotulos, "esperado": validar(rotulos)})
    for nombre, caso in CASOS_POSICIONES.items():
        esperado = {}
        for ancho in ANCHOS:
            alto = round(ancho * caso["aspecto"])
            esperado[str(ancho)] = {"alto": alto, "resultado": posiciones(caso["rotulos"], ancho, alto)}
        out["posiciones"].append({"nombre": nombre, "rotulos": caso["rotulos"], "esperado": esperado})
    path = Path(__file__).with_name("fixtures_rotulos.json")
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{path}: {len(CASOS_VALIDAR)} casos de validar, {len(CASOS_POSICIONES)} de posiciones")


if __name__ == "__main__":
    main()
