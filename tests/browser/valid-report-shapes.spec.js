import { execFileSync } from "node:child_process";
import { expect, test } from "@playwright/test";
import { cveChip, expectPlainContents, summaryHeading } from "./report-checks.js";

// The publishing checks run on whatever report was just generated, so a valid
// title or CVE pair they reject discards that report. No live report is used.
const TITLE = "Fake executive summary lure under Active exploitation";
let rendered;
test.beforeAll(() => {
  rendered = execFileSync(".venv/bin/python", ["-B", "-c", `
import sys, tempfile
from pathlib import Path
sys.path.insert(0, "tests")
from test_report_artifact import REPORT
from test_site_builder import build_fixture
report = REPORT.replace("### Example vulnerability", "### " + sys.argv[1])
with tempfile.TemporaryDirectory() as directory:
    print((build_fixture(Path(directory), report) / "index.html").read_text())
`, TITLE], { encoding: "utf8" });
});

test("publishing checks accept valid titles and CVE pairs, not leaked labels", async ({ page }) => {
  await page.route("**/valid-shapes.html", (route) => route.fulfill({
    contentType: "text/html", body: rendered,
  }));
  await page.goto("/valid-shapes.html");
  const metadata = JSON.parse(await page.locator("#report-metadata").textContent());
  const [finding] = metadata.findings;
  expect(finding.title).toContain(TITLE);
  expect(finding.cve_ids).toEqual(["CVE-2026-1234", "CVE-2026-12345678"]);

  await expect(summaryHeading(page)).toHaveCount(1);
  for (const cve of finding.cve_ids) {
    await expect(cveChip(page.locator(`h3[id="${finding.slug}"]`), cve)).toHaveCount(1);
  }
  await expectPlainContents(page, metadata);

  const entry = page.locator(`.desktop-toc nav a[href="#${finding.slug}"]`);
  const original = await entry.evaluate((link) => link.outerHTML);
  const checkContents = async (html) => {
    await page.locator(".desktop-toc nav").evaluate((nav, value) => { nav.innerHTML = value; }, html);
    await expectPlainContents(page, { findings: [finding] });
  };
  await checkContents(original);
  for (const leaked of [
    original.replace("</a>", " Exploited in the wild</a>"),
    original.replace("</a>", "<span></span></a>"),
    `${original}<span>Critical</span>`,
  ]) {
    await expect(checkContents(leaked)).rejects.toThrow();
  }
});
