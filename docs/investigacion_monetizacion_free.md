# Investigación: monetización del tier free y perfil del estudiante

Fecha: 2026-11-25 · Estado: propuesta para discusión (no implementado)

## 1. Pedido

1. En el tier free, en vez de esperar 24 horas para volver a practicar, ofrecer la compra de "vidas", créditos u otros tokens a bajo precio para que el estudiante siga practicando.
2. Armar un perfil con score por estudiante: retorno a la app, tiempo dentro, a qué estímulos responde y si es pagador o no.

## 2. Resumen

- **Sí conviene** cobrar barato por seguir practicando y medir el comportamiento para decidir cuándo ofrecerlo. Es un modelo freemium normal.
- **No conviene** construirlo con dark patterns (urgencia falsa, monedas virtuales confusas, culpa por no pagar, ofertas más agresivas para quien muestra ansiedad). En Chile ya hay riesgo de consumidor (SERNAC) y desde la Ley 21.719 lo hay también de datos personales. Además, varias de estas tácticas rinden en el corto plazo y luego bajan la confianza y la recompra.
- Recomendación: **pase de práctica en pesos** (no vidas ni monedas), con un límite free claro, una oferta que aparece cuando el estudiante topa el límite y un perfil de engagement/propensión que decide **cuándo**, **qué** y **con qué descuento** ofrecer; el precio de lista es el mismo para todos y a los menores no se les ofrece nada (criterio legal en 6.3 y 7).

## 3. Estado actual del producto (lo que hay que cambiar)

- La práctica pública (`tests/generate_free/` + `tests/grade_free/`) es anónima, no persiste y **no tiene límite en el backend** (solo el throttle global de DRF). Si el front aplica una espera de 24 h, es solo en el cliente y se salta fácil.
- Las **vidas se eliminaron** a propósito (`accounts/migrations/0020_remove_hearts`; `accounts/gamification.py` explica que el estudiante paga por acceso y no tiene sentido un recurso limitado). La webapp y la app Expo dependen de ese contrato. Reintroducir vidas implica cambiar los dos clientes y la regla escrita en CLAUDE.md.
- Hoy existe XP, racha y logros, pero **no se registran eventos** de sesión, duración, notificaciones ni exposición a ofertas. El perfil pedido necesita una tabla de eventos nueva.
- La compra B2C mínima es el plan de 7 días (`PlanCurso`). No hay un producto barato de "seguir practicando".

## 4. Dark patterns: qué son y cuáles evitar

Clasificación habitual (Brignull / deceptive.design, informe de la FTC *Bringing Dark Patterns to Light*, 2022):

| Patrón | Ejemplo en este producto | Riesgo | Veredicto |
|---|---|---|---|
| Urgencia o escasez falsa | "Oferta solo por 10 minutos" que se repite siempre | SERNAC lo señaló como práctica frecuente (estudio 2021: 64% de 107 sitios usaba algún patrón) | No usar |
| Confirmshaming | Botón "No, no quiero aprobar el examen" | Reputacional, consumidor | No usar |
| Moneda virtual confusa | Comprar "gemas" que se cambian por vidas en tasas raras | FTC multó a HoYoverse (Genshin Impact) con US$20 M en 2025, entre otras cosas por monedas con tasas confusas | No usar: precio siempre en CLP |
| Castigo artificial | Perder la racha o "vidas" por responder mal, para vender el refill | Contradice el objetivo pedagógico; ya se eliminó | No usar |
| Precio por vulnerabilidad | Subir el precio a quien muestra ansiedad por el examen | Precio diferenciado: no permitido | No usar. Sí se permite más frecuencia de anuncios con aviso de práctica regular y descuentos diferenciados (ver 6.3) |
| Suscripción difícil de cancelar / renovación oculta | Pase que se renueva solo sin aviso | Ley del Consumidor (19.496, reforzada por la 21.398) | No usar |
| Nagging | Popup de compra en cada pregunta | Bajo legal, alto en abandono | Limitar frecuencia |

Hay mecanismos de estímulo **legítimos** que funcionan casi igual de bien:

- **Límite visible y explicado**: "Te quedan 2 de 3 prácticas gratis de hoy". Sin sorpresa.
- **Oferta en el momento de valor**: al topar el límite, justo después de un buen resultado o tras fallar un tema ("Practica Señales sin límite hoy por $990").
- **Progreso y meta**: barra hacia la elegibilidad del examen final, nivel por tema (ya existe `me/temas/`).
- **Racha con protección**: la racha se mantiene, y como mucho se ofrece un "congelador" gratis o como parte del pase. No se vende el miedo a perderla.
- **Recordatorios útiles**: notificación con el tema recomendado, con tope semanal y opción de apagarla.
- **Prueba social verdadera**: "8 de cada 10 que practican 15 min diarios aprueban" solo si sale de los datos reales (`Prueba` y `Certificado`).

## 5. Propuesta de monetización del free

**Producto: pase de práctica, en pesos, sin moneda virtual.**

| Opción | Precio sugerido | Qué da |
|---|---|---|
| Free | $0 | 3 prácticas al día (Calentamiento 10 preguntas o Temática 15), sin examen final, sin lecciones |
| Pase 24 h | $990 | Práctica ilimitada en el Gimnasio por 24 h |
| Pack 10 prácticas | $1.990 | 10 prácticas que no vencen en 30 días |
| Plan 7/14/35 días (existente) | `PlanCurso` | Curso completo + examen final + certificado |

Razones:

- **Pase antes que vidas**: no castiga los errores (equivocarse es como se aprende para un examen teórico), es fácil de entender y no choca con la decisión de diseño de quitar las vidas.
- **Pack antes que micropago suelto**: cada transacción Webpay tiene costo de comisión; montos de $500 dejan poco margen. Agrupar mejora el margen.
- **Escalera de upgrade**: el pase debe mostrar cuánto falta para el plan completo ("Con 2 pases más pagas lo mismo que 7 días con curso y certificado"). El objetivo no es vivir de micropagos sino convertir al plan.
- **El límite debe vivir en el backend**: hoy la práctica free es anónima. Exigir cuenta (registro gratis) para la práctica free da tres cosas: límite confiable, base para el perfil y un usuario a quien ofrecerle el pase. Opción intermedia: 1 práctica anónima y el resto con cuenta.

Encaje técnico (cuando se decida implementar):

- Nuevo `item_type='pase'` en el flujo unificado `pay_init`/`pay_confirm`, con su propio formato de `buy_order` (por ejemplo `pase_<tipo>_<usuario>`, ≤ 26 caracteres) y monto autoritativo en el servidor, como ya se hace con `precio_plan`.
- Modelo `PasePractica` (usuario, tipo 24h|pack, `valido_hasta`, `prácticas_restantes`, venta).
- Gate en `tests/generate/` para usuarios sin acceso de curso: cuenta las `Prueba` de práctica del día y consulta el pase. Respuesta 402/403 con `razon: limite_free` y la oferta, igual que la elegibilidad del examen final.

## 6. Perfil del estudiante con score

### 6.1 Datos a registrar (tabla de eventos nueva)

`EventoUso(usuario, tipo, momento, sesion_id, meta JSON)`, con tipos como `sesion_inicio`, `sesion_fin`, `prueba_iniciada`, `prueba_entregada`, `leccion_abierta`, `limite_alcanzado`, `oferta_vista`, `oferta_click`, `oferta_cerrada`, `notificacion_enviada`, `notificacion_abierta`, `pago_iniciado`, `pago_ok`. Parte ya existe y se puede derivar sin evento nuevo: `Prueba.creada_en`, `IntentoPago`, `Venta`, `Notificacion`.

La duración de sesión la reporta el cliente (heartbeat cada 30–60 s o fin de sesión); el backend solo la acota (máximo razonable por sesión).

### 6.2 Scores

Calcularlos en una tarea diaria (como `tareas_suscripciones`) y guardarlos en `PerfilUso` (1:1 con usuario):

| Score | Señales | Uso |
|---|---|---|
| Engagement (0–100) | Días activos en los últimos 14, minutos promedio por sesión, pruebas entregadas, racha | Detectar usuarios activos |
| Riesgo de abandono (0–100) | Días desde la última sesión, caída de frecuencia frente a su propio promedio, notificaciones ignoradas | Decidir un recordatorio útil |
| Respuesta a estímulos | Tasa de apertura por tipo de notificación, hora en que vuelve, tasa de click por tipo de oferta | Elegir canal y horario |
| Propensión a pagar (0–1) | Veces que topó el límite, ofertas vistas → click, `IntentoPago` iniciado y abandonado, compras previas | Decidir cuándo mostrar la oferta |
| Segmento | Pagador, ex pagador, free activo, free en riesgo, dormido | Reportes y campañas |

Empezar con reglas y pesos simples (fáciles de explicar y auditar). Pasar a un modelo (regresión logística) solo con datos suficientes, unos miles de usuarios con conversiones.

### 6.3 Para qué se puede usar y para qué no

Criterio validado con abogado (2026-11-26).

Sí:

- Elegir **momento y canal** de la oferta y de los recordatorios.
- **Descuentos diferenciados según el score del perfil.** El precio de lista del pase y de los planes es el mismo para todos; lo que varía es el descuento que se ofrece a cada uno (por ejemplo, un cupón de 20% al usuario con alta propensión que abandonó un pago).
- **Más anuncios a quien muestra señales de ansiedad** (muchas sesiones seguidas o de madrugada, reintentos seguidos tras reprobar), con una condición: **cada anuncio** que vea ese usuario debe informarle también que no es necesario practicar todo de golpe y que practicar de forma regular rinde más.
- Topes de frecuencia: no mostrar la oferta a quien la cerró 3 veces en la semana.
- Reportes en la sección Comercial (embudo free → pase → plan, retención D1/D7/D30).

No:

- **Precios diferenciados**: el precio de lista nunca cambia según la persona o su score.
- Anuncios a usuarios con señal de ansiedad **sin** el mensaje sobre la práctica regular.
- **Ofertas a menores: prohibidas.** Hay que saber la edad (fecha de nacimiento en el registro) y excluir a los menores de toda oferta, descuento y anuncio de compra, personalizado o no.

## 7. Marco legal y de cumplimiento (Chile)

- **Ley del Consumidor** (19.496, con la Ley Pro Consumidor 21.398): información veraz y oportuna sobre precio y condiciones, sin publicidad engañosa. Las urgencias falsas y las condiciones ocultas caen aquí. El SERNAC ya estudió los patrones oscuros en el comercio electrónico (2021) y anunció fiscalización.
- **Ley 21.719 de protección de datos personales**: publicada el 13-12-2024, entra en vigor el **1-12-2026** según el texto vigente. Hay un proyecto para postergarla hasta 2027 que aún no es ley. Crea la Agencia de Protección de Datos y multas de hasta 20.000 UTM o 4% de los ingresos anuales. Para el perfil de este documento implica, como mínimo:
  - informar al usuario, al crear la cuenta free, que sus datos se usarán para perfilarlo con fines de marketing;
  - informarle que tiene derecho a oponerse. Si se opone, no usa la cuenta free; si usa la cuenta free, es porque acepta (criterio del abogado, 2026-11-26);
  - minimización y plazo de retención de los eventos (por ejemplo agregar y borrar el detalle a los 12 meses).
  - En la práctica: un aviso claro en el registro free ("Usamos tus datos de uso para personalizar ofertas. Si no estás de acuerdo, no crees la cuenta gratis") y el mismo texto en la política de privacidad, guardando la versión aceptada y la fecha por usuario.
- **Referencia internacional**: la FTC (EE. UU.) y la UE (Digital Services Act, art. 25) ya sancionan o prohíben patrones oscuros. El caso Genshin Impact (US$20 M, 2025) es el ejemplo más cercano a "tokens dentro de una app".

## 8. Métricas para evaluar el experimento

- Conversión free → pase y free → plan (la principal: el pase no debe canibalizar el plan).
- Retención D1/D7 de usuarios free, antes y después del límite.
- Ingreso por usuario free activo.
- Tasa de aprobación del examen final (no debe bajar: es la promesa del producto).
- Reclamos y solicitudes de reembolso.

Hacerlo como A/B (límite de 3 vs 5 prácticas diarias, pase vs pack) con un grupo de control sin oferta.

## 9. Próximos pasos sugeridos

1. Decidir el modelo (pase vs vidas) y si la práctica free exige cuenta.
2. Redactar el aviso de perfilamiento del registro free y la política de privacidad (criterio legal ya validado, 2026-11-26); pedir fecha de nacimiento para excluir a menores de las ofertas.
3. Backend: `EventoUso`, gate de límite free, `PasePractica` + `item_type='pase'`, tarea diaria de scores.
4. Clientes (webapp y Expo): contador de prácticas, pantalla de oferta, heartbeat de sesión, opt-out de recordatorios.
5. Panel admin: embudo y segmentos en la sección Comercial.

## Fuentes

- SERNAC, estudio de patrones oscuros en el comercio electrónico (2021): https://www.sernac.cl/604/w3-article-62982.html · cobertura: https://www.pauta.cl/actualidad/2021/08/04/sernac-evidencia-patrones-oscuros-utilizados-por-el-comercio-electronico.html
- Ley 21.719, vigencia y postergación: https://iapp.org/news/a/d-a-de-la-pdp-en-chile-estamos-preparados-para-la-entrada-en-vigor-de-la-normativa · https://www.garrigues.com/es_ES/noticia/chile-ejecutivo-presenta-proyecto-postergar-entrada-vigor-nueva-ley-proteccion-datos.md · https://usercentrics.com/es/knowledge-hub/ley-proteccion-datos-chile/
- FTC y HoYoverse (Genshin Impact), 2025: https://ftc.gov/business-guidance/blog/2025/01/level-tips-businesses-ftcs-settlement-genshin-impact-developer-hoyoverse · https://www.deceptive.design/articles/genshin-impact-game-developer-will-be-banned-from-selling-lootboxes-to-teens-under-16-without-parental-consent-pay-a-20-million-fine-to-settle-ftc-charges
