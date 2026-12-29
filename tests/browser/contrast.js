// Contrast between the rendered text color and the surface drawn behind it.
export async function contrastRatio(page, foregroundSelector, backgroundSelector) {
  return page.evaluate(
    ([fgSel, bgSel]) => {
      function parseRgb(color) {
        const match = color.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
        if (!match) return null;
        return [Number(match[1]), Number(match[2]), Number(match[3])];
      }
      function luminance([r, g, b]) {
        const channel = (value) => {
          const s = value / 255;
          return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
        };
        return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
      }
      const fgEl = document.querySelector(fgSel);
      const bgEl = document.querySelector(bgSel);
      const fg = parseRgb(getComputedStyle(fgEl).color);
      const bg = parseRgb(getComputedStyle(bgEl).backgroundColor);
      const l1 = luminance(fg);
      const l2 = luminance(bg);
      const lighter = Math.max(l1, l2);
      const darker = Math.min(l1, l2);
      return (lighter + 0.05) / (darker + 0.05);
    },
    [foregroundSelector, backgroundSelector],
  );
}
