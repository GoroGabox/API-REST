/* glosario_md: enlaces automáticos al glosario en el texto de una lección.
 * Port 1:1 de content_pipeline/processors/glosario_match.py (contrato en
 * docs/contenido_lecciones.md, «Términos del glosario»). La webapp y la app Expo lo copian.
 * Debe dar exactamente los segmentos de content_pipeline/review/fixtures_glosario.json.
 *
 * Uso en un renderizador:
 *   const indice = GlosarioMd.construirIndice(leccion.glosario);   // [{slug, formas}]
 *   const enlazados = new Set();                                   // uno por lección
 *   // por cada token text|strong|em de párrafos, listas, celdas y cuerpos de recuadro,
 *   // en orden de documento y fuera de la sección "## Fuente":
 *   GlosarioMd.segmentar(token.v, indice, enlazados)  // → [{v}] | [{v, termino: slug}]
 * Requiere ContenidoMd (contenido_md.js) solo para marcarContenido.
 */
const GlosarioMd = (() => {
  const MIN_FORMA = 3;
  const PALABRA = /^[\p{L}\p{N}]$/u;
  const ENLAZABLES = new Set(["text", "strong", "em"]);

  const normChar = (c) => {
    const n = c.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();
    if (Array.from(n).length === 1) return n;
    const low = c.toLowerCase();
    return Array.from(low).length === 1 ? low : c;
  };
  // Arreglo de caracteres (puntos de código) normalizados: mismo largo que el original.
  const normArr = (s) => Array.from(String(s ?? "")).map(normChar);
  const normalizar = (s) => normArr(s).join("");
  const esPalabra = (c) => c !== undefined && PALABRA.test(c);

  const primeraPalabra = (arr, i = 0) => {
    let j = i;
    while (j < arr.length && esPalabra(arr[j])) j++;
    return arr.slice(i, j).join("");
  };

  function construirIndice(terminos) {
    const indice = new Map();
    const vistos = new Set();
    for (const t of terminos || []) {
      for (const forma of t.formas || []) {
        const f = normalizar(forma).split(/\s+/).filter(Boolean).join(" ");
        const arr = Array.from(f);
        if (arr.length < MIN_FORMA || !esPalabra(arr[0]) || !esPalabra(arr[arr.length - 1])) continue;
        const k = f + "\u0000" + t.slug;
        if (vistos.has(k)) continue;
        vistos.add(k);
        const p = primeraPalabra(arr);
        if (!indice.has(p)) indice.set(p, []);
        indice.get(p).push([arr, f, t.slug]);
      }
    }
    for (const lista of indice.values()) {
      lista.sort((a, b) => b[0].length - a[0].length || (a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0)
        || (String(a[2]) < String(b[2]) ? -1 : String(a[2]) > String(b[2]) ? 1 : 0));
    }
    return indice;
  }

  function segmentar(texto, indice, enlazados) {
    const orig = Array.from(String(texto ?? ""));
    const norm = orig.map(normChar);
    const n = norm.length;
    const out = [];
    let pos = 0, i = 0;
    while (i < n) {
      if (!esPalabra(norm[i]) || (i > 0 && esPalabra(norm[i - 1]))) { i++; continue; }
      let calzo = null;
      for (const [arr, , slug] of indice.get(primeraPalabra(norm, i)) || []) {
        const fin = i + arr.length;
        if (fin > n) continue;
        let ok = true;
        for (let k = 0; k < arr.length; k++) if (norm[i + k] !== arr[k]) { ok = false; break; }
        if (ok && (fin >= n || !esPalabra(norm[fin]))) { calzo = [fin, slug]; break; }
      }
      if (!calzo) { i++; continue; }
      const [fin, slug] = calzo;
      if (!enlazados.has(slug)) {
        enlazados.add(slug);
        if (i > pos) out.push({ v: orig.slice(pos, i).join("") });
        out.push({ v: orig.slice(i, fin).join(""), termino: slug });
        pos = fin;
      }
      i = fin;
    }
    if (pos < n) out.push({ v: orig.slice(pos).join("") });
    return out;
  }

  const esFuente = (h) => h.level <= 2 && normalizar(h.text).trim().startsWith("fuente");

  function* textos(blocks, estado) {
    for (const b of blocks) {
      if (b.t === "heading") { if (b.level <= 2) estado.fuente = esFuente(b); continue; }
      if (estado.fuente) continue;
      if (b.t === "paragraph") yield b.text;
      else if (b.t === "list") yield* b.items;
      else if (b.t === "table") { yield* b.header; for (const r of b.rows) yield* r; }
      else if (b.t === "callout" || b.t === "quote") yield* textos(b.blocks, { fuente: false });
    }
  }

  function marcarContenido(contenido, terminos, md) {
    const Md = md || (typeof ContenidoMd !== "undefined" ? ContenidoMd : require("./contenido_md.js"));
    const indice = construirIndice(terminos);
    const enlazados = new Set();
    const out = [];
    for (const texto of textos(Md.parseBlocks(contenido), { fuente: false })) {
      for (const tok of Md.parseInline(texto)) {
        if (!ENLAZABLES.has(tok.t)) continue;
        for (const seg of segmentar(tok.v, indice, enlazados)) if (seg.termino !== undefined) out.push(seg);
      }
    }
    return out;
  }

  // ¿Esta sección (heading de nivel ≤ 2) es la de fuentes? Para renderizadores por secciones.
  return { MIN_FORMA, normalizar, construirIndice, segmentar, esFuente, marcarContenido };
})();
if (typeof module !== "undefined") module.exports = GlosarioMd;
