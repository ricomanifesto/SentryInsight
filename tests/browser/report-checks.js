import { expect } from "@playwright/test";

// Checks shared by the current report and valid-report-shapes.spec.js. A
// finding title is free text, and one CVE ID can begin another.

export function summaryHeading(page) {
  return page.getByRole("heading", { level: 2, name: "Executive Summary", exact: true });
}

export function cveChip(heading, cve) {
  return heading.locator("a.cve-chip").filter({ hasText: new RegExp(`^${cve}$`) });
}

// Each contents entry is a bare link. A finding's entry adds nothing to its
// title from the report data; the page may drop CVE IDs that end the title.
export async function expectPlainContents(page, metadata) {
  const contents = page.locator(".desktop-toc nav");
  const entries = await contents.evaluate((nav) =>
    [...nav.childNodes].map((node) => ({
      plain: node.nodeName === "A" && node.childElementCount === 0,
      slug: decodeURIComponent(node.hash || "").slice(1),
      text: node.textContent,
    })),
  );
  expect(entries.filter((entry) => !entry.plain)).toEqual([]);
  const titles = new Map(metadata.findings.map(({ slug, title }) => [slug, title]));
  for (const { slug, text } of entries) {
    expect(text.trim()).not.toBe("");
    const title = titles.get(slug);
    if (title === undefined) expect(text).not.toContain("Active exploitation");
    else expect(title.slice(0, text.length)).toBe(text);
  }
  const slugs = entries.map((entry) => entry.slug);
  expect(slugs).toEqual(expect.arrayContaining([...titles.keys()]));
}
