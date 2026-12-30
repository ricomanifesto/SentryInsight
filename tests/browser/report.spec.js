import { expect, test } from "@playwright/test";
import { cveChip, expectPlainContents, summaryHeading } from "./report-checks.js";


function collectPageFailures(page) {
  const failures = [];
  page.on("console", (message) => {
    if (message.type() === "error") failures.push(`console: ${message.text()}`);
  });
  page.on("pageerror", (error) => failures.push(`page: ${error.message}`));
  page.on("requestfailed", (request) => {
    failures.push(`request: ${request.url()} ${request.failure()?.errorText || "failed"}`);
  });
  return failures;
}


async function enableDarkTheme(page) {
  const theme = page.locator("#theme-toggle");
  await theme.click();
  await expect(theme).toHaveAttribute("aria-pressed", "true");
  await expect(theme).toHaveText("Light theme");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute(
    "content",
    "#10171d",
  );
  await expect(page.locator(".brand-mark")).toBeVisible();
  await expect(page.locator(".brand-wordmark")).toBeVisible();
  await expect(page.locator("html")).toHaveCSS("color-scheme", "dark");
}


async function captureReport(page, path) {
  // Let layout and theme changes paint before capturing the full report.
  await page.evaluate(async () => {
    await document.fonts.ready;
    await new Promise((resolve) => {
      requestAnimationFrame(() => requestAnimationFrame(resolve));
    });
  });
  // Full reports can exceed 50,000 CSS pixels on a phone. Give only the PNG
  // capture extra time, within the normal test deadline.
  await page.screenshot({ path, fullPage: true, timeout: 25_000 });
}


async function readReportMetadata(page) {
  return JSON.parse(await page.locator("#report-metadata").textContent());
}


// The CVE hand-off applies to every rendered report. A news day can produce a
// current report without CVEs, so use the newest rendered report that has a
// CVE finding: the current report when it has one, otherwise the archive.
async function cveHandoffTarget(page) {
  await page.goto("/index.html");
  const current = (await readReportMetadata(page)).findings.find(
    (candidate) => candidate.cve_ids.length > 0,
  );
  if (current) return { path: "/index.html", finding: current };
  const archive = await (await page.request.get("/reports/index.json")).json();
  for (const entry of archive.reports) {
    if (!entry.cve_count) continue;
    const path = `/reports/${entry.html_path}`;
    await page.goto(path);
    const finding = (await readReportMetadata(page)).findings.find(
      (candidate) => candidate.cve_ids.length > 0,
    );
    if (finding) return { path, finding };
  }
  return { path: null, finding: null };
}


function reportShape(metadata) {
  const findingLabel = metadata.finding_count === 1 ? "finding" : "findings";
  const cveLabel = metadata.complete_cve_count === 1 ? "CVE" : "CVEs";
  return `${metadata.finding_count} ${findingLabel} · ${metadata.complete_cve_count} ${cveLabel}`;
}


test("renders trustworthy content without JavaScript", async ({ browser }) => {
  const context = await browser.newContext({
    javaScriptEnabled: false,
    colorScheme: "dark",
  });
  const page = await context.newPage();
  const response = await page.goto("/index.html");

  expect(response?.ok()).toBeTruthy();
  await expect(summaryHeading(page)).toBeVisible();
  const metadata = await readReportMetadata(page);
  await expect(page.locator("h1 time")).toHaveAttribute(
    "datetime",
    metadata.report_date,
  );
  await expect(page.locator("h1 .report-kicker")).toHaveCount(0);
  const editionLabel = new Intl.DateTimeFormat("en-US", {
    timeZone: "UTC",
    month: "long",
    day: "numeric",
    year: "numeric",
  }).format(new Date(`${metadata.report_date}T00:00:00Z`));
  await expect(
    page.getByRole("heading", {
      level: 1,
      name: editionLabel,
    }),
  ).toBeVisible();
  const sectionCount = await page.locator("#report-content h2, #report-content h3").count();
  await expect(page.locator(".desktop-toc a")).toHaveCount(sectionCount);
  await expect(page.locator(".finding-heading .badge")).toHaveCount(
    metadata.finding_count * 3,
  );
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute(
    "content",
    "#f4f7f9",
  );
  await expect(page.locator(".brand-mark")).toBeVisible();
  await expect(page.locator(".brand-mark")).toHaveAttribute("src", "assets/icon.svg");
  await expect(page.locator(".brand-wordmark")).toHaveText("SentryInsight");
  await expect(page.getByText(reportShape(metadata))).toBeVisible();
  await expect(
    page.locator(".report-method strong").getByText("AI-assisted defensive triage.", {
      exact: true,
    }),
  ).toBeVisible();
  const reportingCount = metadata.findings.reduce(
    (count, finding) => count + finding.reporting.length,
    0,
  );
  await expect(page.locator(".finding-reporting")).toHaveCount(metadata.finding_count);
  await expect(page.locator(".reporting-source")).toHaveCount(reportingCount);
  await expect(page.locator(".reporting-context")).toHaveCount(reportingCount);
  await expect(page.locator(".report-method a")).toHaveAttribute(
    "href",
    metadata.digest_issue_url,
  );
  await expect(page.locator(".reporting-source").first()).toHaveAttribute(
    "rel",
    "noopener noreferrer",
  );

  await context.close();
});


test("applies a stored dark theme before the deferred client script", async ({ browser }) => {
  const context = await browser.newContext({ colorScheme: "light" });
  const page = await context.newPage();
  await page.addInitScript(() => {
    localStorage.setItem("sentryinsight-theme", "dark");
  });
  await page.route("**/assets/report.js?*", (route) => route.abort());

  await page.goto("/index.html");

  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute(
    "content",
    "#10171d",
  );
  await expect(page.locator(".brand-mark")).toBeVisible();
  await expect(page.locator(".brand-wordmark")).toBeVisible();
  await context.close();
});


test("honors OS dark preference before deferred JS and syncs theme-color and toggle state", async ({
  browser,
}) => {
  const bootstrapContext = await browser.newContext({ colorScheme: "dark" });
  const bootstrapPage = await bootstrapContext.newPage();
  await bootstrapPage.route("**/assets/report.js?*", (route) => route.abort());

  await bootstrapPage.goto("/index.html");
  await expect(bootstrapPage.locator("html")).toHaveAttribute("data-theme", "dark");
  await expect(bootstrapPage.locator('meta[name="theme-color"]')).toHaveAttribute(
    "content",
    "#10171d",
  );
  await bootstrapContext.close();

  for (const scenario of [
    {
      name: "unset storage with OS dark resolves to dark",
      colorScheme: "dark",
      stored: null,
      expectedTheme: "dark",
      expectedThemeColor: "#10171d",
      expectedPressed: "true",
      expectedToggleLabel: "Light theme",
    },
    {
      name: "stored light overrides OS dark",
      colorScheme: "dark",
      stored: "light",
      expectedTheme: "light",
      expectedThemeColor: "#f4f7f9",
      expectedPressed: "false",
      expectedToggleLabel: "Dark theme",
    },
    {
      name: "stored dark overrides OS light",
      colorScheme: "light",
      stored: "dark",
      expectedTheme: "dark",
      expectedThemeColor: "#10171d",
      expectedPressed: "true",
      expectedToggleLabel: "Light theme",
    },
    {
      name: "invalid stored theme falls back to OS dark",
      colorScheme: "dark",
      stored: "sepia",
      expectedTheme: "dark",
      expectedThemeColor: "#10171d",
      expectedPressed: "true",
      expectedToggleLabel: "Light theme",
    },
  ]) {
    const context = await browser.newContext({ colorScheme: scenario.colorScheme });
    const page = await context.newPage();
    if (scenario.stored !== null) {
      await page.addInitScript((value) => {
        localStorage.setItem("sentryinsight-theme", value);
      }, scenario.stored);
    }

    await page.goto("/index.html");

    await expect(page.locator("html"), scenario.name).toHaveAttribute(
      "data-theme",
      scenario.expectedTheme,
    );
    await expect(
      page.locator('meta[name="theme-color"]'),
      scenario.name,
    ).toHaveAttribute("content", scenario.expectedThemeColor);
    await expect(page.locator("#theme-toggle"), scenario.name).toHaveAttribute(
      "aria-pressed",
      scenario.expectedPressed,
    );
    await expect(page.locator("#theme-toggle"), scenario.name).toHaveText(
      scenario.expectedToggleLabel,
    );

    const toggledTheme = scenario.expectedTheme === "dark" ? "light" : "dark";
    const toggledColor = toggledTheme === "dark" ? "#10171d" : "#f4f7f9";
    await page.locator("#theme-toggle").click();
    await expect(page.locator("html"), `${scenario.name} toggle`).toHaveAttribute(
      "data-theme",
      toggledTheme,
    );
    await expect(
      page.locator('meta[name="theme-color"]'),
      `${scenario.name} toggle`,
    ).toHaveAttribute("content", toggledColor);
    await expect(
      page.locator("#theme-toggle"),
      `${scenario.name} toggle`,
    ).toHaveAttribute("aria-pressed", String(toggledTheme === "dark"));

    await context.close();
  }
});


async function changeColorScheme(page, colorScheme) {
  const expectedMatches = colorScheme === "dark";
  await page.evaluate(() => {
    const query = window.matchMedia("(prefers-color-scheme: dark)");
    window.nextSchemeChange = new Promise((resolve) => {
      query.addEventListener("change", (event) => resolve(event.matches), {
        once: true,
      });
    });
  });
  await page.emulateMedia({ colorScheme });
  const matches = await page.evaluate(() => window.nextSchemeChange);
  expect(matches).toBe(expectedMatches);
  await page.evaluate(
    () =>
      new Promise((resolve) => {
        requestAnimationFrame(() => requestAnimationFrame(resolve));
      }),
  );
}


for (const route of ["/index.html", "/reports/"]) {
  test(`retains manual theme override on ${route} across OS scheme changes when localStorage throws`, async ({
    browser,
  }) => {
    const context = await browser.newContext({ colorScheme: "dark" });
    const page = await context.newPage();
    await page.addInitScript(() => {
      const blocked = () => {
        throw new DOMException("Storage blocked", "SecurityError");
      };
      Object.defineProperty(Storage.prototype, "getItem", {
        configurable: true,
        value: blocked,
      });
      Object.defineProperty(Storage.prototype, "setItem", {
        configurable: true,
        value: blocked,
      });
    });

    await page.goto(route);

    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await expect(page.locator("#theme-toggle")).toHaveAttribute("aria-pressed", "true");
    await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute(
      "content",
      "#10171d",
    );

    await changeColorScheme(page, "light");
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    await expect(page.locator("#theme-toggle")).toHaveAttribute("aria-pressed", "false");
    await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute(
      "content",
      "#f4f7f9",
    );

    await changeColorScheme(page, "dark");
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await expect(page.locator("#theme-toggle")).toHaveAttribute("aria-pressed", "true");
    await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute(
      "content",
      "#10171d",
    );

    await page.locator("#theme-toggle").click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    await expect(page.locator("#theme-toggle")).toHaveAttribute("aria-pressed", "false");
    await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute(
      "content",
      "#f4f7f9",
    );

    await changeColorScheme(page, "light");
    await changeColorScheme(page, "dark");

    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    await expect(page.locator("#theme-toggle")).toHaveAttribute("aria-pressed", "false");
    await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute(
      "content",
      "#f4f7f9",
    );

    await context.close();
  });
}


test("uses independent accessible finding controls", async ({ context, page }) => {
  const failures = collectPageFailures(page);
  await context.grantPermissions(["clipboard-write", "clipboard-read"]);
  const response = await page.goto("/index.html");
  expect(response?.ok()).toBeTruthy();
  const metadata = await readReportMetadata(page);
  const firstFinding = metadata.findings[0];

  const disclosures = page.locator("button.finding-disclosure");
  await expect(disclosures).toHaveCount(metadata.finding_count);
  const first = page.locator(`h3[id="${firstFinding.slug}"] button.finding-disclosure`);
  await expect(first).toHaveCount(1);
  await expect(first).toHaveAttribute("aria-expanded", "true");
  const bodyId = await first.getAttribute("aria-controls");
  expect(bodyId).toBeTruthy();

  await first.press("Enter");
  await expect(first).toHaveAttribute("aria-expanded", "false");
  await expect(page.locator(`[id="${bodyId}"]`)).toBeHidden();
  await first.press("Enter");
  await expect(first).toHaveAttribute("aria-expanded", "true");

  const firstHeading = page.locator(`h3[id="${firstFinding.slug}"]`);
  const cveFinding = metadata.findings.find((finding) => finding.cve_ids.length > 0);
  if (cveFinding) {
    const cveHeading = page.locator(`h3[id="${cveFinding.slug}"]`);
    const cveDisclosure = cveHeading.locator("button.finding-disclosure");
    const cveLink = cveHeading.locator("a.cve-chip");
    await expect(cveLink).toHaveCount(cveFinding.cve_ids.length);
    const firstCveLink = cveChip(cveHeading, cveFinding.cve_ids[0]);
    await firstCveLink.evaluate((link) => {
      link.addEventListener("click", (event) => event.preventDefault(), { once: true });
    });
    await firstCveLink.click();
    await expect(cveDisclosure).toHaveAttribute("aria-expanded", "true");
  }

  const anchor = firstHeading.locator("a.heading-anchor");
  await expect(anchor).toHaveCount(1);
  await anchor.click();
  await expect(page).toHaveURL(new RegExp(`#${firstFinding.slug}$`));
  await expect(first).toHaveAttribute("aria-expanded", "true");
  await expect(page.locator("#copy-toast")).toContainText("Link copied");
  const copiedUrl = await page.evaluate(() => navigator.clipboard.readText());
  expect(copiedUrl).toMatch(new RegExp(`/index\\.html#${firstFinding.slug}$`));

  const badges = firstHeading.locator(".badge");
  await expect(badges).toHaveCount(3);
  await expect(
    firstHeading.locator(`.badge-severity[data-value="${firstFinding.severity}"]`),
  ).toHaveCount(1);
  await expect(
    firstHeading.locator(
      `.badge-exploitation-status[data-value="${firstFinding.exploitation_status}"]`,
    ),
  ).toHaveCount(1);
  await expect(
    firstHeading.locator(`.badge-action[data-value="${firstFinding.action}"]`),
  ).toHaveCount(1);
  expect(failures).toEqual([]);
});


test("waits for the clipboard write before announcing a copied link", async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", {
      value: {
        writeText: (url) => new Promise((resolve) => {
          window.pendingCopy = { url, resolve };
        }),
      },
    });
  });
  await page.goto("/index.html");
  await page.locator("a.heading-anchor").first().click();
  expect(await page.evaluate(() => window.pendingCopy.url)).toBe(page.url());

  const toast = page.locator("#copy-toast");
  expect(await toast.isVisible()).toBe(false);
  expect(await toast.textContent()).not.toContain("Link copied");
  await page.evaluate(() => window.pendingCopy.resolve());
  await expect(toast).toBeVisible();
  await expect(toast).toHaveText("Link copied");
});

for (const scenario of [
  {
    name: "rejected",
    setup: () => {
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: {
          writeText: () =>
            Promise.reject(new DOMException("Write permission denied", "NotAllowedError")),
        },
      });
    },
  },
  {
    name: "unavailable",
    setup: () => {
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: undefined,
      });
    },
  },
]) {
  test(`announces address bar update when clipboard write is ${scenario.name}`, async ({
    page,
  }) => {
    const failures = collectPageFailures(page);
    await page.addInitScript(scenario.setup);
    const response = await page.goto("/index.html");
    expect(response?.ok()).toBeTruthy();

    const metadata = await readReportMetadata(page);
    const firstFinding = metadata.findings[0];
    const firstHeading = page.locator(`h3[id="${firstFinding.slug}"]`);
    const firstDisclosure = firstHeading.locator("button.finding-disclosure");
    const anchor = firstHeading.locator("a.heading-anchor");

    await expect(firstDisclosure).toHaveAttribute("aria-expanded", "true");
    await anchor.click();

    await expect(page).toHaveURL(new RegExp(`#${firstFinding.slug}$`));
    await expect(firstDisclosure).toHaveAttribute("aria-expanded", "true");
    const toast = page.locator("#copy-toast");
    await expect(toast).toBeVisible();
    await expect(toast).toHaveText("Link updated in address bar");
    await expect(toast).not.toContainText("Link copied");
    expect(failures).toEqual([]);
  });
}


test("receives a CVE handoff at the matching finding and focuses its control", async ({ page }) => {
  const failures = collectPageFailures(page);
  const { path, finding } = await cveHandoffTarget(page);
  expect(finding).toBeTruthy();
  const cve = finding.cve_ids[0];
  const fragment = `#${cve.toLowerCase()}`;

  await page.goto(`${path}${fragment}`);

  const heading = page.locator(`h3[id="${finding.slug}"]`);
  const disclosure = heading.locator("button.finding-disclosure");
  await expect(page).toHaveURL(new RegExp(`${fragment}$`, "i"));
  await expect(heading).toHaveAttribute("data-handoff-match", "true");
  await expect(disclosure).toBeFocused();
  await expect(page.locator("#handoff-status")).toContainText(`Opened finding for ${cve}`);
  await captureReport(page, "test-results/screenshots/report-cve-handoff.png");
  expect(failures).toEqual([]);
});


test("lands a CVE handoff beside its finding without JavaScript", async ({ browser }) => {
  const context = await browser.newContext({ javaScriptEnabled: false });
  const page = await context.newPage();
  const { path, finding } = await cveHandoffTarget(page);
  expect(finding).toBeTruthy();
  const cve = finding.cve_ids[0];

  await page.goto(`${path}#${cve.toLowerCase()}`);

  await expect(page).toHaveURL(new RegExp(`#${cve.toLowerCase()}$`, "i"));
  await expect(page.locator(`[id="${cve.toLowerCase()}"]`)).toHaveCount(1);
  await expect(page.locator(`h3[id="${finding.slug}"]`)).toBeInViewport({ timeout: 15000 });
  await context.close();
});


test("keeps an unmatched CVE handoff honest at the current-report front door", async ({ page }) => {
  const failures = collectPageFailures(page);

  await page.goto("/index.html#cve-2099-9999");

  await expect(page.locator("#handoff-status")).toContainText(
    "No current finding matches CVE-2099-9999. Showing the current report.",
  );
  await expect(page.locator('.finding-heading[data-handoff-match="true"]')).toHaveCount(0);
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  expect(failures).toEqual([]);
});


test("keeps section maps clean and theme state discoverable", async ({ page }) => {
  const failures = collectPageFailures(page);
  await page.goto("/index.html");

  const tocText = await page.locator(".desktop-toc nav").innerText();
  await expectPlainContents(page, await readReportMetadata(page));
  expect(tocText).not.toContain("▼");

  const theme = page.locator("#theme-toggle");
  await expect(theme).toHaveAttribute("aria-pressed", "false");
  await expect(theme).toHaveText("Dark theme");
  await captureReport(page, "test-results/screenshots/report-desktop-light.png");
  await enableDarkTheme(page);

  await captureReport(page, "test-results/screenshots/report-desktop-dark.png");
  expect(failures).toEqual([]);
});


test("provides a mobile section map without horizontal overflow", async ({ page }) => {
  const failures = collectPageFailures(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/index.html");
  const sectionCount = await page
    .locator("#report-content h2, #report-content h3")
    .count();

  const map = page.locator("details.mobile-toc");
  await expect(map).toBeVisible();
  await map.locator("summary").click();
  await expect(map.locator("nav a")).toHaveCount(sectionCount);
  const dimensions = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    clientWidth: document.documentElement.clientWidth,
  }));
  expect(dimensions.scrollWidth).toBeLessThanOrEqual(dimensions.clientWidth);
  const headerBox = await page.locator(".site-header").boundingBox();
  expect(headerBox?.height).toBeLessThanOrEqual(100);
  await expect(page.locator('.site-footer a[href$=".md"]')).toHaveCount(1);

  await captureReport(page, "test-results/screenshots/report-mobile-light.png");
  expect(failures).toEqual([]);
});


for (const width of [320]) {
  test(`wraps long report text without clipping at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.goto("/index.html");
    const label = "NIGHTMARE/MSNightmare/Nightmare-Eclipse/".repeat(2);
    await page.locator("#report-content").evaluate((report, label) => {
      const list = document.createElement("ul");
      const item = document.createElement("li");
      const alias = document.createElement("strong");
      alias.id = "overflow-regression-alias";
      alias.textContent = label;
      item.append(alias);
      list.append(item);
      report.append(list);
    }, label);

    const map = page.locator("details.mobile-toc");
    await map.locator("summary").click();
    const dimensions = await page.locator("#overflow-regression-alias").evaluate((alias) => {
      const range = document.createRange();
      range.selectNodeContents(alias);
      const item = alias.parentElement.getBoundingClientRect();
      return {
        scrollWidth: document.documentElement.scrollWidth,
        clientWidth: document.documentElement.clientWidth,
        textFits: [...range.getClientRects()].every(
          (rect) => rect.left >= item.left && rect.right <= item.right,
        ),
      };
    });
    expect(dimensions.scrollWidth).toBeLessThanOrEqual(dimensions.clientWidth);
    expect(dimensions.textFits).toBeTruthy();
    await expect(page.locator("#overflow-regression-alias")).toHaveText(label);

    const sectionLink = map.locator("nav a").last();
    await expect(sectionLink).toBeVisible();
    const target = await sectionLink.getAttribute("href");
    expect(target).toMatch(/^#/);
    await sectionLink.click();
    await expect(page).toHaveURL(new RegExp(`${target}$`));
    await expect(page.locator(`[id="${target.slice(1)}"]`)).toBeInViewport({ timeout: 15000 });
  });
}


test("renders an archive that matches its manifest", async ({ page, request }) => {
  const failures = collectPageFailures(page);
  const response = await page.goto("/reports/");
  expect(response?.ok()).toBeTruthy();
  const manifestResponse = await request.get("/reports/index.json");
  expect(manifestResponse.ok()).toBeTruthy();
  const manifest = await manifestResponse.json();
  const reportCount = manifest.reports.length;
  const reportLabel = reportCount === 1 ? "report" : "reports";

  await expect(page.getByRole("heading", { name: "Report archive" })).toBeVisible();
  await expect(page.getByText(`${reportCount} ${reportLabel} available`)).toBeVisible();
  if (reportCount === 0) {
    await expect(page.getByText("No archived reports yet")).toBeVisible();
  } else {
    await expect(page.locator(".archive-list article")).toHaveCount(reportCount);
  }
  expect(failures).toEqual([]);
});


test("keeps a relative clock only on the current report", async ({ page, request }) => {
  const failures = collectPageFailures(page);
  await page.goto("/index.html");
  await expect(page.locator("#report-age")).toContainText("updated");
  await expect(page.locator(".report-frozen")).toHaveCount(0);

  const manifestResponse = await request.get("/reports/index.json");
  expect(manifestResponse.ok()).toBeTruthy();
  const manifest = await manifestResponse.json();
  if (manifest.reports.length > 0) {
    await page.goto(`/reports/${manifest.reports[0].html_path}`);
    await expect(page.locator("#report-age")).toHaveCount(0);
    await expect(page.locator(".report-frozen")).toHaveText("· Archived snapshot");
  }
  expect(failures).toEqual([]);
});


test("renders a tablet dark-mode report without overflow", async ({ page }) => {
  const failures = collectPageFailures(page);
  await page.setViewportSize({ width: 768, height: 1024 });
  await page.goto("/index.html");
  await enableDarkTheme(page);

  await expect(page.locator("details.mobile-toc")).toBeVisible();
  await expect(page.locator(".desktop-toc")).toBeHidden();

  const dimensions = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    clientWidth: document.documentElement.clientWidth,
  }));
  expect(dimensions.scrollWidth).toBeLessThanOrEqual(dimensions.clientWidth);
  await captureReport(page, "test-results/screenshots/report-tablet-dark.png");
  expect(failures).toEqual([]);
});


test("renders a phone dark-mode report", async ({ page }) => {
  const failures = collectPageFailures(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/index.html");
  await enableDarkTheme(page);
  expect(failures).toEqual([]);
});

for (const width of [1440, 390]) {
  test(`Contents and hash navigation reveal collapsed findings at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.goto('/index.html');
    const { findings } = await readReportMetadata(page);
    const target = findings[0];
    const disclosure = page.locator(`[id="${target.slug}"] button.finding-disclosure`);
    const body = page.locator(`[id="${target.slug}-details"]`);
    const nav = page.locator(`nav[aria-label="Report sections"] a[href="#${target.slug}"]:visible`);
    for (let repeat = 0; repeat < 2; repeat++) {
      await disclosure.click();
      await expect(body).toBeHidden();
      if (width < 600) await page.locator('details.mobile-toc').evaluate(el => { el.open = true; });
      await expect(nav).toBeVisible();
      await nav.click();
      await expect(disclosure).toHaveAttribute('aria-expanded', 'true');
      await expect(body).toBeVisible();
      await expect(disclosure).toBeFocused();
    }
    await disclosure.click();
    await page.evaluate(() => { window.location.hash = 'executive-summary'; });
    await page.evaluate(slug => { window.location.hash = slug; }, target.slug);
    await expect(disclosure).toHaveAttribute('aria-expanded', 'true');
    await expect(disclosure).toBeFocused();
  });
}

test('vendor guidance links retain their supplied URL in the finding', async ({page}) => {
  await page.goto('/index.html');
  const metadata = await readReportMetadata(page);
  for (const finding of metadata.findings) {
    for (const url of finding.vendor_links || []) {
      await expect(page.locator(`[id="${finding.slug}-details"] .vendor-guidance a[href="${url}"]`)).toBeVisible();
    }
  }
});

test("honors prefers-reduced-motion for smooth scrolling", async ({ browser }) => {
  const reducedContext = await browser.newContext({ reducedMotion: "reduce" });
  const reducedPage = await reducedContext.newPage();
  await reducedPage.goto("/index.html");
  const reducedBehavior = await reducedPage.evaluate(
    () => getComputedStyle(document.documentElement).scrollBehavior,
  );
  expect(reducedBehavior).toBe("auto");
  await reducedContext.close();

  const defaultContext = await browser.newContext({ reducedMotion: "no-preference" });
  const defaultPage = await defaultContext.newPage();
  await defaultPage.goto("/index.html");
  const defaultBehavior = await defaultPage.evaluate(
    () => getComputedStyle(document.documentElement).scrollBehavior,
  );
  expect(defaultBehavior).toBe("smooth");
  await defaultContext.close();
});

test("re-triggering copy toast cancels the superseded hide timer", async ({ context, page }) => {
  await context.grantPermissions(["clipboard-write", "clipboard-read"]);
  await page.clock.install({ time: new Date("2026-12-27T12:00:00Z") });
  await page.goto("/index.html");
  await page.clock.pauseAt(new Date("2026-12-27T12:01:00Z"));
  const anchors = page.locator("h3.finding-heading a.heading-anchor");
  const count = await anchors.count();
  expect(count).toBeGreaterThanOrEqual(1);

  const first = anchors.nth(0);
  const second = count > 1 ? anchors.nth(1) : first;
  await first.click({ force: true });
  await expect(page.locator("#copy-toast")).toBeVisible();

  await page.clock.runFor(1500);
  await page.evaluate(() => {
    const toast = document.getElementById("copy-toast");
    if (toast) toast.textContent = "pending";
  });
  await second.click({ force: true });
  await expect(page.locator("#copy-toast")).toHaveText("Link copied");

  await page.clock.runFor(400);
  await expect(page.locator("#copy-toast")).toBeVisible();

  await page.clock.runFor(1500);
  await expect(page.locator("#copy-toast")).toBeHidden();
});

test("uses sentence-case micro-headers, indented finding TOC stems, and masthead hairlines", async ({
  page,
}) => {
  const failures = collectPageFailures(page);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto("/index.html");

  await page.locator(".badge-legend summary").click();

  const microHeaders = await page.evaluate(() => {
    const selectors = [
      ".desktop-toc p",
      ".triage-summary-kicker",
      ".triage-table thead th",
      ".badge-legend-heading",
    ];
    return selectors.map((selector) => {
      const element = document.querySelector(selector);
      const style = element ? getComputedStyle(element) : null;
      return {
        selector,
        textTransform: style?.textTransform || null,
        fontWeight: style ? Number(style.fontWeight) : null,
      };
    });
  });

  await expect(page.locator(".report-kicker")).toHaveCount(0);
  for (const item of microHeaders) {
    expect(item.textTransform, item.selector).toBe("none");
    expect(item.fontWeight, item.selector).toBeGreaterThanOrEqual(600);
  }

  const typography = await page.evaluate(() => {
    const readFont = (selector) => {
      const element = document.querySelector(selector);
      if (!element) return null;
      const computed = getComputedStyle(element);
      return {
        fontSize: Number.parseFloat(computed.fontSize),
        fontWeight: Number(computed.fontWeight),
        textWrap: computed.textWrap,
      };
    };
    const brandMark = document.querySelector(".brand-mark");
    const markRect = brandMark ? brandMark.getBoundingClientRect() : null;
    return {
      h1: readFont(".report-content h1"),
      h2: readFont(".report-content h2"),
      paragraph: readFont(
        ".report-content p:not(.triage-summary-kicker):not(.badge-legend-heading)",
      ),
      triageTable: readFont(".triage-table"),
      triageKicker: readFont(".triage-summary-kicker"),
      badge: readFont(".badge"),
      reportDate: readFont(".report-date"),
      tocLink: readFont(".desktop-toc a"),
      brandMarkSrc: brandMark ? brandMark.getAttribute("src") : null,
      brandMarkWidth: markRect ? markRect.width : null,
      brandMarkHeight: markRect ? markRect.height : null,
      wordmark: readFont(".brand-wordmark"),
    };
  });

  expect(typography.h1.fontWeight).toBe(550);
  expect(typography.h1.textWrap).toBe("balance");
  expect(typography.h2.fontWeight).toBe(600);
  expect(typography.h2.textWrap).toBe("balance");
  expect(typography.paragraph.fontSize).toBeCloseTo(16.5, 2);
  expect(typography.triageTable.fontSize).toBeCloseTo(14, 2);
  expect(typography.triageKicker.fontSize).toBeCloseTo(14, 2);
  expect(typography.badge.fontSize).toBeCloseTo(14, 2);
  expect(typography.reportDate.fontSize).toBeCloseTo(14, 2);
  expect(typography.tocLink.fontSize).toBeCloseTo(14, 2);
  expect(typography.brandMarkSrc).toBe("assets/icon.svg");
  expect(typography.brandMarkWidth).toBe(28);
  expect(typography.brandMarkHeight).toBe(28);
  expect(typography.wordmark.fontSize).toBeCloseTo(18, 2);
  expect(typography.wordmark.fontWeight).toBe(650);

  for (const theme of ["light", "dark"]) {
    if (theme === "dark") {
      await enableDarkTheme(page);
    }
    const geometry = await page.evaluate(() => {
      const sectionLink = document.querySelector(".desktop-toc a.section-link");
      const findingLink = document.querySelector(".desktop-toc a.finding-link");
      const header = document.querySelector(".site-header");
      const reportDate = document.querySelector(".report-date");
      const findingStyle = findingLink ? getComputedStyle(findingLink) : null;
      const headerStyle = header ? getComputedStyle(header) : null;
      const dateStyle = reportDate ? getComputedStyle(reportDate) : null;
      return {
        sectionLeft: sectionLink?.getBoundingClientRect().left ?? null,
        findingLeft: findingLink?.getBoundingClientRect().left ?? null,
        findingBorderLeftWidth: findingStyle?.borderLeftWidth ?? null,
        findingBorderLeftStyle: findingStyle?.borderLeftStyle ?? null,
        headerBorderBottomWidth: headerStyle?.borderBottomWidth ?? null,
        headerBorderBottomStyle: headerStyle?.borderBottomStyle ?? null,
        dateBorderBottomWidth: dateStyle?.borderBottomWidth ?? null,
        dateBorderBottomStyle: dateStyle?.borderBottomStyle ?? null,
      };
    });

    expect(geometry.findingLeft, `${theme} TOC indent`).toBeGreaterThan(
      geometry.sectionLeft + 10,
    );
    expect(geometry.findingBorderLeftWidth, `${theme} TOC stem width`).toBe("1px");
    expect(geometry.findingBorderLeftStyle, `${theme} TOC stem style`).toBe("solid");
    expect(geometry.headerBorderBottomWidth, `${theme} header hairline`).toBe("1px");
    expect(geometry.headerBorderBottomStyle, `${theme} header hairline`).toBe("solid");
    expect(geometry.dateBorderBottomWidth, `${theme} dateline hairline`).toBe("1px");
    expect(geometry.dateBorderBottomStyle, `${theme} dateline hairline`).toBe("solid");
  }

  expect(failures).toEqual([]);
});
