# Contenido de lecciones: Markdown y componentes

Contrato del texto de `Leccion.contenido` (lecciones de lectura). Lo producen el redactor del pipeline y el editor en la Brújula; lo muestran la webapp (`autotest_website`), la app (`AutoTestExpoApp`) y la Brújula.

**Implementación de referencia:** `content_pipeline/processors/content_blocks.py`.
**Port en JS:** `content_pipeline/review/contenido_md.js`. La Brújula lo embebe; la webapp y la app lo copian.
**Casos compartidos:** `content_pipeline/review/fixtures_contenido.json`. Cada renderizador debe producir exactamente esos bloques y tokens. Si cambias el contrato, regenera los fixtures con `python -m content_pipeline.review.fixtures_contenido` y actualiza los cuatro renderizadores. `tests/test_content_blocks.py` verifica Python y JS contra los fixtures, y que la Brújula embeba una copia idéntica de `contenido_md.js`.

## Bloques

| Bloque | Sintaxis | Modelo |
|---|---|---|
| Sección | `# Título`, `## Desarrollo` | `heading {level, text}`. Los clientes agrupan por `#`/`##`. |
| Subtítulo | `### Texto` | `heading {level: 3, text}` |
| Párrafo | líneas seguidas; una línea en blanco separa | `paragraph {text}`; las líneas se unen con un espacio |
| Lista | `- `, `* `, `+ ` o `1.` / `1)`; una línea indentada continúa el ítem | `list {ordered, items}`; sin anidar |
| Figura | `{{figura:F-xxxx}}` en su propia línea | `figura {id}`; se resuelve con el `LeccionRecurso` de esa `clave` |
| Modelo 3D | `{{modelo:<escena>}}` o `{{modelo:<escena>:<fase>}}` en su propia línea | `modelo {id, fase}`; visor 3D de mecánica (21 escenas, `public/mecanica/visor.html` en la web, `assets/mecanica/visor.html` en la app). escena desconocida: el cliente no muestra nada; fase desconocida: abre en el primer paso. Escena nueva = título en `MODELOS_3D` de la web y de la app |
| Recuadro | ver abajo | `callout {tipo, titulo, blocks}` |
| Tabla | ver abajo | `table {titulo, align, header, rows}` |
| Cita | `> texto`, sin etiqueta | `quote {blocks}` |
| Código | entre ```` ``` ```` | `code {text}` |
| Separador | `---` | `hr` |

## Texto de línea

`**negrita**` o `__negrita__`, `*cursiva*` o `_cursiva_`, `` `código` `` y `[texto](https://…)` (solo http/https).

Los tokens son `text | strong | em | code | link` y no se anidan. Un `_` dentro de una palabra (`snake_case`) no abre cursiva.

## Recuadros (alerta estilo GitHub)

```md
> [!DEBES_SABER] Título opcional
> Cuerpo del recuadro, con **negritas** y viñetas:
> - Uno.
> - Dos.
```

- La etiqueta va en la primera línea de la cita. El tipo no distingue mayúsculas.
- El texto que sigue a la etiqueta es el título; sin título, se usa el rótulo del tipo.
- El cuerpo admite párrafos, listas y figuras; **no** admite recuadros ni tablas.
- Un renderizador sin soporte lo muestra como una cita normal: el contenido no se pierde.

| Tipo | Rótulo | Cuándo (solo si el libro lo dice) | Color claro / oscuro | Ícono sugerido |
|---|---|---|---|---|
| `NORMA` | Norma y sanción | Obligaciones legales, prohibiciones, multas, suspensiones | `#C0392B` / `#E57368` | mazo / balanza |
| `ATENCION` | Atención | Riesgos y advertencias de seguridad | `#B7791F` / `#E6B45E` | alerta |
| `DEBES_SABER` | Debes saber | Datos centrales que se evalúan; recuadros «DEBES SABER» del libro | `#005776` / `#5BB2D6` | libro / estrella |
| `DATO` | Dato | Cifras, estadísticas, definiciones | franja `#E8D7BD`, fondo `#F7EFDE` / `#3A3226`, ícono en tinta | gráfico |
| `CONSEJO` | Consejo | Recomendaciones prácticas | `#2E7D57` / `#5EC48F` | foco |

**Estilo** (identidad AutoTest):
- franja izquierda de 5 px del color del tipo;
- fondo con el color al 10-14 %;
- burbuja con ícono;
- rótulo o título en Switzer Semibold, mayúsculas espaciadas;
- cuerpo en Switzer Regular color tinta (`#1C2833`, o `#F1F5F9` en oscuro);
- radio 18;
- sin sombra en modo oscuro.

El color nunca va solo: siempre lleva ícono y rótulo. Un tipo desconocido se muestra como cita.

## Tablas (GFM)

```md
Tabla: Estadísticas en Chile
| Indicador | Valor |
|---|---:|
| Siniestros al año | 82.000 |
```

- Toda fila empieza con `|`. La segunda línea separa el encabezado y marca la alineación (`:---` izquierda, `:---:` centro, `---:` derecha).
- `Tabla: …`, en la línea inmediatamente anterior, es el título (opcional).
- `\|` es una barra literal dentro de una celda. Las celdas admiten texto de línea.
- Máximo 6 columnas. En pantallas angostas la tabla se desplaza horizontalmente.
- Estilo: encabezado en beige `#F7EFDE` (en oscuro `#1E2730`), Switzer Semibold, filas alternadas y bordes `#D8C7A8` (en oscuro `#26323C`).

## Dónde van

Los recuadros y las tablas van solo en las secciones de lectura: **Desarrollo, Introducción, Aplicación práctica y Ejemplo aplicado**. Se recomiendan hasta 4 recuadros por lección (el redactor usa hasta 3).

## Validación (`validate_components`, dentro de `validate_generated_course`)

- **Errores** (bloquean `import_course`): tipo de recuadro desconocido; recuadro vacío, anidado o con una tabla adentro; tabla sin filas, con más de 6 columnas o con filas de otro ancho.
- **Advertencias:** componentes fuera de las secciones de lectura, o más de 4 recuadros.

## Texto plano (`strip_components`)

El guion de audio, el juez y la auditoría de cifras y anclaje reciben el texto sin sintaxis de componentes, a través de `figure_markers.strip_markers`:
- los recuadros quedan como su título más el cuerpo;
- cada fila de tabla queda como una frase «Encabezado: valor; …» (sus cifras se siguen auditando).

## Términos del glosario (enlaces automáticos)

El texto guardado **no** marca los términos: cada cliente los enlaza al mostrar la lección. `GET lessons/<id>/` (y el manifest offline) trae `glosario: [{id, slug, termino, formas, significado, imagen_url, imagen_pie, categoria_nombre}]`, los términos que aparecen, en orden de 1.ª aparición.

**Referencia:** `content_pipeline/processors/glosario_match.py`. **Port en JS:** `content_pipeline/review/glosario_md.js` (la webapp y la app lo copian). **Casos:** `content_pipeline/review/fixtures_glosario.json` (regenerar con `python -m content_pipeline.review.fixtures_glosario`; `tests/test_glosario_pipeline.py` verifica Python y JS).

Reglas:
- Comparación sin tildes ni mayúsculas, carácter a carácter; una forma calza solo entre límites de palabra (letra o dígito a los lados = no calza).
- En cada inicio de palabra se prueba primero la forma más larga; lo calzado se consume.
- Cada término se enlaza **una vez por lección** (1.ª aparición); las repeticiones se consumen sin enlazar. Un solo conjunto de enlazados por lección, aunque el cliente la muestre por secciones.
- Se recorren, en orden de documento, los tokens `text`, `strong` y `em` de párrafos, listas, celdas de tabla (encabezado y filas) y el cuerpo de recuadros y citas. **No** se enlazan títulos (`heading`), títulos de recuadro o tabla, `code`, `link`, ni nada dentro de la sección `## Fuente` (hasta el siguiente `#`/`##`).
- Formas de menos de 3 caracteres no se enlazan.

Uso: `indice = GlosarioMd.construirIndice(leccion.glosario)`, `enlazados = new Set()` por lección y `GlosarioMd.segmentar(token.v, indice, enlazados)` por token → `[{v}]` / `[{v, termino: slug}]`. Al tocar un término: tarjeta con `significado` e `imagen_url` y botón «Ver en glosario» → ficha `glosary/<slug>/`.

## Figuras con rótulos (imagen sin texto + capa)

Algunas figuras traen rótulos que en un celular quedan ilegibles o cortados (tableros, láminas anchas). Para esas, el recurso trae la imagen **sin texto** y los rótulos aparte; el cliente los dibuja encima, a cualquier ancho.

**Referencia:** `content_pipeline/processors/figura_rotulos.py`. **Port en JS:** `content_pipeline/review/figura_rotulos.js` (la webapp y la app lo copian). **Casos:** `content_pipeline/review/fixtures_rotulos.json`, con anchos de 360 y 1024 px (regenerar con `python -m content_pipeline.review.fixtures_rotulos`; `tests/test_figura_rotulos.py` verifica Python y JS con node).

### Datos

`LeccionRecurso.meta` de una figura (`tipo: imagen`) puede sumar:

- `base_sin_texto`: URL de la misma imagen sin los rótulos.
- `rotulos`: `[{t, x, y, w, h, size, color?, peso?, anchor?, g?}]`.
  - `x, y` es la esquina superior izquierda de la caja del texto y `w, h` su tamaño.
  - `size` es el tamaño de la fuente.
  - Todo va en **fracción de la imagen (0–1)**: `x`, `w` y `size` del ancho; `y` y `h` del alto.
  - `anchor` alinea el texto en su caja: `start` (por defecto), `middle` o `end`.
  - `peso` es `normal` (por defecto) o `bold`.
  - `color` es `#rgb` o `#rrggbb` (por defecto `#000000`).
  - `g` (entero ≥ 0, opcional) agrupa las líneas de un mismo rótulo de varias líneas («Verde» / «Paso»): en la capa se dibujan por separado, pero en el modo leyenda llevan un solo número.

`url` sigue siendo la imagen completa, con texto: **un cliente sin soporte usa `url`** y no ve ningún cambio. `validar(rotulos)` lista los errores. `import_course` descarta una capa inválida (`rotulos_invalidos`) y conserva la de la BD si un JSON re-importado no la trae y la `url` es la misma.

También la traen:
- La ficha del glosario (`glosary/`): `imagen_base_sin_texto` e `imagen_rotulos`, leídos de `imagen_recurso.meta`. Si no aplican, van `''` y `[]`, y la ficha usa `imagen_url`.
- La tarjeta `glosario` de cada lección.
- El manifest offline incluye la base como un archivo más: `id` `r<recurso>-base` o `g<término>-base`, con `variante: "base_sin_texto"`.

### Reglas del cliente

- **Capa** (`modo === "capa"`): se dibuja `base_sin_texto` y encima cada rótulo como texto HTML o nativo, con posición absoluta en % (`left_pct`, `top_pct`, `width_pct`, `height_pct`).
  - El tamaño de la fuente es `size × ancho mostrado` (`font_px`).
  - El texto se alinea según `anchor` (`text-align`), con su color y su peso.
- **Leyenda**: si algún rótulo queda **bajo 11 px** (`MIN_PX`) al ancho mostrado, la figura pasa a modo leyenda.
  - Cada rótulo se reemplaza por un marcador numerado `n` en (`centro_x_px`, `centro_y_px`), solo donde `marcador` es verdadero (la primera línea de cada grupo; el centro es el de la unión del grupo). Al tocarlo se ve su texto.
  - Debajo de la figura va la lista numerada de `leyenda` (`n. t`; las líneas de un grupo se unen con un espacio si son una oración partida —la siguiente empieza en minúscula, la anterior termina en «:», o la anterior tiene 3 palabras o más y no cierra con «.», «!» o «?»—, sin guion si una palabra quedó cortada («ne-» + «cesario»), y con « · » si son rótulos distintos), en orden de lectura: filas de arriba abajo y, dentro de cada fila, de izquierda a derecha. Es lo que lee el lector de pantalla.
- **Zoom**: al tocar la figura se abre a pantalla completa con zoom. Ahí se recalcula `posiciones` con el ancho de la pantalla y los rótulos se ven en su lugar (capa).
- **Glosario**: el texto de un rótulo (en la capa, en el marcador y en la lista) se enlaza con `glosario_md.js` (`segmentar`), con la misma tarjeta de la lección. Cada figura usa su propio conjunto de enlazados: un término ya enlazado en el texto también se enlaza en la figura. El índice es el de la lección (`leccion.glosario`); en la ficha del glosario, el del término.
- Recalcular al cambiar el ancho mostrado (rotar el teléfono, cambiar el tamaño de la ventana).

Uso: `const p = FiguraRotulos.posiciones(meta.rotulos, anchoMostrado, altoMostrado)` → `{modo, min_px, leyenda: [{n, t}], rotulos: [{n, i, t, marcador, left_pct, top_pct, width_pct, height_pct, x_px, y_px, w_px, h_px, centro_x_px, centro_y_px, font_px, anchor, peso, color}]}`.
- `i` es el índice en `meta.rotulos`.
- **El texto de una señal nunca va a la capa**: es parte de la señal y se queda en la imagen (los extractores lo detectan; ver `curso_html.rotulos_svg`).
- **Qué otro texto no va a la capa** (lo deciden los extractores; los clientes solo dibujan `meta.rotulos`):
  - **Cifras** (`figura_rotulos.es_cifra`): números, medidas, la unidad de una escala o letras sueltas («0 25 50 … metros», «1001», «4 cm», «S», «131»). Son parte del dibujo y se quedan en la imagen; en la leyenda serían una lista absurda.
  - **Título** de la infografía y **prosa** del libro (el cuadro de texto en que está la figura, ítems con viñeta): la figura se recorta al dibujo y ese texto se borra del render (`images.clasificar_textos` + `zona_grafica`). Queda en `meta.texto_libro` como registro; los clientes no lo usan.
  - Si tras recortar los rótulos ya se leen, la figura no lleva capa.
- Los rótulos inválidos se omiten.
- Px y % van redondeados a 2 decimales (half-up, igual en Python y JS).
- `FiguraRotulos.modo(rotulos, anchoPx)` da solo el modo.
