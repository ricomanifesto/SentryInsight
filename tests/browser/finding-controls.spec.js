import { expect, test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { rmSync } from "node:fs";
import path from "node:path";
import { contrastRatio } from "./contrast.js";

// Fixed reports from the real renderer, so these rules do not depend on what the
// current report happens to contain.
let fixtures;

test.beforeAll(() => {
  fixtures = JSON.parse(execFileSync(".venv/bin/python", [
    "-B", "tests/browser_history_fixture.py",
  ], { encoding: "utf8" }));
});

test.afterAll(() => {
  if (!fixtures) return;
  expect(path.dirname(fixtures.root)).toBe(path.resolve("test-results/pages"));
  expect(path.basename(fixtures.root)).toMatch(/^history-fixture-/);
  rmSync(fixtures.root, { recursive: true });
});

const report = () => fixtures.paths.several + "index.html";
const headings = (page) => page.locator("h3.finding-heading");

// Record each finding control that receives focus, with its distance from the
// top of the window at that moment. The page moves focus right after scrolling.
async function recordArrivals(page) {
  await page.evaluate(() => {
    window.arrivals = [];
    document.addEventListener("focusin", (event) => {
      const heading = event.target.closest("h3.finding-heading");
      window.arrivals.push({ id: heading?.id, top: heading?.getBoundingClientRect().top });
    });
  });
}

// The point just inside a control that lies closest to the middle of another.
function nearestPoint(control, other) {
  const within = (start, size, middle) => Math.min(Math.max(middle, start + 1), start + size - 1);
  return [
    within(control.x, control.width, other.x + other.width / 2),
    within(control.y, control.height, other.y + other.height / 2),
  ];
}

for (const [layout, viewport] of Object.entries({
  "side by side": { width: 1280, height: 900 },
  stacked: { width: 700, height: 900 },
})) {
  test(`the copy link and its neighbors each keep their own clicks, ${layout}`, async ({ context, page }) => {
    await context.grantPermissions(["clipboard-write", "clipboard-read"]);
    await context.route("https://nvd.nist.gov/**", (route) => route.fulfill({ body: "advisory" }));
    await page.setViewportSize(viewport);
    await page.goto(report());

    const heading = headings(page).nth(1);
    const disclosure = heading.locator("button.finding-disclosure");
    const link = heading.locator("a.heading-anchor");
    const advisory = heading.locator("a.cve-chip");
    await heading.scrollIntoViewIfNeeded();
    const url = new URL(report(), page.url()).href + `#${await heading.getAttribute("id")}`;
    const clipboard = () => page.evaluate(() => navigator.clipboard.readText());
    const clearClipboard = () => page.evaluate(() => navigator.clipboard.writeText("untouched"));
    const box = (control) => control.boundingBox();

    // Travel from the title to the link that hovering reveals.
    await expect(link).toHaveCSS("opacity", "0");
    const from = await box(disclosure);
    const to = await box(link);
    await page.mouse.move(from.x + 4, from.y + from.height / 2);
    await expect(link).toHaveCSS("opacity", "1");
    await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, { steps: 20 });
    await expect(link).toHaveCSS("opacity", "1");

    // Every edge of the link copies, and none of them reaches the title button.
    for (const [x, y] of [
      [to.x + 1, to.y + to.height / 2],
      [to.x + to.width - 1, to.y + to.height / 2],
      [to.x + to.width / 2, to.y + 1],
      [to.x + to.width / 2, to.y + to.height - 1],
    ]) {
      await clearClipboard();
      await page.mouse.click(x, y);
      await expect.poll(clipboard, `link clicked at ${x}, ${y}`).toBe(url);
      await expect(disclosure).toHaveAttribute("aria-expanded", "true");
    }

    // The nearest point of each neighbor still belongs to that neighbor.
    await clearClipboard();
    await page.mouse.click(...nearestPoint(await box(disclosure), to));
    await expect(disclosure, "the title keeps its edge").toHaveAttribute("aria-expanded", "false");
    await page.mouse.click(...nearestPoint(await box(advisory), to));
    await expect.poll(() => context.pages().length, "the advisory opened").toBe(2);
    await expect(context.pages()[1]).toHaveURL(/^https:\/\/nvd\.nist\.gov\//);
    expect(await clipboard()).toBe("untouched");
  });
}

test("the copy message is readable in both themes", async ({ context, page }) => {
  await context.grantPermissions(["clipboard-write", "clipboard-read"]);
  await page.goto(report());
  const toast = page.locator("#copy-toast");
  for (const theme of ["light", "dark"]) {
    if (theme === "dark") await page.locator("#theme-toggle").click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
    await headings(page).first().hover();
    await headings(page).first().locator("a.heading-anchor").click();
    await expect(toast).toHaveText("Link copied");
    await expect(toast).toBeVisible();
    await expect(toast).toHaveCSS("opacity", "1");
    expect(
      await contrastRatio(page, "#copy-toast", "#copy-toast"),
      `${theme} copy message`,
    ).toBeGreaterThanOrEqual(4.5);
  }
});

test("a newer section link replaces the scroll still waiting for the older one", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-17T12:00:00Z") });
  await page.goto(report());
  await page.clock.pauseAt(new Date("2026-08-17T12:01:00Z"));
  const [first, second] = await headings(page).evaluateAll((all) => [all[2].id, all[4].id]);
  const disclosure = (id) => page.locator(`[id="${id}"] button.finding-disclosure`);
  const open = (id) => page.evaluate((hash) => { window.location.hash = hash; }, id);
  await disclosure(first).click();
  await disclosure(second).click();
  await recordArrivals(page);
  const arrivals = () => page.evaluate(() => window.arrivals.map(({ id }) => id));

  // Both links are handled before the next frame, so both findings are open.
  await open(first);
  await expect(disclosure(first)).toHaveAttribute("aria-expanded", "true");
  await open(second);
  await expect(disclosure(second)).toHaveAttribute("aria-expanded", "true");
  expect(await arrivals()).toEqual([]);
  await page.clock.runFor(100);
  expect(await arrivals()).toEqual([second]);

  // A link with nothing after it still arrives.
  await open(first);
  await expect(page).toHaveURL(new RegExp(`#${first}$`));
  await page.clock.runFor(100);
  await expect.poll(arrivals).toEqual([second, first]);
});

for (const reducedMotion of ["reduce", "no-preference"]) {
  test(`a section link moves ${reducedMotion === "reduce" ? "at once with reduced motion" : "smoothly by default"}`, async ({ page }) => {
    await page.emulateMedia({ reducedMotion });
    await page.setViewportSize({ width: 1280, height: 500 });
    await page.clock.install({ time: new Date("2026-08-17T12:00:00Z") });
    await page.goto(report());
    await page.clock.pauseAt(new Date("2026-08-17T12:01:00Z"));
    const id = await headings(page).nth(4).getAttribute("id");
    const disclosure = page.locator(`[id="${id}"] button.finding-disclosure`);
    await disclosure.click();
    await page.evaluate((hash) => { window.location.hash = hash; }, id);
    await expect(disclosure).toHaveAttribute("aria-expanded", "true");

    // The reader scrolls away before the waiting frame brings the finding back.
    await page.evaluate(() => window.scrollTo({ top: 0, behavior: "instant" }));
    await page.evaluate(() => document.activeElement.blur());
    await recordArrivals(page);
    await page.clock.runFor(100);
    const [arrival, ...others] = await page.evaluate(() => window.arrivals);
    expect(others).toEqual([]);
    expect(arrival.id).toBe(id);
    if (reducedMotion === "reduce") {
      expect(arrival.top, "in place when focus arrives").toBeLessThan(100);
    } else {
      expect(arrival.top, "still on its way when focus arrives").toBeGreaterThan(500);
      await expect(page.locator(`[id="${id}"]`)).toBeInViewport({ timeout: 15000 });
    }
  });
}
