(() => {
  const root = document.documentElement;
  const themeToggle = document.getElementById("theme-toggle");
  const metadataElement = document.getElementById("report-metadata");
  const copyToast = document.getElementById("copy-toast");
  let copyToastTimer = null;
  let revealFrameId = null;
  let manualTheme = null;

  function readMetadata() {
    if (!metadataElement) return { findings: [] };
    try {
      return JSON.parse(metadataElement.textContent || "{}");
    } catch {
      return { findings: [] };
    }
  }

  function storedTheme() {
    try {
      const saved = localStorage.getItem("sentryinsight-theme");
      return saved === "light" || saved === "dark" ? saved : null;
    } catch {
      return null;
    }
  }

  function prefersDarkScheme() {
    return Boolean(
      window.matchMedia &&
        window.matchMedia("(prefers-color-scheme: dark)").matches,
    );
  }

  function resolveTheme() {
    return manualTheme || storedTheme() || (prefersDarkScheme() ? "dark" : "light");
  }

  function saveTheme(theme) {
    try {
      localStorage.setItem("sentryinsight-theme", theme);
    } catch {
      // The selected theme still applies for this page when storage is unavailable.
    }
  }

  function applyTheme(theme) {
    const resolved = theme === "dark" ? "dark" : "light";
    root.dataset.theme = resolved;
    const themeColor = document.querySelector('meta[name="theme-color"]');
    if (themeColor) {
      themeColor.setAttribute(
        "content",
        resolved === "dark" ? "#10171d" : "#f4f7f9",
      );
    }
    if (themeToggle) {
      themeToggle.setAttribute("aria-pressed", String(resolved === "dark"));
      themeToggle.textContent = resolved === "dark" ? "Light theme" : "Dark theme";
    }
  }

  function showCopyToast(message) {
    if (!copyToast) return;
    if (copyToastTimer !== null) {
      window.clearTimeout(copyToastTimer);
    }
    copyToast.textContent = message;
    copyToast.hidden = false;
    copyToastTimer = window.setTimeout(() => {
      copyToast.hidden = true;
      copyToastTimer = null;
    }, 1800);
  }

  async function copyHeadingLink(headingId) {
    const url = `${window.location.origin}${window.location.pathname}#${headingId}`;
    window.history.replaceState(null, "", `#${headingId}`);
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(url);
        showCopyToast("Link copied");
        return;
      }
    } catch {
      // Fall back to announcing the address-bar update when clipboard access fails.
    }
    showCopyToast("Link updated in address bar");
  }

  function setupFinding(heading) {
    const disclosure = heading.querySelector(".finding-disclosure");
    const anchor = heading.querySelector(".heading-anchor");
    const icon = heading.querySelector(".disclosure-icon");
    const bodyId = disclosure?.getAttribute("aria-controls");
    const body = bodyId ? document.getElementById(bodyId) : null;
    if (!disclosure || !anchor || !icon || !body) return;

    anchor.addEventListener("click", (event) => {
      event.preventDefault();
      copyHeadingLink(heading.id);
    });
    disclosure.addEventListener("click", () => {
      const expanded = disclosure.getAttribute("aria-expanded") === "true";
      disclosure.setAttribute("aria-expanded", String(!expanded));
      heading.dataset.expanded = String(!expanded);
      body.hidden = expanded;
      icon.textContent = expanded ? "+" : "−";
    });
  }

  function setupFindings() {
    document.querySelectorAll("h3.finding-heading").forEach(setupFinding);
  }

  function requestedCve() {
    const match = /^#(cve-\d{4}-\d{4,})$/i.exec(window.location.hash);
    return match ? match[1].toUpperCase() : null;
  }

  function showHandoffStatus(message) {
    const status = document.getElementById("handoff-status");
    if (!status) return;
    status.textContent = message;
    status.hidden = !message;
  }

  function revealFinding(heading) {
    const disclosure = heading?.querySelector("button.finding-disclosure");
    if (!disclosure) return;
    if (disclosure.getAttribute("aria-expanded") === "false") disclosure.click();
    if (revealFrameId !== null) {
      window.cancelAnimationFrame(revealFrameId);
    }
    revealFrameId = window.requestAnimationFrame(() => {
      revealFrameId = null;
      heading.scrollIntoView({ block: "start" });
      disclosure.focus({ preventScroll: true });
    });
  }

  function receiveFindingHash() {
    let id;
    try { id = decodeURIComponent(window.location.hash.slice(1)); }
    catch { return; }
    revealFinding(document.getElementById(id)?.closest("h3.finding-heading"));
  }

  function receiveCveHandoff(metadata) {
    document.querySelectorAll('.finding-heading[data-handoff-match="true"]').forEach((heading) => {
      heading.removeAttribute("data-handoff-match");
    });

    const cve = requestedCve();
    if (!cve) {
      showHandoffStatus("");
      return;
    }

    const finding = (metadata.findings || []).find((candidate) =>
      (candidate.cve_ids || []).some((candidateCve) => candidateCve.toUpperCase() === cve),
    );
    const heading = finding ? document.getElementById(finding.slug) : null;
    if (!heading) {
      showHandoffStatus(`No current finding matches ${cve}. Showing the current report.`);
      return;
    }

    revealFinding(heading);
    heading.dataset.handoffMatch = "true";
    showHandoffStatus(`Opened finding for ${cve}: ${finding.title}`);

  }

  function enhanceExecutiveSummary() {
    const heading = document.getElementById("executive-summary");
    if (!heading) return;
    const card = document.createElement("section");
    card.className = "executive-summary-card";
    card.setAttribute("aria-labelledby", heading.id);
    const contentNodes = [heading];
    let next = heading.nextSibling;
    while (
      next &&
      !(next.nodeType === Node.ELEMENT_NODE && next.tagName === "H2")
    ) {
      contentNodes.push(next);
      next = next.nextSibling;
    }
    heading.before(card);
    contentNodes.forEach((node) => card.appendChild(node));
  }

  function sanitizeReportContent() {
    const content = document.getElementById("report-content");
    if (!content) return;
    if (!window.DOMPurify) {
      throw new Error("Bundled report sanitizer did not load");
    }
    content.innerHTML = window.DOMPurify.sanitize(content.innerHTML, {
      USE_PROFILES: { html: true },
      ALLOW_DATA_ATTR: true,
      ADD_ATTR: ["target", "rel"],
    });
  }

  function renderAge(metadata) {
    const ageElement = document.getElementById("report-age");
    if (!ageElement || !metadata.generated_at) return;
    const generatedAt = new Date(metadata.generated_at);
    const elapsedMinutes = Math.max(
      0,
      Math.floor((Date.now() - generatedAt.getTime()) / 60000),
    );
    let age = "updated just now";
    if (elapsedMinutes >= 1440) age = `updated ${Math.floor(elapsedMinutes / 1440)}d ago`;
    else if (elapsedMinutes >= 60) age = `updated ${Math.floor(elapsedMinutes / 60)}h ago`;
    else if (elapsedMinutes >= 1) age = `updated ${elapsedMinutes}m ago`;
    ageElement.textContent = ` · ${age}`;
  }

  function setupScrollSpy() {
    if (!("IntersectionObserver" in window)) return;
    const links = [...document.querySelectorAll('nav[aria-label="Report sections"] a')];
    const linksById = new Map();
    for (const link of links) {
      const id = decodeURIComponent(link.hash.slice(1));
      const matching = linksById.get(id) || [];
      matching.push(link);
      linksById.set(id, matching);
    }
    const setCurrent = (id) => {
      links.forEach((link) => link.removeAttribute("aria-current"));
      (linksById.get(id) || []).forEach((link) =>
        link.setAttribute("aria-current", "location"),
      );
    };
    const observer = new IntersectionObserver(
      (entries) => {
        const visible = entries
          .filter((entry) => entry.isIntersecting)
          .sort((left, right) => left.boundingClientRect.top - right.boundingClientRect.top);
        if (visible[0]) setCurrent(visible[0].target.id);
      },
      { rootMargin: "0px 0px -72% 0px", threshold: 0 },
    );
    linksById.forEach((_value, id) => {
      const heading = document.getElementById(id);
      if (heading) observer.observe(heading);
    });
  }

  function indexFilterItem(element) {
    const searchText = (element.dataset.search || element.textContent || "").toLowerCase();
    const severities = new Set(
      (element.dataset.severities || "")
        .split(",")
        .map((value) => value.trim().toLowerCase())
        .filter(Boolean),
    );
    return { element, searchText, severities };
  }

  function itemMatchesFilter(item, tokens, severity) {
    if (severity && !item.severities.has(severity)) return false;
    return tokens.every((token) => item.searchText.includes(token));
  }

  function formatArchiveFilterStatus(
    visibleReports,
    totalReports,
    visibleHistory,
    totalHistory,
    hasActiveFilter,
  ) {
    const reportNoun = totalReports === 1 ? "report" : "reports";
    if (!hasActiveFilter) {
      return `Showing all ${totalReports} retained ${reportNoun}.`;
    }
    const base = `Showing ${visibleReports} of ${totalReports} retained ${reportNoun}`;
    if (totalHistory > 0) {
      return `${base} (${visibleHistory} of ${totalHistory} multi-date CVEs).`;
    }
    return `${base}.`;
  }

  function setupArchiveFilter() {
    const archiveList = document.getElementById("archive-list");
    const searchInput = document.getElementById("archive-search");
    const severitySelect = document.getElementById("archive-severity");
    if (!archiveList || !searchInput || !severitySelect) return;

    const reportNodes = [...archiveList.querySelectorAll(":scope > li.archive-item")];
    if (reportNodes.length === 0) return;

    const resetButton = document.getElementById("archive-filter-reset");
    const statusElement = document.getElementById("archive-filter-status");
    const emptyElement = document.getElementById("archive-filter-empty");
    const emptyResetButton = emptyElement?.querySelector("button");
    const historyNodes = [
      ...document.querySelectorAll("#cve-history .cve-history-list > li"),
    ];
    const historyEmptyElement = document.getElementById("cve-history-filter-empty");
    const validSeverities = new Set(
      [...severitySelect.options].map((option) => option.value),
    );
    const indexedReports = reportNodes.map(indexFilterItem);
    const indexedHistory = historyNodes.map(indexFilterItem);

    function syncUrl(rawQuery, severity) {
      const url = new URL(window.location.href);
      const trimmed = rawQuery.trim();
      if (trimmed) url.searchParams.set("q", trimmed);
      else url.searchParams.delete("q");
      if (severity) url.searchParams.set("severity", severity);
      else url.searchParams.delete("severity");
      const next = `${url.pathname}${url.search}${url.hash}`;
      const current = `${window.location.pathname}${window.location.search}${window.location.hash}`;
      if (next !== current) {
        history.replaceState(null, "", next);
      }
    }

    function applyFilter({ updateUrl }) {
      const rawQuery = searchInput.value || "";
      const rawSeverity = (severitySelect.value || "").trim().toLowerCase();
      const severity = validSeverities.has(rawSeverity) ? rawSeverity : "";
      const tokens = rawQuery.trim().toLowerCase().split(/\s+/).filter(Boolean);
      const hasActiveFilter = tokens.length > 0 || Boolean(severity);

      let visibleReports = 0;
      for (const item of indexedReports) {
        const matched = !hasActiveFilter || itemMatchesFilter(item, tokens, severity);
        item.element.hidden = !matched;
        if (matched) visibleReports += 1;
      }

      let visibleHistory = 0;
      for (const item of indexedHistory) {
        const matched = !hasActiveFilter || itemMatchesFilter(item, tokens, severity);
        item.element.hidden = !matched;
        if (matched) visibleHistory += 1;
      }

      archiveList.hidden = visibleReports === 0;
      if (emptyElement) emptyElement.hidden = visibleReports > 0;
      if (historyEmptyElement) {
        historyEmptyElement.hidden = !hasActiveFilter || visibleHistory > 0;
      }
      if (resetButton) resetButton.disabled = !hasActiveFilter;
      if (statusElement) {
        statusElement.textContent = formatArchiveFilterStatus(
          visibleReports,
          indexedReports.length,
          visibleHistory,
          indexedHistory.length,
          hasActiveFilter,
        );
      }
      if (updateUrl) syncUrl(rawQuery, severity);
    }

    function hydrateFromUrl() {
      const params = new URLSearchParams(window.location.search);
      const rawQuery = params.get("q") || "";
      const rawSeverity = (params.get("severity") || "").trim().toLowerCase();
      searchInput.value = rawQuery;
      severitySelect.value = validSeverities.has(rawSeverity) ? rawSeverity : "";
      applyFilter({ updateUrl: false });
    }

    function handleReset() {
      searchInput.value = "";
      severitySelect.value = "";
      applyFilter({ updateUrl: true });
      searchInput.focus();
    }

    searchInput.addEventListener("input", () => applyFilter({ updateUrl: true }));
    severitySelect.addEventListener("change", () => applyFilter({ updateUrl: true }));
    resetButton?.addEventListener("click", handleReset);
    emptyResetButton?.addEventListener("click", handleReset);
    window.addEventListener("popstate", hydrateFromUrl);
    window.addEventListener("pageshow", hydrateFromUrl);
    hydrateFromUrl();
  }

  const metadata = readMetadata();
  applyTheme(resolveTheme());
  if (window.matchMedia) {
    const colorSchemeQuery = window.matchMedia("(prefers-color-scheme: dark)");
    if (typeof colorSchemeQuery.addEventListener === "function") {
      colorSchemeQuery.addEventListener("change", (event) => {
        if (!(manualTheme || storedTheme())) {
          applyTheme(event.matches ? "dark" : "light");
        }
      });
    }
  }
  themeToggle?.addEventListener("click", () => {
    const nextTheme = root.dataset.theme === "dark" ? "light" : "dark";
    manualTheme = nextTheme;
    saveTheme(nextTheme);
    applyTheme(nextTheme);
  });
  sanitizeReportContent();
  enhanceExecutiveSummary();
  setupFindings();
  setupArchiveFilter();
  receiveCveHandoff(metadata);
  receiveFindingHash();
  window.addEventListener("hashchange", () => {
    receiveCveHandoff(metadata);
    receiveFindingHash();
  });
  document
    .querySelectorAll('nav[aria-label="Report sections"] a, a.triage-finding-link')
    .forEach((link) => {
    link.addEventListener("click", () => {
      // Same-fragment clicks do not dispatch hashchange. Keep native history.
      let id;
      try { id = decodeURIComponent(link.hash.slice(1)); }
      catch { return; }
      revealFinding(document.getElementById(id));
    });
  });
  renderAge(metadata);
  setupScrollSpy();
})();
