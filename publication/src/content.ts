import fs from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";

import { sha256 } from "./canonical";
import type { GitClient } from "./git";

interface DigestContentIdentityModule {
  digestContentDigest(newsData: unknown): string;
}

function readPayload(payloadDir: string, relativePath: string): Buffer {
  const filePath = path.join(payloadDir, ...relativePath.split("/"));
  if (!fs.existsSync(filePath)) {
    throw new Error(`${relativePath} is missing from the accepted payload`);
  }
  return fs.readFileSync(filePath);
}

function digestContent(repoRoot: string): DigestContentIdentityModule {
  const dynamicRequire = createRequire(path.join(repoRoot, "package.json"));
  return dynamicRequire(
    path.join(repoRoot, "scripts", "digest-content-identity.js"),
  ) as DigestContentIdentityModule;
}

export function contentIdentityFor(params: {
  readonly site: string;
  readonly payloadDir: string;
  readonly repoRoot: string;
}): Record<string, unknown> {
  const { site, payloadDir, repoRoot } = params;
  if (site === "SentryDigest") {
    const news = readPayload(payloadDir, "news-data.json");
    const feed = readPayload(payloadDir, "feed.xml");
    const archive = path.join(payloadDir, "archive");
    const dates = fs.existsSync(archive)
      ? fs
          .readdirSync(archive)
          .filter((name) => /^\d{4}-\d{2}-\d{2}$/.test(name))
          .sort()
      : [];
    return {
      digest_content_digest: digestContent(repoRoot).digestContentDigest(
        JSON.parse(news.toString("utf8")),
      ),
      feed_sha256: sha256(feed),
      news_data_sha256: sha256(news),
      newest_issue_date: dates.at(-1) || null,
    };
  }
  if (site === "SentryInsight") {
    const findingsBytes = readPayload(payloadDir, "current-findings.json");
    const findings = JSON.parse(findingsBytes.toString("utf8")) as {
      report_date?: unknown;
      generated_at?: unknown;
    };
    const identity: Record<string, unknown> = {
      report_date: findings.report_date,
      generated_at: findings.generated_at,
      current_findings_sha256: sha256(findingsBytes),
    };
    const reportMarkdownPath = path.join(payloadDir, "index.md");
    if (fs.existsSync(reportMarkdownPath)) {
      identity.report_markdown_sha256 = sha256(fs.readFileSync(reportMarkdownPath));
    }
    return identity;
  }
  if (site === "GRCInsight") {
    const bytes = readPayload(payloadDir, "publication-state.json");
    const parsed = JSON.parse(bytes.toString("utf8")) as {
      report_generated_at?: unknown;
    };
    return {
      report_generated_at: parsed.report_generated_at,
      publication_state_digest: sha256(bytes),
    };
  }
  throw new Error(`no content identity for ${site}`);
}

export function digestContentAt(
  git: Pick<GitClient, "showFile">,
  repoRoot: string,
  revision: string,
): { readonly digest_content_digest: string } {
  const news = git.showFile(revision, "news-data.json");
  if (!news) throw new Error(`news-data.json is missing at ${revision}`);
  return {
    digest_content_digest: digestContent(repoRoot).digestContentDigest(
      JSON.parse(news.toString("utf8")),
    ),
  };
}
