import { expect, test } from "@playwright/test";
import { contrastRatio } from "./contrast.js";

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

test("filters archive locally by CVE ID, finding keyword, and severity", async ({
  page,
}) => {
  const failures = collectPageFailures(page);
  const response = await page.goto("/reports/");
  expect(response?.ok()).toBeTruthy();

  const items = page.locator("#archive-list > li.archive-item");
  const totalCount = await items.count();
  expect(totalCount).toBeGreaterThan(0);

  const search = page.locator("#archive-search");
  const severity = page.locator("#archive-severity");
  const reset = page.locator("#archive-filter-reset");
  const status = page.locator("#archive-filter-status");
  const empty = page.locator("#archive-filter-empty");

  await expect(status).toHaveText(
    `Showing all ${totalCount} retained ${totalCount === 1 ? "report" : "reports"}.`,
  );
  await expect(reset).toBeDisabled();
  await expect(empty).toBeHidden();

  // Extract a real CVE present in the archive for deterministic verification.
  const sample = await page.evaluate(() => {
    const nodes = [...document.querySelectorAll("#archive-list > li.archive-item")];
    const records = nodes.map((node) => ({
      date: node.dataset.reportDate || "",
      cves: (node.dataset.cves || "").split(",").filter(Boolean),
      severities: (node.dataset.severities || "").split(",").filter(Boolean),
      search: node.dataset.search || "",
    }));
    const withCve = records.find((record) => record.cves.length > 0);
    const targetCve = withCve ? withCve.cves[0] : "";
    const cveMatches = records.filter((record) =>
      record.search.includes(targetCve.toLowerCase()),
    ).length;
    const criticalMatches = records.filter((record) =>
      record.severities.includes("critical"),
    ).length;
    return { targetCve, cveMatches, criticalMatches };
  });

  expect(sample.targetCve).toMatch(/^CVE-\d{4}-\d{4,}$/);
  expect(sample.cveMatches).toBeGreaterThan(0);

  const requests = [];
  page.on("request", (request) => requests.push(request.url()));

  // Filter by lowercase CVE ID.
  await search.fill(sample.targetCve.toLowerCase());
  await expect(page.locator("#archive-list > li.archive-item:visible")).toHaveCount(
    sample.cveMatches,
  );
  await expect(reset).toBeEnabled();
  await expect(status).toContainText(
    `Showing ${sample.cveMatches} of ${totalCount} retained`,
  );
  await expect(page).toHaveURL(
    new RegExp(`\\?q=${encodeURIComponent(sample.targetCve.toLowerCase())}$`),
  );

  // Filter by keyword ("Veeam") and refine by severity.
  await search.fill("Veeam");
  const veeamVisible = await page
    .locator("#archive-list > li.archive-item:visible")
    .count();
  expect(veeamVisible).toBeGreaterThan(0);
  expect(veeamVisible).toBeLessThan(totalCount);

  await severity.selectOption("high");
  const veeamHighExpected = await page.evaluate(() => {
    const nodes = [...document.querySelectorAll("#archive-list > li.archive-item")];
    return nodes.filter((node) => {
      const sevs = (node.dataset.severities || "").split(",");
      return sevs.includes("high") && (node.dataset.search || "").includes("veeam");
    }).length;
  });
  await expect(page.locator("#archive-list > li.archive-item:visible")).toHaveCount(
    veeamHighExpected,
  );
  await expect(page).toHaveURL(/\?q=Veeam&severity=high$/);

  // Clear query and test severity-only filter.
  await search.fill("");
  await severity.selectOption("critical");
  await expect(page.locator("#archive-list > li.archive-item:visible")).toHaveCount(
    sample.criticalMatches,
  );
  await expect(page).toHaveURL(/\?severity=critical$/);
  expect(requests).toEqual([]);
  expect(failures).toEqual([]);
});

test("hydrates filters from URL query params and preserves hash anchors", async ({
  page,
}) => {
  const failures = collectPageFailures(page);
  await page.goto("/reports/?q=Veeam&severity=critical#cve-history");

  const search = page.locator("#archive-search");
  const severity = page.locator("#archive-severity");
  await expect(search).toHaveValue("Veeam");
  await expect(severity).toHaveValue("critical");
  expect(await page.evaluate(() => window.location.hash)).toBe("#cve-history");

  const expectedCount = await page.evaluate(() => {
    const nodes = [...document.querySelectorAll("#archive-list > li.archive-item")];
    return nodes.filter((node) => {
      const sevs = (node.dataset.severities || "").split(",");
      return sevs.includes("critical") && (node.dataset.search || "").includes("veeam");
    }).length;
  });
  await expect(page.locator("#archive-list > li.archive-item:visible")).toHaveCount(
    expectedCount,
  );

  // Updating filter keeps #cve-history hash intact.
  await search.fill("OpenEMR");
  await expect(page).toHaveURL(/\?q=OpenEMR&severity=critical#cve-history$/);

  // Invalid severity parameter degrades cleanly to all severities.
  await page.goto("/reports/?severity=not-a-severity");
  const totalCount = await page.locator("#archive-list > li.archive-item").count();
  await expect(severity).toHaveValue("");
  await expect(page.locator("#archive-list > li.archive-item:visible")).toHaveCount(
    totalCount,
  );
  expect(failures).toEqual([]);
});

test("handles zero-match empty state with focus-safe reset controls", async ({
  page,
}) => {
  const failures = collectPageFailures(page);
  await page.goto("/reports/");

  const totalCount = await page.locator("#archive-list > li.archive-item").count();
  const search = page.locator("#archive-search");
  const reset = page.locator("#archive-filter-reset");
  const empty = page.locator("#archive-filter-empty");
  const emptyReset = empty.locator("button");
  const status = page.locator("#archive-filter-status");

  await search.fill("zzz-nonexistent-cve-999999");
  await expect(page.locator("#archive-list > li.archive-item:visible")).toHaveCount(0);
  await expect(empty).toBeVisible();
  await expect(status).toContainText(`Showing 0 of ${totalCount} retained`);

  // Primary reset button restores results and moves focus safely to search input.
  await reset.click();
  await expect(page.locator("#archive-list > li.archive-item:visible")).toHaveCount(
    totalCount,
  );
  await expect(empty).toBeHidden();
  await expect(reset).toBeDisabled();
  await expect(search).toHaveValue("");
  await expect(search).toBeFocused();
  expect(await page.evaluate(() => window.location.search)).toBe("");

  // Empty-state recovery button also restores results and preserves focus.
  await search.fill("zzz-nonexistent-cve-999999");
  await expect(empty).toBeVisible();
  await emptyReset.click();
  await expect(page.locator("#archive-list > li.archive-item:visible")).toHaveCount(
    totalCount,
  );
  await expect(empty).toBeHidden();
  await expect(search).toBeFocused();
  expect(failures).toEqual([]);
});

test("keeps archive reports accessible without JavaScript", async ({ browser }) => {
  const context = await browser.newContext({ javaScriptEnabled: false });
  const page = await context.newPage();
  const response = await page.goto("/reports/");
  expect(response?.ok()).toBeTruthy();

  const totalCount = await page.locator("#archive-list > li.archive-item").count();
  expect(totalCount).toBeGreaterThan(0);
  await expect(page.locator("#archive-list > li.archive-item").first()).toBeVisible();
  await expect(page.locator("#archive-filter-empty")).toBeHidden();
  await context.close();
});

test("meets WCAG AA contrast in light and dark themes on archive filter controls", async ({
  page,
}) => {
  const failures = collectPageFailures(page);
  await page.goto("/reports/");
  await page.locator("#archive-search").fill("CVE");

  for (const theme of ["light", "dark"]) {
    if (theme === "dark") {
      await page.locator("#theme-toggle").click();
      await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    }
    expect(
      await contrastRatio(page, "#archive-search", "#archive-search"),
      `${theme} search input`,
    ).toBeGreaterThanOrEqual(4.5);
    expect(
      await contrastRatio(page, "#archive-severity", "#archive-severity"),
      `${theme} severity select`,
    ).toBeGreaterThanOrEqual(4.5);
    expect(
      await contrastRatio(page, '.archive-filter label[for="archive-search"]', ".archive-filter"),
      `${theme} filter label`,
    ).toBeGreaterThanOrEqual(4.5);
    expect(
      await contrastRatio(page, "#archive-filter-status", ".archive-filter"),
      `${theme} status text`,
    ).toBeGreaterThanOrEqual(4.5);
    expect(
      await contrastRatio(page, "#archive-filter-reset", "#archive-filter-reset"),
      `${theme} reset button`,
    ).toBeGreaterThanOrEqual(4.5);
  }
  expect(failures).toEqual([]);
});

for (const viewport of [
  { width: 375, height: 812 },
  { width: 1280, height: 800 },
]) {
  test(`has zero horizontal overflow on archive page at ${viewport.width}px`, async ({
    page,
  }) => {
    const failures = collectPageFailures(page);
    await page.setViewportSize(viewport);
    await page.goto("/reports/");

    const checkLayout = async () => {
      const metrics = await page.evaluate(() => {
        const selectors = [
          "#archive-trends-30d",
          ".archive-filter",
          "#archive-search",
          "#archive-severity",
          "#archive-filter-reset",
        ];
        const boxes = selectors.map((selector) => {
          const rect = document.querySelector(selector).getBoundingClientRect();
          return { selector, left: rect.left, right: rect.right };
        });
        return {
          scrollWidth: document.documentElement.scrollWidth,
          clientWidth: document.documentElement.clientWidth,
          innerWidth: window.innerWidth,
          boxes,
        };
      });
      expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.clientWidth);
      for (const box of metrics.boxes) {
        expect(box.left, box.selector).toBeGreaterThanOrEqual(0);
        expect(box.right, box.selector).toBeLessThanOrEqual(metrics.innerWidth + 1);
      }
    };

    await checkLayout();
    await page.locator("#archive-search").fill("CVE-2026-142748");
    await checkLayout();
    expect(failures).toEqual([]);
  });
}

test("renders 30-day archive summary and serves machine-readable trends.json", async ({
  page,
  request,
}) => {
  const failures = collectPageFailures(page);
  const trendsResponse = await request.get("/reports/trends.json");
  expect(trendsResponse.ok()).toBeTruthy();
  const trends = await trendsResponse.json();
  expect(trends.schema_version).toBe(1);
  expect(trends.window_days).toBe(30);

  await page.goto("/reports/");
  const section = page.getByRole("region", { name: "30-day archive summary" });
  await expect(section).toBeVisible();
  await expect(section.locator('a[href="trends.json"]')).toBeVisible();

  const recurringLinks = await section
    .locator(".archive-trends-recurring a.archive-cve")
    .evaluateAll((links) => links.map((a) => a.getAttribute("href")));
  expect(recurringLinks.length).toBe(trends.recurring_cves.length);
  for (const href of recurringLinks) {
    const [targetPath, anchor] = href.split("#");
    const response = await request.get(new URL(targetPath, page.url()).toString());
    expect(response.ok(), href).toBeTruthy();
    expect(await response.text(), href).toContain(`id="${anchor}"`);
  }

  for (const theme of ["light", "dark"]) {
    if (theme === "dark") {
      await page.locator("#theme-toggle").click();
      await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    }
    expect(
      await contrastRatio(page, "#archive-trends-30d-heading", ".archive-trends"),
      `${theme} trends heading`,
    ).toBeGreaterThanOrEqual(4.5);
    expect(
      await contrastRatio(page, ".archive-trends-disclosure", ".archive-trends"),
      `${theme} trends disclosure`,
    ).toBeGreaterThanOrEqual(4.5);
    expect(
      await contrastRatio(page, ".archive-trends-stat dd strong", ".archive-trends-stat"),
      `${theme} trends stat value`,
    ).toBeGreaterThanOrEqual(4.5);
  }
  expect(failures).toEqual([]);
});

test("uses sentence-case archive headers, concentric 10px/6px radii, and primary tabular stat hierarchy", async ({
  page,
}) => {
  const failures = collectPageFailures(page);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto("/reports/");

  const styles = await page.evaluate(() => {
    const read = (selector) => {
      const element = document.querySelector(selector);
      if (!element) return null;
      const computed = getComputedStyle(element);
      return {
        borderRadius: computed.borderRadius,
        borderTopWidth: computed.borderTopWidth,
        borderTopStyle: computed.borderTopStyle,
        textTransform: computed.textTransform,
        fontWeight: Number(computed.fontWeight),
        fontSize: Number.parseFloat(computed.fontSize),
        fontVariantNumeric: computed.fontVariantNumeric,
      };
    };
    return {
      heading: read(".archive-page h1"),
      headingTextWrap: (() => {
        const element = document.querySelector(".archive-page h1");
        return element ? getComputedStyle(element).textWrap : null;
      })(),
      brandMarkSrc: document.querySelector(".brand-mark")?.getAttribute("src") ?? null,
      brandMarkWidth:
        document.querySelector(".brand-mark")?.getBoundingClientRect().width ?? null,
      brandWordmark: read(".brand-wordmark"),
      trends: read(".archive-trends"),
      trendsStat: read(".archive-trends-stat"),
      trendsStatLabel: read(".archive-trends-stat dt"),
      trendsSubheading: read(".archive-trends-subheading"),
      primaryValue: read(".archive-trends-stat-primary dd strong"),
      secondaryValue: read(
        ".archive-trends-stat:not(.archive-trends-stat-primary) dd strong",
      ),
      filter: read(".archive-filter"),
      search: read("#archive-search"),
      severity: read("#archive-severity"),
      reset: read("#archive-filter-reset"),
    };
  });

  await expect(page.locator(".eyebrow")).toHaveCount(0);
  expect(styles.heading.fontWeight).toBe(550);
  expect(styles.headingTextWrap).toBe("balance");
  expect(styles.brandMarkSrc).toBe("../assets/icon.svg");
  expect(styles.brandMarkWidth).toBe(28);
  expect(styles.brandWordmark.fontSize).toBeCloseTo(18, 2);
  expect(styles.brandWordmark.fontWeight).toBe(650);
  expect(styles.trendsStatLabel.textTransform).toBe("none");
  if (styles.trendsSubheading) {
    expect(styles.trendsSubheading.textTransform).toBe("none");
  }

  expect(styles.trends.borderRadius).toBe("10px");
  expect(styles.trends.borderTopWidth).toBe("1px");
  expect(styles.trends.borderTopStyle).toBe("solid");
  expect(styles.trendsStat.borderRadius).toBe("6px");
  expect(styles.trendsStat.borderTopWidth).toBe("1px");
  expect(styles.trendsStat.borderTopStyle).toBe("solid");

  expect(styles.filter.borderRadius).toBe("10px");
  expect(styles.filter.borderTopWidth).toBe("1px");
  expect(styles.filter.borderTopStyle).toBe("solid");
  expect(styles.search.borderRadius).toBe("6px");
  expect(styles.severity.borderRadius).toBe("6px");
  expect(styles.reset.borderRadius).toBe("6px");

  expect(styles.primaryValue.fontVariantNumeric).toContain("tabular-nums");
  expect(styles.primaryValue.fontSize).toBeGreaterThan(
    styles.secondaryValue.fontSize,
  );
  expect(failures).toEqual([]);
});

test("honors OS dark preference and syncs theme-color on archive page", async ({
  browser,
}) => {
  for (const scenario of [
    {
      name: "unset storage with OS dark resolves to dark",
      colorScheme: "dark",
      stored: null,
      expectedTheme: "dark",
      expectedThemeColor: "#10171d",
      expectedPressed: "true",
    },
    {
      name: "stored light overrides OS dark",
      colorScheme: "dark",
      stored: "light",
      expectedTheme: "light",
      expectedThemeColor: "#f4f7f9",
      expectedPressed: "false",
    },
    {
      name: "stored dark overrides OS light",
      colorScheme: "light",
      stored: "dark",
      expectedTheme: "dark",
      expectedThemeColor: "#10171d",
      expectedPressed: "true",
    },
  ]) {
    const context = await browser.newContext({ colorScheme: scenario.colorScheme });
    const page = await context.newPage();
    if (scenario.stored !== null) {
      await page.addInitScript((value) => {
        localStorage.setItem("sentryinsight-theme", value);
      }, scenario.stored);
    }

    await page.goto("/reports/");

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
    await context.close();
  }
});
