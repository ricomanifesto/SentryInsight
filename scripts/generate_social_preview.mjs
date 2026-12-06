#!/usr/bin/env node
/**
 * Generate the SentryInsight 1280x640 social preview card (assets/social-preview.png).
 *
 * Renders an offline HTML and Canvas editorial layout with a petrol-teal
 * hydrographic wave-line specimen plate at 2x supersampled resolution using
 * Playwright Chromium, then downsamples cleanly to an 8-bit RGB PNG.
 */

import { writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { deflateSync } from "node:zlib";
import { chromium } from "@playwright/test";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, "..");
const OUTPUT_PATH = path.join(REPO_ROOT, "assets", "social-preview.png");

const WIDTH = 1280;
const HEIGHT = 640;

const CRC_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let i = 0; i < 256; i += 1) {
    let c = i;
    for (let k = 0; k < 8; k += 1) {
      c = (c & 1) !== 0 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    }
    table[i] = c >>> 0;
  }
  return table;
})();

function crc32(buffer) {
  let crc = 0xffffffff;
  for (let i = 0; i < buffer.length; i += 1) {
    crc = CRC_TABLE[(crc ^ buffer[i]) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function makeChunk(type, data) {
  const typeBytes = Buffer.from(type, "ascii");
  const lengthBytes = Buffer.alloc(4);
  lengthBytes.writeUInt32BE(data.length, 0);
  const crcInput = Buffer.concat([typeBytes, data]);
  const crcBytes = Buffer.alloc(4);
  crcBytes.writeUInt32BE(crc32(crcInput), 0);
  return Buffer.concat([lengthBytes, typeBytes, data, crcBytes]);
}

function paethPredictor(a, b, c) {
  const p = a + b - c;
  const pa = Math.abs(p - a);
  const pb = Math.abs(p - b);
  const pc = Math.abs(p - c);
  if (pa <= pb && pa <= pc) {
    return a;
  }
  if (pb <= pc) {
    return b;
  }
  return c;
}

function encodeRgbPng(width, height, rgbBytes) {
  const bpp = 3;
  const stride = width * bpp;
  const filtered = Buffer.alloc(height * (1 + stride));
  const candidates = [
    Buffer.alloc(stride),
    Buffer.alloc(stride),
    Buffer.alloc(stride),
    Buffer.alloc(stride),
    Buffer.alloc(stride),
  ];

  for (let y = 0; y < height; y += 1) {
    const rowStart = y * stride;
    const prevStart = (y - 1) * stride;

    for (let x = 0; x < stride; x += 1) {
      const cur = rgbBytes[rowStart + x];
      const left = x >= bpp ? rgbBytes[rowStart + x - bpp] : 0;
      const up = y > 0 ? rgbBytes[prevStart + x] : 0;
      const upLeft = y > 0 && x >= bpp ? rgbBytes[prevStart + x - bpp] : 0;

      candidates[0][x] = cur;
      candidates[1][x] = (cur - left) & 0xff;
      candidates[2][x] = (cur - up) & 0xff;
      candidates[3][x] = (cur - ((left + up) >> 1)) & 0xff;
      candidates[4][x] = (cur - paethPredictor(left, up, upLeft)) & 0xff;
    }

    let bestFilter = 0;
    let bestScore = Number.POSITIVE_INFINITY;
    for (let f = 0; f < 5; f += 1) {
      let score = 0;
      const buf = candidates[f];
      for (let x = 0; x < stride; x += 1) {
        const v = buf[x];
        score += v < 128 ? v : 256 - v;
      }
      if (score < bestScore) {
        bestScore = score;
        bestFilter = f;
      }
    }

    const outOffset = y * (1 + stride);
    filtered[outOffset] = bestFilter;
    candidates[bestFilter].copy(filtered, outOffset + 1);
  }

  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8; // 8-bit depth
  ihdr[9] = 2; // RGB color type
  ihdr[10] = 0; // deflate compression
  ihdr[11] = 0; // default filter method
  ihdr[12] = 0; // non-interlaced

  const srgb = Buffer.from([0]); // perceptual intent
  const idat = deflateSync(filtered, { level: 9 });

  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    makeChunk("IHDR", ihdr),
    makeChunk("sRGB", srgb),
    makeChunk("IDAT", idat),
    makeChunk("IEND", Buffer.alloc(0)),
  ]);
}

function buildCardHtml() {
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<style>
  * {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
  }

  html, body {
    width: 1280px;
    height: 640px;
    overflow: hidden;
    background: #F4F7F9;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", "Helvetica Neue", Arial, sans-serif;
    -webkit-font-smoothing: antialiased;
    text-rendering: geometricPrecision;
  }

  .card {
    position: relative;
    width: 1280px;
    height: 640px;
    background: #F4F7F9;
  }

  .kicker {
    position: absolute;
    left: 64px;
    top: 96px;
    font-size: 18px;
    font-weight: 700;
    line-height: 1;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    color: #235F73;
  }

  .top-rule {
    position: absolute;
    left: 64px;
    top: 140px;
    width: 636px;
    height: 3px;
    background: #235F73;
  }

  .headline {
    position: absolute;
    left: 64px;
    top: 182px;
    width: 672px;
    font-size: 54px;
    font-weight: 700;
    line-height: 1.1;
    letter-spacing: -0.03em;
    color: #17212B;
  }

  .description {
    position: absolute;
    left: 64px;
    top: 338px;
    max-width: 620px;
    font-size: 25px;
    font-weight: 400;
    line-height: 1.42;
    letter-spacing: -0.005em;
    color: #435261;
  }

  .bottom-rule {
    position: absolute;
    left: 64px;
    top: 504px;
    width: 556px;
    height: 2px;
    background: #DCE3E8;
  }

  .bottom-rule-lead {
    position: absolute;
    left: 0;
    top: 0;
    width: 72px;
    height: 2px;
    background: #17212B;
  }

  .domain {
    position: absolute;
    left: 64px;
    top: 528px;
    font-size: 22px;
    font-weight: 600;
    line-height: 1.2;
    letter-spacing: -0.01em;
    color: #17212B;
  }

  .plate-matte {
    position: absolute;
    left: 816px;
    top: 76px;
    width: 412px;
    height: 512px;
    background: #DCE3E8;
  }

  #specimen-plate {
    position: absolute;
    left: 804px;
    top: 64px;
    width: 412px;
    height: 512px;
    display: block;
  }
</style>
</head>
<body>
  <main class="card">
    <div class="kicker">SENTRYINSIGHT</div>
    <div class="top-rule"></div>
    <h1 class="headline">Active Exploitation<br />Reports</h1>
    <p class="description">Dated CVE triage with linked reporting and<br />automatic retention of verified reports.</p>
    <div class="bottom-rule"><div class="bottom-rule-lead"></div></div>
    <div class="domain">sentryinsight.ricomanifesto.com</div>
    <div class="plate-matte"></div>
    <canvas id="specimen-plate" width="824" height="1024"></canvas>
  </main>

  <script>
    (() => {
      const canvas = document.getElementById("specimen-plate");
      const ctx = canvas.getContext("2d");
      const scale = 2;
      const plateW = 412;
      const plateH = 512;

      function createPrng(seed) {
        let state = seed >>> 0;
        return () => {
          state = (state + 0x6d2b79f5) >>> 0;
          let t = Math.imul(state ^ (state >>> 15), 1 | state);
          t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
          return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
        };
      }

      const stops = [
        { pos: 0.0, rgb: [0xc8, 0xd5, 0xc7] },
        { pos: 0.25, rgb: [0x86, 0xb1, 0xac] },
        { pos: 0.5, rgb: [0x3e, 0x76, 0x7e] },
        { pos: 0.75, rgb: [0x17, 0x3c, 0x4a] },
        { pos: 1.0, rgb: [0x0a, 0x1a, 0x24] },
      ];

      function sampleGradient(t) {
        const clamped = Math.max(0, Math.min(1, t));
        for (let i = 0; i < stops.length - 1; i += 1) {
          const a = stops[i];
          const b = stops[i + 1];
          if (clamped <= b.pos) {
            const local = (clamped - a.pos) / (b.pos - a.pos);
            return [
              a.rgb[0] + (b.rgb[0] - a.rgb[0]) * local,
              a.rgb[1] + (b.rgb[1] - a.rgb[1]) * local,
              a.rgb[2] + (b.rgb[2] - a.rgb[2]) * local,
            ];
          }
        }
        return stops[stops.length - 1].rgb;
      }

      // Render 5-stop vertical gradient with deterministic ~2% fine luminance grain
      // at 1x plate resolution (written into 2x2 blocks) to eliminate banding cleanly.
      const imgData = ctx.createImageData(plateW * scale, plateH * scale);
      const data = imgData.data;
      const randGrain = createPrng(0x53454e54);

      for (let py = 0; py < plateH; py += 1) {
        const [baseR, baseG, baseB] = sampleGradient(py / (plateH - 1));
        for (let px = 0; px < plateW; px += 1) {
          // Triangular distribution in [-1, 1] scaled to ~2% luminance amplitude.
          const grain = (randGrain() - randGrain()) * 5.2;
          const r = Math.max(0, Math.min(255, Math.round(baseR + grain)));
          const g = Math.max(0, Math.min(255, Math.round(baseG + grain)));
          const b = Math.max(0, Math.min(255, Math.round(baseB + grain)));

          for (let sy = 0; sy < scale; sy += 1) {
            for (let sx = 0; sx < scale; sx += 1) {
              const idx = ((py * scale + sy) * (plateW * scale) + (px * scale + sx)) * 4;
              data[idx] = r;
              data[idx + 1] = g;
              data[idx + 2] = b;
              data[idx + 3] = 255;
            }
          }
        }
      }
      ctx.putImageData(imgData, 0, 0);

      ctx.save();
      ctx.scale(scale, scale);

      // Deterministic seeded hydrographic wave lines spaced every 14px vertically.
      const randWave = createPrng(0x235f7301);
      const pitch = 14;
      const basePhase1 = randWave() * Math.PI * 2;
      const basePhase2 = randWave() * Math.PI * 2;
      const basePhase3 = randWave() * Math.PI * 2;

      ctx.lineWidth = 1.25;
      ctx.lineCap = "round";
      ctx.lineJoin = "round";

      let rowIndex = 0;
      for (let baseY = 12; baseY <= plateH - 10; baseY += pitch) {
        const t = baseY / plateH;
        // Transition smoothly from soft crisp white to cool light cyan in the deep abyssal zone.
        const blend = Math.max(0, Math.min(1, (t - 0.35) / 0.55));
        const cr = Math.round(255 + (180 - 255) * blend);
        const cg = Math.round(255 + (228 - 255) * blend);
        const cb = Math.round(255 + (239 - 255) * blend);
        const ca = (0.26 + (0.22 - 0.26) * blend).toFixed(3);
        ctx.strokeStyle = \`rgba(\${cr}, \${cg}, \${cb}, \${ca})\`;

        const phaseDrift = (randWave() - 0.5) * 0.14;
        const p1 = basePhase1 + rowIndex * 0.24 + phaseDrift;
        const p2 = basePhase2 - rowIndex * 0.17 + phaseDrift * 1.4;
        const p3 = basePhase3 + rowIndex * 0.31;

        ctx.beginPath();
        for (let x = -6; x <= plateW + 6; x += 2) {
          const u = x / plateW;
          const envelope = 0.86 + 0.14 * Math.sin(u * Math.PI);
          const dy =
            envelope *
            (2.15 * Math.sin(u * Math.PI * 2.35 + p1) +
              1.0 * Math.sin(u * Math.PI * 4.7 + p2) +
              0.42 * Math.cos(u * Math.PI * 7.2 + p3));
          const y = baseY + dy;
          if (x === -6) {
            ctx.moveTo(x, y);
          } else {
            ctx.lineTo(x, y);
          }
        }
        ctx.stroke();
        rowIndex += 1;
      }

      // Crisp 1px inset hairline border (18px inside the plate).
      ctx.strokeStyle = "rgba(255, 255, 255, 0.28)";
      ctx.lineWidth = 1;
      ctx.strokeRect(18.5, 18.5, plateW - 37, plateH - 37);

      // Minimal architectural verification-gate bar and stepped plinth motif
      // positioned in the lower deep-teal third (plate-local y: 382..440,
      // locking the plinth baseline to the left bottom-rule axis at y=504 and
      // staying well above the lower color-sample band at plate-local y: 481..501).
      const cx = plateW / 2;
      const gateY = 396;
      const gateHalfW = 72;
      const apertureHalfW = 14;
      const plinth1Y = 422;
      const plinth2Y = 440;

      // Primary verification-gate lintel bar with crisp center calibration notch.
      ctx.fillStyle = "rgba(237, 243, 246, 0.78)";
      ctx.fillRect(cx - gateHalfW, gateY - 1.5, gateHalfW - apertureHalfW, 3);
      ctx.fillRect(cx + apertureHalfW, gateY - 1.5, gateHalfW - apertureHalfW, 3);

      // Centered slender vertical verification index pin inside the aperture.
      ctx.fillRect(cx - 1, gateY - 14, 2, 28);

      // Minimal architectural gate piers connecting lintel down to the upper plinth.
      ctx.strokeStyle = "rgba(237, 243, 246, 0.78)";
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(cx - gateHalfW + 0.75, gateY);
      ctx.lineTo(cx - gateHalfW + 0.75, plinth1Y);
      ctx.moveTo(cx + gateHalfW - 0.75, gateY);
      ctx.lineTo(cx + gateHalfW - 0.75, plinth1Y);

      // Upper stepped plinth line.
      ctx.moveTo(cx - 102, plinth1Y + 0.25);
      ctx.lineTo(cx + 102, plinth1Y + 0.25);
      ctx.stroke();

      // Short stepped risers and lower foundation plinth line.
      ctx.strokeStyle = "rgba(237, 243, 246, 0.56)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(cx - 101.5, plinth1Y + 0.5);
      ctx.lineTo(cx - 101.5, plinth2Y + 0.5);
      ctx.moveTo(cx + 101.5, plinth1Y + 0.5);
      ctx.lineTo(cx + 101.5, plinth2Y + 0.5);
      ctx.moveTo(cx - 134, plinth2Y + 0.5);
      ctx.lineTo(cx + 134, plinth2Y + 0.5);
      ctx.stroke();

      ctx.restore();
    })();
  </script>
</body>
</html>`;
}

async function generateSocialPreview() {
  const browser = await chromium.launch();
  try {
    // 1. Render full card at 2x scale (2560x1280) for crisp supersampled edges.
    const renderContext = await browser.newContext({
      viewport: { width: WIDTH, height: HEIGHT },
      deviceScaleFactor: 2,
      colorScheme: "light",
    });
    const renderPage = await renderContext.newPage();
    await renderPage.setContent(buildCardHtml(), { waitUntil: "load" });
    await renderPage.evaluate(() => document.fonts.ready);
    const hiResBuffer = await renderPage.screenshot({ type: "png" });
    await renderContext.close();

    // 2. Downsample 2560x1280 -> 1280x640 via exact 2x2 area averaging to RGB bytes.
    const downsampleContext = await browser.newContext({
      viewport: { width: WIDTH, height: HEIGHT },
      deviceScaleFactor: 1,
    });
    const downsamplePage = await downsampleContext.newPage();
    const hiResDataUrl = `data:image/png;base64,${hiResBuffer.toString("base64")}`;

    const rgbBase64 = await downsamplePage.evaluate(
      async ({ dataUrl, targetW, targetH }) => {
        const img = new Image();
        img.src = dataUrl;
        await img.decode();

        const srcW = img.naturalWidth;
        const srcH = img.naturalHeight;
        if (srcW !== targetW * 2 || srcH !== targetH * 2) {
          throw new Error(`Unexpected source dimensions: ${srcW}x${srcH}`);
        }

        const srcCanvas = document.createElement("canvas");
        srcCanvas.width = srcW;
        srcCanvas.height = srcH;
        const srcCtx = srcCanvas.getContext("2d");
        srcCtx.drawImage(img, 0, 0);
        const srcData = srcCtx.getImageData(0, 0, srcW, srcH).data;

        const outRgb = new Uint8Array(targetW * targetH * 3);
        let outIdx = 0;
        for (let y = 0; y < targetH; y += 1) {
          const row0 = y * 2 * srcW * 4;
          const row1 = (y * 2 + 1) * srcW * 4;
          for (let x = 0; x < targetW; x += 1) {
            const p00 = row0 + x * 2 * 4;
            const p10 = p00 + 4;
            const p01 = row1 + x * 2 * 4;
            const p11 = p01 + 4;

            outRgb[outIdx] =
              (srcData[p00] + srcData[p10] + srcData[p01] + srcData[p11] + 2) >> 2;
            outRgb[outIdx + 1] =
              (srcData[p00 + 1] +
                srcData[p10 + 1] +
                srcData[p01 + 1] +
                srcData[p11 + 1] +
                2) >>
              2;
            outRgb[outIdx + 2] =
              (srcData[p00 + 2] +
                srcData[p10 + 2] +
                srcData[p01 + 2] +
                srcData[p11 + 2] +
                2) >>
              2;
            outIdx += 3;
          }
        }

        // Convert Uint8Array to base64 in chunks to avoid call-stack limits.
        const chunkSize = 0x8000;
        const parts = [];
        for (let i = 0; i < outRgb.length; i += chunkSize) {
          parts.push(String.fromCharCode(...outRgb.subarray(i, i + chunkSize)));
        }
        return btoa(parts.join(""));
      },
      { dataUrl: hiResDataUrl, targetW: WIDTH, targetH: HEIGHT },
    );

    await downsampleContext.close();

    const rgbBytes = Buffer.from(rgbBase64, "base64");
    const pngBytes = encodeRgbPng(WIDTH, HEIGHT, rgbBytes);
    writeFileSync(OUTPUT_PATH, pngBytes);
    console.log(
      `Generated ${path.relative(REPO_ROOT, OUTPUT_PATH)} (${WIDTH}x${HEIGHT}, ${pngBytes.length} bytes)`,
    );
  } finally {
    await browser.close();
  }
}

generateSocialPreview().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
