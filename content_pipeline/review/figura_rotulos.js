/* figura_rotulos: figuras con rótulos (imagen sin texto + capa de rótulos del cliente).
 * Port 1:1 de content_pipeline/processors/figura_rotulos.py (contrato en
 * docs/contenido_lecciones.md, «Figuras con rótulos»). La webapp y la app Expo lo copian.
 * Debe dar exactamente los casos de content_pipeline/review/fixtures_rotulos.json.
 *
 * Uso en un renderizador (recurso imagen con meta.base_sin_texto y meta.rotulos):
 *   const p = FiguraRotulos.posiciones(meta.rotulos, anchoMostrado, altoMostrado);
 *   // p.modo === "capa":    dibujar base_sin_texto y cada rótulo en left_pct/top_pct/width_pct,
 *   //                       fuente font_px, text-align según anchor, color y peso.
 *   // p.modo === "leyenda": marcador con n en centro_x_px/centro_y_px (solo si marcador);
 *   //                       lista numerada debajo = p.leyenda ([{n, t}], las líneas de un grupo g unidas).
 *   // Sin meta.rotulos o sin soporte: mostrar url (la imagen completa, con texto).
 */
const FiguraRotulos = (() => {
  const MIN_PX = 11;
  const TOLERANCIA = 0.01;
  const BANDA_FILA = 25;
  const ANCHORS = ["start", "middle", "end"];
  const PESOS = ["normal", "bold"];
  const COLOR = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/;
  const CAMPOS_NUM = ["x", "y", "w", "h", "size"];
  const POSITIVOS = ["w", "h", "size"];

  const esNum = (v) => typeof v === "number" && Number.isFinite(v);
  const presente = (v) => v !== undefined && v !== null;
  // Redondeo half-up idéntico al de Python (_r).
  const r2 = (v, dec = 2) => { const f = 10 ** dec; return Math.floor(v * f + 0.5) / f; };

  function erroresRotulo(r, n) {
    const p = `rótulo ${n}`;
    if (r === null || typeof r !== "object" || Array.isArray(r)) return [`${p}: no es un objeto`];
    const err = [];
    if (typeof r.t !== "string" || !r.t.trim()) err.push(`${p}: falta el texto (t)`);
    let numsOk = true;
    for (const k of CAMPOS_NUM) {
      const v = r[k];
      if (!esNum(v)) { err.push(`${p}: ${k} debe ser un número`); numsOk = false; }
      else if (v < 0 || v > 1) { err.push(`${p}: ${k} fuera de 0–1`); numsOk = false; }
      else if (POSITIVOS.includes(k) && v <= 0) { err.push(`${p}: ${k} debe ser mayor que 0`); numsOk = false; }
    }
    if (numsOk) {
      if (r.x + r.w > 1 + TOLERANCIA) err.push(`${p}: se sale por la derecha`);
      if (r.y + r.h > 1 + TOLERANCIA) err.push(`${p}: se sale por abajo`);
    }
    if (presente(r.color) && (typeof r.color !== "string" || !COLOR.test(r.color)))
      err.push(`${p}: color inválido (#rgb o #rrggbb)`);
    if (presente(r.peso) && !PESOS.includes(r.peso)) err.push(`${p}: peso inválido (normal|bold)`);
    if (presente(r.anchor) && !ANCHORS.includes(r.anchor)) err.push(`${p}: anchor inválido (start|middle|end)`);
    if (presente(r.g) && !(typeof r.g === "number" && Number.isInteger(r.g) && r.g >= 0))
      err.push(`${p}: g inválido (entero >= 0)`);
    return err;
  }

  function validar(rotulos) {
    if (!Array.isArray(rotulos)) return ["rotulos debe ser una lista"];
    const err = [];
    rotulos.forEach((r, i) => err.push(...erroresRotulo(r, i + 1)));
    return err;
  }

  function validos(rotulos) {
    if (!Array.isArray(rotulos)) return [];
    const out = [];
    rotulos.forEach((r, i) => { if (erroresRotulo(r, i + 1).length === 0) out.push([i, r]); });
    return out;
  }

  function modo(rotulos, anchoPx, minPx = MIN_PX) {
    for (const [, r] of validos(rotulos)) if (r.size * anchoPx < minPx) return "leyenda";
    return "capa";
  }

  // Oración partida en líneas → espacio (sigue en minúscula, la anterior termina en «:», o la
  // anterior tiene 3+ palabras y no cierra con . ! ?); «ne-» + «cesario» → «necesario»;
  // rótulos distintos («Verde» / «Paso») → « · ». Igual que unir_lineas en Python.
  function unirLineas(lineas) {
    let out = "";
    lineas.forEach((t, k) => {
      if (k === 0) { out = t; return; }
      const prev = lineas[k - 1].trimEnd();
      const c = t.slice(0, 1);
      const minuscula = c !== c.toUpperCase() && c === c.toLowerCase();
      if (prev.endsWith("-") && minuscula) { out = out.trimEnd().slice(0, -1) + t; return; }
      const sigue = prev.endsWith(":") || minuscula ||
        (prev.split(/\s+/).filter(Boolean).length >= 3 && !/[.!?]$/.test(prev));
      out += (sigue ? " " : " · ") + t;
    });
    return out;
  }

  function posiciones(rotulos, anchoPx, altoPx, minPx = MIN_PX) {
    const orden = validos(rotulos).sort((a, b) =>
      (Math.floor(a[1].y * BANDA_FILA) - Math.floor(b[1].y * BANDA_FILA))
      || (a[1].x < b[1].x ? -1 : a[1].x > b[1].x ? 1 : 0)
      || (a[0] - b[0]));
    // Grupo = las líneas de un mismo rótulo (g): un solo número en la leyenda, con el
    // marcador en el centro de la unión de sus cajas; sin g, cada rótulo es su grupo.
    const clave = (i, r) => (presente(r.g) ? "g" + r.g : "i" + i);
    const num = new Map();
    for (const [i, r] of orden) if (!num.has(clave(i, r))) num.set(clave(i, r), num.size + 1);
    const union = new Map();
    for (const [i, r] of orden) {
      const n = num.get(clave(i, r));
      const u = union.get(n) || [r.x, r.y, r.x + r.w, r.y + r.h];
      union.set(n, [Math.min(u[0], r.x), Math.min(u[1], r.y), Math.max(u[2], r.x + r.w), Math.max(u[3], r.y + r.h)]);
    }
    const vistos = new Set(), textos = new Map();
    const out = orden.map(([i, r]) => {
      const n = num.get(clave(i, r));
      const { x, y, w, h } = r;
      const [ux0, uy0, ux1, uy1] = union.get(n);
      if (!textos.has(n)) textos.set(n, []);
      textos.get(n).push(r.t);
      const o = {
        n,
        i,
        t: r.t,
        marcador: !vistos.has(n),
        left_pct: r2(x * 100),
        top_pct: r2(y * 100),
        width_pct: r2(w * 100),
        height_pct: r2(h * 100),
        x_px: r2(x * anchoPx),
        y_px: r2(y * altoPx),
        w_px: r2(w * anchoPx),
        h_px: r2(h * altoPx),
        centro_x_px: r2((ux0 + ux1) / 2 * anchoPx),
        centro_y_px: r2((uy0 + uy1) / 2 * altoPx),
        font_px: r2(r.size * anchoPx),
        anchor: r.anchor || "start",
        peso: r.peso || "normal",
        color: r.color || "#000000",
      };
      vistos.add(n);
      return o;
    });
    const leyenda = [...textos.entries()].sort((a, b) => a[0] - b[0]).map(([n, ts]) => ({ n, t: unirLineas(ts) }));
    return { modo: modo(rotulos, anchoPx, minPx), min_px: minPx, rotulos: out, leyenda };
  }

  return { MIN_PX, validar, modo, posiciones };
})();
if (typeof module !== "undefined") module.exports = FiguraRotulos;
