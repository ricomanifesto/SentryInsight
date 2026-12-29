"""Validation rules for generated exploitation reports."""

from dataclasses import dataclass
import html
from html.parser import HTMLParser
import re
from typing import Any, Iterable, List

from markdown_it import MarkdownIt

from .article_policy import contains_virtual_event_tag
from .heading_identity import normalize_heading_identity
from .markdown_code import (
    HTML_BLOCK_CLOSE_PATTERN as HTML_BLOCK_CLOSE_PATTERN,
    HTML_BLOCK_OPEN_PATTERN as HTML_BLOCK_OPEN_PATTERN,
    LIST_ITEM_PATTERN as LIST_ITEM_PATTERN,
    MARKDOWN_ESCAPE_PATTERN as MARKDOWN_ESCAPE_PATTERN,
    NESTED_LIST_ITEM_PATTERN,
    THEMATIC_BREAK_PATTERN,
    VOID_HTML_TAGS as VOID_HTML_TAGS,
    find_closing_inline_code_delimiter,
    find_html_tag_close as find_html_tag_close,
    has_odd_backslash_escape,
    indentation_columns,
    is_fence_closer,
    iter_html_tags as iter_html_tags,
    list_item_content_indent as list_item_content_indent,
    normalize_markdown_escapes,
    parse_fence_opener,
    preserve_markdown_escaped_html,
    preserve_markdown_escaped_html_in_text as preserve_markdown_escaped_html_in_text,
    starts_html_block as starts_html_block,
    strip_fenced_code_blocks as strip_fenced_code_blocks,
    strip_indented_code_blocks as strip_indented_code_blocks,
    strip_inline_code_spans as strip_inline_code_spans,
    strip_inline_code_spans_in_text as strip_inline_code_spans_in_text,
    strip_markdown_block_code as strip_markdown_block_code,
    strip_markdown_code,
    update_html_block_stack as update_html_block_stack,
    visual_columns,
)
from .report_findings import report_findings

REQUIRED_SECTIONS = (
    "# Exploitation Report",
    "## Executive Summary",
    "## Active Exploitation Details",
    "## Affected Systems and Products",
    "## Attack Vectors and Techniques",
    "## Threat Actor Activities",
)
SOURCE_ATTRIBUTION_SECTION = "## Source Attribution"
SOURCE_ATTRIBUTION_SECTION_PATTERN = re.compile(
    rf"^{re.escape(SOURCE_ATTRIBUTION_SECTION)}\s*$",
    re.MULTILINE,
)

ERROR_MARKERS = (
    "# Error",
    "Error code:",
    "Error Generating Exploitation Report",
    "Invalid Model",
    "credit balance is too low",
    "authentication_error",
    "not_found_error",
    "rate_limit_error",
    "overloaded_error",
)

ACTIVE_CONTENT_MARKERS = (
    "<script",
    "</script",
    "<iframe",
    "<object",
    "<embed",
)

MARKDOWN_LINK_DESTINATION_PATTERN = re.compile(
    r"\]\(\s*(?P<destination><[^>\n]*>|[^)\s]+)"
)
MARKDOWN_REFERENCE_DESTINATION_PATTERN = re.compile(
    r"^[ \t]{0,3}\[[^\]\n]+\]:[ \t]*(?:\r?\n[ \t]*)?"
    r"(?P<destination><[^>\n]*>|[^\s]+)",
    re.MULTILINE,
)
HTML_EVENT_ATTRIBUTE_PATTERN = re.compile(r"^on[a-z0-9_-]+$", re.IGNORECASE)
CVE_ID_PATTERN = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)
SECTION_HEADING_PATTERN = re.compile(r"^##\s+", re.MULTILINE)
SENTENCE_END_PATTERN = re.compile(r"[.!?](?:\s+|$)")
THREAT_ACTIVITY_MARKER_PATTERN = re.compile(
    r"\b(?:campaigns?|threat actors?)\b",
    re.IGNORECASE,
)
STRONG_MARKER = "**"
MARKDOWN_PARSER = MarkdownIt("commonmark")
URL_ATTRIBUTE_NAMES = {
    "action",
    "formaction",
    "href",
    "src",
    "xlink:href",
}
ACTIVE_CONTENT_PATTERNS = (
    re.compile(
        r"j[\x00-\x20]*a[\x00-\x20]*v[\x00-\x20]*a[\x00-\x20]*"
        r"s[\x00-\x20]*c[\x00-\x20]*r[\x00-\x20]*i[\x00-\x20]*"
        r"p[\x00-\x20]*t[\x00-\x20]*:",
        re.IGNORECASE,
    ),
)


MALFORMED_MARKDOWN_EXCERPT_LIMIT = 200


@dataclass(frozen=True)
class MalformedBoldListDetail:
    reason: str
    line: int
    excerpt: str


@dataclass(frozen=True)
class ReportValidationIssue:
    code: str
    message: str
    markdown_reason: str | None = None
    markdown_line: int | None = None
    markdown_excerpt: str | None = None


# Report-quality and coverage checks that advisory grounding logs instead of
# blocking. Safety checks and the structure the renderer depends on always block.
ADVISORY_CONTENT_CODES = frozenset(
    {
        "executive_summary_readability",
        "missing_expected_cves",
        "underpopulated_threat_actor_activities",
    }
)


def blocking_issues(
    issues: List["ReportValidationIssue"],
) -> List["ReportValidationIssue"]:
    """Issues that still block publication under advisory grounding."""
    return [issue for issue in issues if issue.code not in ADVISORY_CONTENT_CODES]


class ActiveContentHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.has_active_content = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._check_attrs(attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._check_attrs(attrs)

    def _check_attrs(self, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if HTML_EVENT_ATTRIBUTE_PATTERN.match(name):
                self.has_active_content = True
                return
            if (
                value is not None
                and name.casefold() in URL_ATTRIBUTE_NAMES
                and has_javascript_scheme(value)
            ):
                self.has_active_content = True
                return


def sanitize_markdown_excerpt(
    line: str, limit: int = MALFORMED_MARKDOWN_EXCERPT_LIMIT
) -> str:
    """Return a single-line bounded excerpt with control characters neutralized."""
    first_line = line.splitlines()[0] if line.splitlines() else ""
    cleaned = "".join(
        " " if ord(character) < 32 or ord(character) == 127 else character
        for character in first_line
    ).rstrip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


def has_malformed_bold_list_item(markdown: str) -> bool:
    """Return True for list items that are only a broken or empty bold label."""
    return malformed_bold_list_detail(markdown) is not None


def malformed_bold_list_reason(markdown: str) -> str | None:
    """Return a fixed category for the first failure, never candidate text."""
    detail = malformed_bold_list_detail(markdown)
    return detail.reason if detail is not None else None


def malformed_bold_list_detail(markdown: str) -> MalformedBoldListDetail | None:
    """Return the fixed category, 1-based line number and bounded excerpt of the first failure."""
    lines = markdown.splitlines()
    tokens = MARKDOWN_PARSER.parse(markdown)
    for index, token in enumerate(tokens):
        if token.type != "inline" or not token.content.lstrip().startswith(
            STRONG_MARKER
        ):
            continue

        if not is_list_item_inline_token(tokens, index):
            continue

        reason: str | None = None
        if not inline_token_starts_with_strong(token):
            reason = "invalid_bold_label"
        else:
            remaining_text = text_after_first_strong_token(token)
            if not has_meaningful_list_suffix(
                remaining_text
            ) and not list_item_has_following_content(tokens, index):
                reason = "missing_bold_label_description"

        if reason is not None:
            token_map = token.map or (tokens[index - 1].map if index > 0 else None)
            line_index = token_map[0] if token_map else 0
            raw_line = (
                lines[line_index] if 0 <= line_index < len(lines) else token.content
            )
            excerpt = sanitize_markdown_excerpt(raw_line) or sanitize_markdown_excerpt(
                token.content
            )
            return MalformedBoldListDetail(
                reason=reason,
                line=line_index + 1,
                excerpt=excerpt,
            )

    return None


def is_list_item_inline_token(tokens: list, inline_index: int) -> bool:
    """Only the first paragraph directly owned by a list item is its label.

    Later paragraphs and quoted source prose may be fully emphasized without
    becoming new labels. Nested list items still have their own first paragraph.
    """
    # Track ownership rather than adjacency: comments, code, or other blocks
    # before the first direct paragraph must not let a broken label bypass us.
    parents: list[tuple[str, int]] = []
    first_paragraphs: dict[int, int] = {}
    for index, token in enumerate(tokens[:inline_index]):
        if token.nesting == 1:
            if (
                token.type == "paragraph_open"
                and parents
                and parents[-1][0] == "list_item_open"
            ):
                first_paragraphs.setdefault(parents[-1][1], index)
            parents.append((token.type, index))
        elif token.nesting == -1 and parents:
            parents.pop()

    return (
        len(parents) >= 2
        and parents[-1][0] == "paragraph_open"
        and parents[-2][0] == "list_item_open"
        and first_paragraphs.get(parents[-2][1]) == parents[-1][1]
    )


def inline_token_starts_with_strong(token) -> bool:
    for child in token.children or []:
        # The parser keeps a leading non-ASCII space, such as U+00A0, as text.
        if child.type == "text" and not child.content.strip():
            continue
        if child.type == "em_open":
            continue
        return child.type == "strong_open"

    return False


def text_after_first_strong_token(token) -> str:
    strong_depth = 0
    label_closed = False
    output: list[str] = []
    for child in token.children or []:
        if not label_closed and child.type == "strong_open":
            strong_depth += 1
            continue
        if not label_closed and child.type == "strong_close" and strong_depth:
            strong_depth -= 1
            label_closed = strong_depth == 0
            continue
        if label_closed:
            output.append(child.content)

    return "".join(output).strip()


def list_item_has_following_content(tokens: list, inline_index: int) -> bool:
    list_item_depth = 0
    for token in reversed(tokens[: inline_index + 1]):
        if token.type == "list_item_close":
            list_item_depth += 1
        elif token.type == "list_item_open":
            if list_item_depth == 0:
                break
            list_item_depth -= 1

    nested_list_depth = 0
    for token in tokens[inline_index + 1 :]:
        if token.type == "list_item_open":
            list_item_depth += 1
        elif token.type == "list_item_close":
            if list_item_depth == 0:
                return False
            list_item_depth -= 1
        elif token.type in {"bullet_list_open", "ordered_list_open"}:
            if nested_list_depth == 0:
                return True
            nested_list_depth += 1
        elif token.type in {"bullet_list_close", "ordered_list_close"}:
            nested_list_depth = max(nested_list_depth - 1, 0)
        elif token.type == "inline" and has_meaningful_list_suffix(token.content):
            return True
        elif token.type in {"code_block", "fence"} and token.content.strip():
            return True

    return False


def has_meaningful_list_suffix(suffix: str) -> bool:
    rendered_suffix = html.unescape(normalize_markdown_escapes(suffix))
    return any(character.isalnum() for character in rendered_suffix)


def collect_list_item_text(lines: list[str], index: int, item: str) -> str:
    item_parts = [item]
    item_indent = indentation_columns(lines[index])
    for continuation_line in lines[index + 1 :]:
        stripped_continuation = continuation_line.strip()
        if not stripped_continuation:
            break

        continuation_indent = indentation_columns(continuation_line)
        if continuation_indent <= item_indent:
            break

        if NESTED_LIST_ITEM_PATTERN.match(continuation_line):
            break

        item_parts.append(stripped_continuation)

    return " ".join(item_parts)


def has_indented_list_continuation(lines: list[str], index: int) -> bool:
    item_indent = indentation_columns(lines[index])
    for continuation_line in lines[index + 1 :]:
        if not continuation_line.strip():
            continue

        continuation_indent = indentation_columns(continuation_line)
        if continuation_indent <= item_indent:
            return False

        return True

    return False


def find_list_label_closing_marker(markdown: str, start: int = 0) -> int | None:
    cursor = start
    while cursor < len(markdown):
        if markdown[cursor] == "`" and not has_odd_backslash_escape(markdown, cursor):
            delimiter_length = 1
            while (
                cursor + delimiter_length < len(markdown)
                and markdown[cursor + delimiter_length] == "`"
            ):
                delimiter_length += 1

            delimiter = "`" * delimiter_length
            closing_delimiter_index = find_closing_inline_code_delimiter(
                markdown, delimiter, cursor + delimiter_length
            )
            if closing_delimiter_index != -1:
                cursor = closing_delimiter_index + delimiter_length
                continue

        if markdown.startswith(STRONG_MARKER, cursor) and not has_odd_backslash_escape(
            markdown, cursor
        ):
            remaining_text = markdown[cursor + len(STRONG_MARKER) :].lstrip()
            if has_plausible_list_label_suffix(remaining_text):
                return cursor
            cursor += len(STRONG_MARKER)
            continue

        cursor += 1

    return None


def has_plausible_list_label_suffix(suffix: str) -> bool:
    if not suffix:
        return True
    return suffix[0] in ":;-.,()"


def has_javascript_scheme(value: str) -> bool:
    return any(pattern.search(value) for pattern in ACTIVE_CONTENT_PATTERNS)


def contains_active_html(markup: str) -> bool:
    parser = ActiveContentHTMLParser()
    parser.feed(markup)
    parser.close()
    return parser.has_active_content


def contains_active_markdown_link(markdown: str) -> bool:
    matches = (
        *MARKDOWN_LINK_DESTINATION_PATTERN.finditer(markdown),
        *MARKDOWN_REFERENCE_DESTINATION_PATTERN.finditer(markdown),
    )
    for match in matches:
        destination = match.group("destination")
        if destination.startswith("<") and destination.endswith(">"):
            destination = destination[1:-1]
        if has_javascript_scheme(html.unescape(destination)):
            return True

    return False


def get_markdown_section_body(markdown: str, section_heading: str) -> str:
    searchable_markdown = strip_markdown_code(markdown)
    section_pattern = re.compile(
        rf"^{re.escape(section_heading)}\s*$",
        re.MULTILINE,
    )
    section_match = section_pattern.search(searchable_markdown)
    if not section_match:
        return ""

    section_body_start = section_match.end()
    next_section = SECTION_HEADING_PATTERN.search(
        searchable_markdown[section_body_start:]
    )
    return (
        searchable_markdown[
            section_body_start : section_body_start + next_section.start()
        ]
        if next_section
        else searchable_markdown[section_body_start:]
    )


def remove_source_attribution_section(markdown: str) -> str:
    lines = markdown.splitlines(keepends=True)
    retained_lines: list[str] = []
    fence: str | None = None
    skipping_section = False
    removed_section = False

    for line in lines:
        if fence is not None:
            if is_fence_closer(line, fence):
                fence = None
            if not skipping_section:
                retained_lines.append(line)
            continue

        if fence_opener := parse_fence_opener(line):
            fence = fence_opener
            if not skipping_section:
                retained_lines.append(line)
            continue

        if SOURCE_ATTRIBUTION_SECTION_PATTERN.match(line):
            skipping_section = True
            removed_section = True
            continue

        if skipping_section and re.match(r"^##\s+", line):
            skipping_section = False

        if not skipping_section:
            retained_lines.append(line)

    return "".join(retained_lines).rstrip() if removed_section else markdown


def normalize_cve_id(cve_id: str) -> str:
    return cve_id.upper()


def find_report_cve_ids(markdown: str) -> set[str]:
    return {
        normalize_cve_id(match.group(0)) for match in CVE_ID_PATTERN.finditer(markdown)
    }


def missing_expected_cve_ids(
    markdown: str, expected_cves: Iterable[str] | None
) -> list[str]:
    if expected_cves is None:
        return []

    expected = {
        normalize_cve_id(cve.strip())
        for cve in expected_cves
        if CVE_ID_PATTERN.fullmatch(cve.strip())
    }
    if not expected:
        return []

    finding_cves: set[str] = set()
    for finding in report_findings(markdown).rows:
        fields = finding.fields()
        # Historical artifacts also accept the singular field. Fresh generation
        # still enforces its explicit plural identity before this check.
        identity = fields.get("CVE IDs", fields.get("CVE ID", ""))
        finding_cves.update(find_report_cve_ids(finding.heading + " " + identity))
    return sorted(expected - finding_cves)


def get_nonempty_paragraphs(markdown: str) -> list[str]:
    return [
        paragraph.strip()
        for paragraph in re.split(r"\n\s*\n", markdown.strip())
        if paragraph.strip() and not THEMATIC_BREAK_PATTERN.fullmatch(paragraph.strip())
    ]


def has_single_overlong_executive_summary(markdown: str) -> bool:
    summary_body = get_markdown_section_body(markdown, "## Executive Summary")
    if not summary_body.strip():
        return False

    paragraphs = get_nonempty_paragraphs(summary_body)
    if len(paragraphs) != 1:
        return False

    paragraph = paragraphs[0]
    sentence_count = len(SENTENCE_END_PATTERN.findall(paragraph))
    return len(paragraph) >= 500 or sentence_count >= 4


WHOLE_BOLD_LIST_ITEM_PATTERN = re.compile(
    r"^(?P<prefix>[ \t]*(?:[-+*]|\d+[.)])[ \t]+)\*\*(?P<body>[^*\n]+)\*\*(?P<trailing>[ \t]*)$"
)
BOLD_COLON_NO_SPACE_PATTERN = re.compile(
    r"^(?P<head>[ \t]*(?:[-+*]|\d+[.)])[ \t]+\*\*(?P<label>[^*\n]+):\*\*)(?P<rest>[^\s*:\n][^\n]*)$"
)
CANONICAL_FINDING_FIELDS = (
    "Description",
    "Impact",
    "Status",
    "Severity",
    "Exploitation Status",
    "Action",
    "CVE IDs",
    "CVE ID",
    "Reporting",
    "Affected Versions Status",
    "Affected Versions",
    "Exceptions",
    "Recommended Actions",
    "Vendor Links",
)
CANONICAL_FIELD_COLON_INSIDE_PATTERN = re.compile(
    r"^(?P<prefix>-[ \t]+)\*\*(?P<name>"
    + "|".join(re.escape(name) for name in CANONICAL_FINDING_FIELDS)
    + r"):\*\*[ \t]*(?P<rest>[^\n]*)$"
)
BOLD_INNER_SPACE_LABEL_PATTERN = re.compile(
    r"^(?P<prefix>[ \t]*(?:[-+*]|\d+[.)])[ \t]+)\*\*(?P<label>[^*\n]+)\*\*"
    r"(?P<sep>:[ \t]+|[ \t]+[—–-][ \t]+)(?P<rest>[^\n]+)$"
)
ANY_LIST_MARKER_PATTERN = re.compile(r"^[ \t]*(?:[-+*]|\d+[.)])[ \t]+")


def _split_bold_label_description(body: str) -> tuple[str, str, str] | None:
    """Split an unambiguous 'Label: Description' or 'Label — Description' span outside links and inline code."""
    in_code = False
    bracket_depth = 0
    dash_split: tuple[str, str, str] | None = None
    for index, character in enumerate(body):
        if character == "`" and not has_odd_backslash_escape(body, index):
            in_code = not in_code
            continue
        if in_code:
            continue
        if character == "[":
            bracket_depth += 1
        elif character == "]" and bracket_depth > 0:
            bracket_depth -= 1
        elif (
            character == ":"
            and bracket_depth == 0
            and index + 1 < len(body)
            and body[index + 1] in (" ", "\t")
        ):
            label = body[:index].strip()
            description = body[index + 1 :].strip()
            if (
                label
                and description
                and has_meaningful_list_suffix(label)
                and has_meaningful_list_suffix(description)
            ):
                return label, ": ", description
            return None
        elif (
            dash_split is None
            and bracket_depth == 0
            and character in ("—", "–")
            and index > 0
            and index + 1 < len(body)
            and body[index - 1] in (" ", "\t")
            and body[index + 1] in (" ", "\t")
        ):
            label = body[:index].strip()
            description = body[index + 1 :].strip()
            if (
                label
                and description
                and has_meaningful_list_suffix(label)
                and has_meaningful_list_suffix(description)
            ):
                dash_split = (label, f" {character} ", description)
    return dash_split


def _next_nonblank_index(lines: list[str], start: int) -> int | None:
    for index in range(start, len(lines)):
        if lines[index].strip():
            return index
    return None


def _split_line_ending(line: str) -> tuple[str, str]:
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    if line.endswith("\r"):
        return line[:-1], "\r"
    return line, ""


def normalize_bold_list_items(markdown: str) -> str:
    """Repair only unambiguous bold list formatting slips without inventing content.

    Repaired shapes (outside fenced code blocks):
    - Whole-line bold ``- **Label: Description**`` (with no nested continuation)
      -> ``- **Label**: Description``
    - Missing space after ``:**`` in ``- **Label:**Description``
      -> ``- **Label:** Description``
    - Slightly under-indented nested list directly under a closed bold-only
      parent label (for example 2 spaces under ``1. **Label:**`` or 1 space
      under ``- **Label:**``) -> indented to the parent marker's content column.

    Truly empty, punctuation-only, or unclosed bold labels are left unchanged so
    validation continues to reject them.
    """
    lines = markdown.splitlines(keepends=True)
    if not lines:
        return markdown

    fence: str | None = None
    index = 0
    while index < len(lines):
        line_content, ending = _split_line_ending(lines[index])
        if fence is not None:
            if is_fence_closer(lines[index], fence, max_indent=12):
                fence = None
            index += 1
            continue

        if opener := parse_fence_opener(lines[index], max_indent=12):
            fence = opener
            index += 1
            continue

        canonical_field_match = CANONICAL_FIELD_COLON_INSIDE_PATTERN.match(line_content)
        if canonical_field_match:
            rest = canonical_field_match["rest"].strip()
            if rest:
                lines[index] = (
                    f"{canonical_field_match['prefix']}"
                    f"**{canonical_field_match['name']}**: {rest}{ending}"
                )
                index += 1
                continue

        inner_space_match = BOLD_INNER_SPACE_LABEL_PATTERN.match(line_content)
        if inner_space_match:
            raw_label = inner_space_match["label"]
            trimmed_label = raw_label.strip()
            rest = inner_space_match["rest"].strip()
            if (
                raw_label != trimmed_label
                and trimmed_label
                and has_meaningful_list_suffix(trimmed_label)
                and has_meaningful_list_suffix(rest)
            ):
                lines[index] = (
                    f"{inner_space_match['prefix']}**{trimmed_label}**"
                    f"{inner_space_match['sep']}{inner_space_match['rest']}{ending}"
                )
                index += 1
                continue

        no_space_match = BOLD_COLON_NO_SPACE_PATTERN.match(line_content)
        if (
            no_space_match
            and "`" not in no_space_match["label"]
            and has_meaningful_list_suffix(no_space_match["label"])
            and has_meaningful_list_suffix(no_space_match["rest"])
        ):
            lines[index] = f"{no_space_match['head']} {no_space_match['rest']}{ending}"
            index += 1
            continue

        whole_match = WHOLE_BOLD_LIST_ITEM_PATTERN.match(line_content)
        if whole_match:
            parent_indent = indentation_columns(line_content)
            next_idx = _next_nonblank_index(lines, index + 1)
            has_more_indented_follower = (
                next_idx is not None
                and indentation_columns(lines[next_idx]) > parent_indent
            )
            if not has_more_indented_follower:
                split = _split_bold_label_description(whole_match["body"])
                if split is not None:
                    label, separator, description = split
                    lines[index] = (
                        f"{whole_match['prefix']}**{label}**{separator}{description}{ending}"
                    )
                    index += 1
                    continue

        marker_match = ANY_LIST_MARKER_PATTERN.match(line_content)
        if marker_match:
            parent_indent = indentation_columns(line_content)
            content_indent = visual_columns(line_content[: marker_match.end()])
            next_idx = _next_nonblank_index(lines, index + 1)
            if next_idx is not None:
                next_content, _ = _split_line_ending(lines[next_idx])
                child_indent = indentation_columns(next_content)
                if (
                    NESTED_LIST_ITEM_PATTERN.match(next_content)
                    and parent_indent < child_indent < content_indent
                ):
                    detail = malformed_bold_list_detail(line_content.lstrip(" \t"))
                    if (
                        detail is not None
                        and detail.reason == "missing_bold_label_description"
                    ):
                        padding = " " * (content_indent - child_indent)
                        cursor = next_idx
                        nested_fence: str | None = None
                        while cursor < len(lines):
                            cur_content, cur_ending = _split_line_ending(lines[cursor])
                            if not cur_content.strip():
                                cursor += 1
                                continue
                            cur_indent = indentation_columns(cur_content)
                            if nested_fence is None and cur_indent < child_indent:
                                break
                            if nested_fence is not None:
                                if is_fence_closer(
                                    lines[cursor], nested_fence, max_indent=12
                                ):
                                    nested_fence = None
                            elif child_opener := parse_fence_opener(
                                lines[cursor], max_indent=12
                            ):
                                nested_fence = child_opener
                            lines[cursor] = f"{padding}{cur_content}{cur_ending}"
                            cursor += 1
        index += 1

    return "".join(lines)


class ReportPreparationError(ValueError):
    """A raw report failed policy before any normalization could erase it."""


def prepare_generated_report(markdown: str) -> str:
    """Apply the same policy and normalization order in production and evaluation."""
    if contains_virtual_event_tag(markdown):
        raise ReportPreparationError(
            "Report contains a blocked [Virtual Event] promotion."
        )
    return normalize_bold_list_items(
        split_overlong_executive_summary(remove_source_attribution_section(markdown))
    )


def split_overlong_executive_summary(markdown: str) -> str:
    """Split one overlong summary paragraph without changing its words."""
    if not has_single_overlong_executive_summary(markdown):
        return markdown

    section_pattern = re.compile(r"^## Executive Summary\s*$", re.MULTILINE)
    section_match = section_pattern.search(markdown)
    if not section_match:
        return markdown

    body_start = section_match.end()
    next_section = SECTION_HEADING_PATTERN.search(markdown, body_start)
    body_end = next_section.start() if next_section else len(markdown)
    summary_body = markdown[body_start:body_end]
    paragraphs = get_nonempty_paragraphs(summary_body)
    if len(paragraphs) != 1:
        return markdown

    paragraph = paragraphs[0]
    sentence_breaks = [
        match.end()
        for match in SENTENCE_END_PATTERN.finditer(paragraph)
        if match.end() < len(paragraph)
    ]
    if not sentence_breaks:
        return markdown

    split_at = min(sentence_breaks, key=lambda offset: abs(offset - len(paragraph) / 2))
    first_paragraph = paragraph[:split_at].rstrip()
    second_paragraph = paragraph[split_at:].lstrip()
    if not first_paragraph or not second_paragraph:
        return markdown

    paragraph_start = summary_body.find(paragraph)
    paragraph_end = paragraph_start + len(paragraph)
    normalized_body = (
        summary_body[:paragraph_start]
        + first_paragraph
        + "\n\n"
        + second_paragraph
        + summary_body[paragraph_end:]
    )
    return markdown[:body_start] + normalized_body + markdown[body_end:]


def get_top_level_list_items(markdown: str) -> list[str]:
    lines = markdown.splitlines()
    items: list[str] = []
    for token in MARKDOWN_PARSER.parse(markdown):
        if token.type != "list_item_open" or token.level != 1:
            continue
        if token.map:
            items.append(lines[token.map[0]].strip())
        else:
            items.append("")
    return items


def has_underpopulated_threat_actor_activities(markdown: str) -> bool:
    threat_actor_body = get_markdown_section_body(
        markdown, "## Threat Actor Activities"
    )
    threat_actor_items = get_top_level_list_items(threat_actor_body)
    if len(threat_actor_items) != 1:
        return False

    report_without_attribution = remove_source_attribution_section(markdown)
    report_without_section = report_without_attribution.replace(threat_actor_body, "")
    body_without_headings = "\n".join(
        line
        for line in report_without_section.splitlines()
        if not line.lstrip().startswith("#")
    )
    broader_activity_markers = THREAT_ACTIVITY_MARKER_PATTERN.findall(
        body_without_headings
    )
    return len(broader_activity_markers) >= 2


def validate_report_content(
    markdown: str,
    expected_cves: Iterable[str] | None = None,
    *,
    require_descriptive_titles: bool = False,
) -> List[ReportValidationIssue]:
    """Return validation issues that should block publishing."""
    issues: List[ReportValidationIssue] = []
    content = markdown.strip()

    if require_descriptive_titles:
        tokens = MARKDOWN_PARSER.parse(content)
        in_findings = False
        for index, token in enumerate(tokens[:-1]):
            if token.type != "heading_open" or token.level != 0:
                continue
            if token.tag in {"h1", "h2"}:
                in_findings = (
                    token.tag == "h2"
                    and inline_token_plain_text(tokens[index + 1])
                    == "Active Exploitation Details"
                )
            if not in_findings or token.tag != "h3":
                continue
            title = inline_token_plain_text(tokens[index + 1])
            name = re.sub(r"\bCVE-\d{4}-\d{4,}\b", "", title, flags=re.IGNORECASE)
            name = re.sub(r"\b(?:and|or|cves?)\b", "", name, flags=re.IGNORECASE)
            if not any(character.isalpha() for character in name):
                issues.append(
                    ReportValidationIssue(
                        code="missing_descriptive_finding_title",
                        message="Finding heading must name the vulnerability, not only its CVE IDs.",
                    )
                )

    if not content:
        return [
            ReportValidationIssue(
                code="empty_report",
                message="Report is empty.",
            )
        ]

    if contains_virtual_event_tag(content):
        issues.append(
            ReportValidationIssue(
                code="virtual_event_promotion",
                message="Report contains a blocked [Virtual Event] promotion.",
            )
        )

    active_content = strip_markdown_code(content)
    html_active_content = preserve_markdown_escaped_html(active_content)
    rendered_like_content = normalize_markdown_escapes(active_content)
    normalized_report_content = content.casefold()
    normalized_content = html_active_content.casefold()
    for marker in ERROR_MARKERS:
        if marker.casefold() in normalized_report_content:
            issues.append(
                ReportValidationIssue(
                    code="error_marker",
                    message=f"Report contains blocked error marker: {marker}",
                )
            )

    for marker in ACTIVE_CONTENT_MARKERS:
        if marker.casefold() in normalized_content:
            issues.append(
                ReportValidationIssue(
                    code="active_content",
                    message=f"Report contains blocked active content marker: {marker}",
                )
            )

    if contains_active_html(html_active_content):
        issues.append(
            ReportValidationIssue(
                code="active_content",
                message="Report contains blocked active HTML event handler.",
            )
        )

    has_active_markdown_link = contains_active_markdown_link(rendered_like_content)
    for pattern in ACTIVE_CONTENT_PATTERNS:
        if pattern.search(active_content) or pattern.search(rendered_like_content):
            issues.append(
                ReportValidationIssue(
                    code="active_content",
                    message="Report contains blocked JavaScript URL.",
                )
            )

    if has_active_markdown_link:
        issues.append(
            ReportValidationIssue(
                code="active_content",
                message="Report contains blocked JavaScript URL.",
            )
        )

    if markdown_detail := malformed_bold_list_detail(markdown):
        issues.append(
            ReportValidationIssue(
                code="malformed_markdown",
                markdown_reason=markdown_detail.reason,
                markdown_line=markdown_detail.line,
                markdown_excerpt=markdown_detail.excerpt,
                message=(
                    "Report contains a malformed bold list item without a "
                    "description."
                ),
            )
        )

    if has_single_overlong_executive_summary(content):
        issues.append(
            ReportValidationIssue(
                code="executive_summary_readability",
                message=(
                    "Executive Summary is a long single paragraph; split it "
                    "into shorter executive-readable paragraphs."
                ),
            )
        )

    if has_underpopulated_threat_actor_activities(content):
        issues.append(
            ReportValidationIssue(
                code="underpopulated_threat_actor_activities",
                message=(
                    "Threat Actor Activities has only one item even though the "
                    "report contains broader actor or campaign activity."
                ),
            )
        )

    missing_cves = missing_expected_cve_ids(content, expected_cves)
    if missing_cves:
        issues.append(
            ReportValidationIssue(
                code="missing_expected_cves",
                message=(
                    "Report is missing expected CVE IDs from source metadata: "
                    + ", ".join(missing_cves)
                ),
            )
        )

    if remove_source_attribution_section(content) != content:
        issues.append(
            ReportValidationIssue(
                code="removed_source_attribution",
                message="Report contains the removed Source Attribution section.",
            )
        )

    required_section_counts, noncanonical_sections = inspect_required_section_headings(
        content
    )
    for section in REQUIRED_SECTIONS:
        if required_section_counts[section] == 0:
            issues.append(
                ReportValidationIssue(
                    code="missing_section",
                    message=f"Report is missing required section: {section}",
                )
            )
        elif required_section_counts[section] > 1:
            issues.append(
                ReportValidationIssue(
                    code="duplicate_section",
                    message=f"Report repeats required section: {section}",
                )
            )
        if section in noncanonical_sections:
            issues.append(
                ReportValidationIssue(
                    code="noncanonical_section_heading",
                    message=(
                        "Report formats a required section heading; use the literal "
                        f"heading: {section}"
                    ),
                )
            )

    return issues


def inspect_required_section_headings(
    markdown: str,
) -> tuple[dict[str, int], set[str]]:
    """Count required headings and identify noncanonical Markdown spellings."""
    counts = {section: 0 for section in REQUIRED_SECTIONS}
    required_identities = {
        (
            len(section) - len(section.lstrip("#")),
            normalize_heading_identity(section.lstrip("# ")),
        ): section
        for section in REQUIRED_SECTIONS
    }
    noncanonical_sections: set[str] = set()
    lines = markdown.splitlines()
    tokens = MARKDOWN_PARSER.parse(markdown)

    for index, token in enumerate(tokens[:-1]):
        if token.type != "heading_open" or not token.tag.startswith("h"):
            continue

        inline_token = tokens[index + 1]
        if inline_token.type != "inline":
            continue

        heading_text = " ".join(inline_token_plain_text(inline_token).split())
        heading = required_identities.get(
            (int(token.tag[1:]), normalize_heading_identity(heading_text))
        )
        if heading is not None:
            counts[heading] += 1
            source_line = lines[token.map[0]].rstrip() if token.map else ""
            if source_line != heading:
                noncanonical_sections.add(heading)

    return counts, noncanonical_sections


def inline_token_plain_text(token) -> str:
    """Return the reader-visible text from a parsed Markdown inline token."""
    output: list[str] = []

    for child in token.children or []:
        if child.children:
            output.append(inline_token_plain_text(child))
        elif child.type in {"text", "code_inline"}:
            output.append(child.content)
        elif child.type in {"softbreak", "hardbreak"}:
            output.append(" ")

    return "".join(output)


def markdown_references(markdown: str) -> dict[str, Any]:
    """Resolve CommonMark reference definitions without retaining source text."""
    if "[" not in markdown:
        return {}
    environment: dict[str, Any] = {}
    MARKDOWN_PARSER.parse(markdown, environment)
    return environment.get("references", {})


def markdown_plain_text(
    markdown: str, *, inline: bool = False, references: dict[str, Any] | None = None
) -> str:
    """Reader-visible identities with field boundaries and reference context."""
    # A fresh map prevents a body parse from mutating another field's context.
    environment = {"references": dict(references or {})}
    tokens = (
        MARKDOWN_PARSER.parseInline(markdown, environment)
        if inline
        else MARKDOWN_PARSER.parse(markdown, environment)
    )
    blocks = []
    for token in tokens:
        if token.type == "inline":
            blocks.append(inline_token_plain_text(token))
        elif token.type in {"fence", "code_block"}:
            blocks.append(token.content)
    return "\n\n".join(blocks)


def format_report_validation_issues(
    issues: Iterable[ReportValidationIssue],
) -> str:
    """Format validation issues for logs and CLI output."""
    return "\n".join(f"- {issue.code}: {issue.message}" for issue in issues)
