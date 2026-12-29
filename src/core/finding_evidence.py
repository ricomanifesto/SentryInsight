"""Conservative, source-bound exploitation and finding detail publication checks.

Relevance is not confirmation. Ambiguous subject attribution fails closed; a
model may not discard negative evidence by selecting only a positive excerpt.
This is a bounded recognition grammar, not a general English parser.
Unrecognized constructions remain unknown and can block publication; genuine
source confirmations are not guaranteed to be recognized in every phrasing.
"""

from dataclasses import dataclass, replace
import copy
from functools import cached_property, lru_cache
import ipaddress
import re
from typing import TYPE_CHECKING, Any, Literal, Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit

from ..services.source_tables import SourceTable, source_tables

from .derivations import derivation_scope, memoized
from .cve import CVE_ID_PATTERN, extract_complete_cve_ids, extract_cve_ids

# Explicit aliases retain the original import paths for consumers.
from .evidence_diagnostics import (
    DETAIL_FIELDS,
    EvidenceError,
    _identify,
    grounding_failure_diagnostic as grounding_failure_diagnostic,
)
from .exploitation_statements import (
    ADJUNCT_INTRODUCERS as ADJUNCT_INTRODUCERS,
    CLAUSE_BOUNDARY as CLAUSE_BOUNDARY,
    CONFIRMED as CONFIRMED,
    CORRELATIVE_START as CORRELATIVE_START,
    EPISTEMIC as EPISTEMIC,
    EXPLOIT as EXPLOIT,
    ExploitationStatement as ExploitationStatement,
    FINITE_PREDICATE_HEADS as FINITE_PREDICATE_HEADS,
    MODAL as MODAL,
    NEGATIVE,
    NOMINAL_ADJUNCT as NOMINAL_ADJUNCT,
    PARTICIPIAL_PREDICATE_HEADS as PARTICIPIAL_PREDICATE_HEADS,
    PREDICATE_ADVERBS as PREDICATE_ADVERBS,
    PREDICATE_HEADS as PREDICATE_HEADS,
    PREDICATE_MODIFIERS as PREDICATE_MODIFIERS,
    QUANTITY as QUANTITY,
    TIME_UNIT as TIME_UNIT,
    UNCERTAIN as UNCERTAIN,
    UNCERTAIN_ADVERBS as UNCERTAIN_ADVERBS,
    WEEKDAY as WEEKDAY,
    _MARKDOWN_PARSER,
    _positive_claim,
    _rendered_statements,
    _sentences,
    _statements,
)
from .finding_sanitization import (
    ARTIFACT_FIELD_LINE as ARTIFACT_FIELD_LINE,
    COMPLETE_CVE_RE as COMPLETE_CVE_RE,
    CVE_IDS_FIELD_LINE as CVE_IDS_FIELD_LINE,
    CVE_PLACEHOLDERS as CVE_PLACEHOLDERS,
    EMPTY_DETAIL_FIELD as EMPTY_DETAIL_FIELD,
    PARTIAL_CVE_RE as PARTIAL_CVE_RE,
    SEVERITY_WITH_NOTE_RE as SEVERITY_WITH_NOTE_RE,
    UNICODE_DASH_RE as UNICODE_DASH_RE,
    VENDOR_LINKS_FIELD as VENDOR_LINKS_FIELD,
    disambiguate_duplicate_finding_slugs as disambiguate_duplicate_finding_slugs,
    sanitize_empty_finding_fields as sanitize_empty_finding_fields,
    sanitize_finding_artifact_fields as sanitize_finding_artifact_fields,
    sanitize_vendor_links as sanitize_vendor_links,
    validate_vendor_links as validate_vendor_links,
)
from .version_grammar import (
    CUMULATIVE_UPDATE_CUE,
    DETAIL_CUES,
    VERSION_AFFECTED_CLAUSE as VERSION_AFFECTED_CLAUSE,
    VERSION_AUDIENCE as VERSION_AUDIENCE,
    VERSION_AUDIENCE_ASSERTION as VERSION_AUDIENCE_ASSERTION,
    VERSION_AUDIENCE_QUALIFIER as VERSION_AUDIENCE_QUALIFIER,
    VERSION_AUTHORITY_AFFECTED_CLAUSE as VERSION_AUTHORITY_AFFECTED_CLAUSE,
    VERSION_DESCRIPTIVE_STATE as VERSION_DESCRIPTIVE_STATE,
    VERSION_DIRECT_AFFECTED_CLAUSE as VERSION_DIRECT_AFFECTED_CLAUSE,
    VERSION_FINITE_PREDICATE as VERSION_FINITE_PREDICATE,
    VERSION_FIXED_INFORMATION_CLAUSE as VERSION_FIXED_INFORMATION_CLAUSE,
    VERSION_GROUP_INTRODUCTION as VERSION_GROUP_INTRODUCTION,
    VERSION_INFORMATION_CLAUSE as VERSION_INFORMATION_CLAUSE,
    VERSION_LIST_CUE as VERSION_LIST_CUE,
    VERSION_RANGE_QUALIFIER,
    VERSION_RECOMMENDATION_CLAUSE as VERSION_RECOMMENDATION_CLAUSE,
    VERSION_STATE as VERSION_STATE,
    VERSION_TRAILING_PREDICATE as VERSION_TRAILING_PREDICATE,
    VersionClause as VersionClause,
    VersionListCue as VersionListCue,
    _complete_version_predicate,
    _cumulative_version_list,
    _opens_with_release_group,
    _plain,
    _supported_version_text,
    _version_clauses,
    _version_constraints,
    _version_entries,
    _version_list_cue,
    _version_source_text,
    _whole_release_group_in,
)
from .version_state import ABSENT, STATE_FIELD, VersionEvidenceStatus
from .report_findings import FIELD, FindingRow, report_findings
from .reporting import (
    ReportingGroundingError,
    ReportingSource,
    normalize_reporting_url,
    reporting_fragment,
    reporting_key,
)

if TYPE_CHECKING:
    from .exploitation_signals import ExploitationSignalsSnapshot


def _detail_roles(text: str, context: str = "") -> tuple[str, ...]:
    version_cue = _version_list_cue(text)
    return tuple(
        name
        for name, cue in DETAIL_CUES.items()
        if (
            bool(version_cue and version_cue.kind == "explicit")
            or _cumulative_version_list(text, context)
            if name == "Affected Versions"
            else re.search(cue, text, re.I)
        )
    )


def _heading_detail_roles(text: str) -> tuple[str, ...]:
    label = re.sub(r"^\d+[.)]\s*", "", text).strip(" :").casefold()
    return tuple(name for name in DETAIL_CUES if name.casefold() == label)


@dataclass(frozen=True)
class ExploitationAssessment:
    status: str
    negative: tuple[str, ...] = ()
    positive: tuple[str, ...] = ()
    conflicting: bool = False


def _value(source: Any, field: str, default=""):
    return (
        source.get(field, default)
        if isinstance(source, dict)
        else getattr(source, field, default)
    )


def _scoped_sentences(source: Any, cves: Sequence[str]) -> list[tuple[str, bool]]:
    evidence = source_evidence(str(_value(source, "content")))
    source_cves = evidence.cve_set
    wanted = set(cves)
    result = []
    # A source naming none of the wanted CVEs cannot contribute: every sentence
    # either names a foreign CVE or relies on source_cves == wanted.
    if not source_cves & wanted:
        return result
    for sentence, mentioned in evidence.sentences:
        # A sentence about two vulnerabilities is ambiguous, even if one matches.
        if mentioned and (not mentioned <= wanted or not mentioned & wanted):
            continue
        direct = bool(mentioned and mentioned <= wanted)
        if direct or (not mentioned and wanted and source_cves == wanted):
            result.append((sentence, direct))
    return result


@dataclass(frozen=True)
class DetailSpan:
    """Keep source structure separate from factual body evidence."""

    text: str
    role: Literal["heading", "body", "boundary"]
    fields: tuple[str, ...] = ()
    source_block: str = ""
    version_context: str = ""
    explicit_version_scope: bool = False


def _recommendation_text(text: str) -> str:
    text = _plain(text)
    # A terminal sentence period is optional in the report field. Question
    # marks, exclamations and ellipses remain part of the source statement.
    return text[:-1] if text.endswith(".") and not text.endswith("..") else text


def _validate_recommendation_statements(
    value: str, spans: Sequence[DetailSpan]
) -> None:
    """Match complete source statements before interpreting field delimiters.

    Original source paragraphs/list items own their internal punctuation and
    audience qualifiers; sentence splitting cannot trim those boundaries.
    Source statements own their internal semicolons. Longest matching statements
    are consumed first, so a delimiter inside a statement is never mistaken for
    the delimiter between two report entries.
    """
    required = {
        _recommendation_text(span.source_block or span.text)
        for span in spans
        if span.role == "body" and "Recommended Actions" in span.fields
    }
    candidates = sorted(required, key=len, reverse=True)
    normalized_value = _plain(value)
    remaining = normalized_value
    while remaining:
        for statement in candidates:
            if not remaining.startswith(statement):
                continue
            delimiter = re.match(r"\.?(?:\s*;\s*|$)", remaining[len(statement) :])
            if delimiter:
                remaining = remaining[len(statement) + delimiter.end() :]
                break
        else:
            raise EvidenceError(
                "Recommended Actions must preserve complete source-supported statements with their semantic role",
                code="recommendation_not_grounded",
                field="Recommended Actions",
                expected=True,
                observed=False,
            )
    # A longer copied statement can also contain a complete shorter statement
    # from another source; do not require duplicated clauses in that case.
    if any(
        not re.search(
            rf"(?:^|;\s*){re.escape(statement)}\.?(?=\s*;|$)", normalized_value
        )
        for statement in required
    ):
        raise EvidenceError(
            "Recommended Actions omits a complete source recommendation or prohibition",
            code="missing_source_recommendation",
            field="Recommended Actions",
            expected=True,
            observed=False,
        )


def _logical_source_blocks(content: str) -> list[str]:
    """Map physical lines to original paragraphs or outer list items."""
    return list(source_evidence(content).blocks)


@dataclass(frozen=True)
class DetailScope:
    """Keep selected evidence and unresolved ownership without losing position."""

    scoped: tuple[DetailSpan, ...]
    unaccounted: tuple[DetailSpan, ...]


# Evidence tables. One source body is derived once into rows whose columns do
# not depend on the CVE scope being asked about: logical blocks from a single
# CommonMark parse, sentences with the CVEs they name, and heading/body
# rows with their section owner, detail roles and version-list context. Every
# CVE scope is then a filter over the same rows, so the role grammar runs once
# per sentence instead of once per sentence per scope.


@dataclass(frozen=True)
class TableRowScope:
    """An explicit row identity, distinct from an absent enclosing owner."""

    table_line: int
    row: int
    product: str
    cves: frozenset[str]
    kind: Literal["cves", "separate", "opaque"]


def _table_row_scope(table: SourceTable, index: int) -> TableRowScope:
    headers = (
        tuple(cell.casefold().strip() for cell in table.rows[0]) if table.rows else ()
    )
    row = table.rows[index]
    product = row[0] if row else ""
    opaque = TableRowScope(table.start, index, product, frozenset(), "opaque")
    if table.opaque or headers != ("product", "flaw", "status") or len(row) != 3:
        return opaque
    product, identity, _ = row
    if not product.strip() or not identity.strip():
        return opaque
    complete = r"CVE-\d{4}-\d{4,}"
    leading = re.match(
        rf"^({complete}(?:\s*(?:,|and|/)\s*{complete})*)(?=$|[\s,;:(])", identity, re.I
    )
    if leading:
        if re.search(r"\bCVE", identity[leading.end() :], re.I):
            return opaque
        return TableRowScope(
            table.start, index, product, frozenset(extract_cve_ids(leading[1])), "cves"
        )
    if re.search(
        r"\b(?:CVE|same|above|below|previous|ditto|aforementioned|see)\b",
        identity,
        re.I,
    ):
        return opaque
    separate = re.fullmatch(
        r"(?:a |an )?(?:separate|different) (?:authentication|authorization) bypass(?: without an assigned identifier)?[.]?",
        identity,
        re.I,
    )
    # These are explicit flaw descriptions in a designated identity cell, not
    # a blank/continued row. Unknown or referential wording stays opaque.
    described = re.fullmatch(
        r"(?:authentication|authorization) bypass (?:without an assigned identifier|(?:through|via) (?:the )?[a-z_][a-z0-9_]* header)[.]?",
        identity,
        re.I,
    )
    if separate or described:
        return TableRowScope(table.start, index, product, frozenset(), "separate")
    return opaque


@dataclass(frozen=True)
class SpanRow:
    """A heading or body sentence with every scope-independent column.

    ``owner`` holds the CVEs of the enclosing heading section. ``block_cves``
    are named anywhere in the paragraph or list item owning a body row.
    ``foreign_assertion`` holds the CVEs of a complete ``CVE affects product
    vN`` block, computed only for unowned rows that name a CVE. ``role_error``
    records a grammar rejection of this row; no later rows are derived.
    """

    span: DetailSpan
    owner: frozenset[str]
    cves: frozenset[str] = frozenset()
    block_cves: frozenset[str] = frozenset()
    foreign_assertion: frozenset[str] | None = None
    role_error: EvidenceError | None = None
    table_scope: TableRowScope | None = None


class SourceEvidence:
    """Evidence table of one source body; each column is derived at most once."""

    def __init__(self, content: str, *, decode_tables: bool = True):
        self.content = content
        self.decode_tables = decode_tables

    @cached_property
    def tables(self) -> tuple[SourceTable, ...]:
        return source_tables(self.content) if self.decode_tables else ()

    @cached_property
    def cves(self) -> tuple[str, ...]:
        """CVEs the body names, in source order."""
        return tuple(extract_cve_ids(self.content))

    @cached_property
    def cve_set(self) -> frozenset[str]:
        return frozenset(self.cves)

    @cached_property
    def sentences(self) -> tuple[tuple[str, frozenset[str]], ...]:
        """Non-heading sentences of the whole body with the CVEs each names."""
        return tuple(
            (sentence, frozenset(extract_cve_ids(sentence)))
            for sentence in _sentences(self.content)
            if not sentence.startswith("#")
        )

    @cached_property
    def blocks(self) -> tuple[str, ...]:
        """The original paragraph or outer list item owning each physical line."""
        lines = self.content.splitlines()
        blocks = list(lines)
        item_depth = 0
        for token in _MARKDOWN_PARSER.parse(self.content):
            owns_block = False
            if token.type == "list_item_open":
                owns_block = item_depth == 0
                item_depth += 1
            elif token.type == "list_item_close":
                item_depth -= 1
            elif token.type in {"paragraph_open", "fence", "code_block"}:
                owns_block = item_depth == 0
            if owns_block and token.map:
                start, end = token.map
                block = "\n".join(lines[start:end]).strip()
                for index in range(start, end):
                    blocks[index] = block
        return tuple(blocks)

    @cached_property
    def joint_scopes(self) -> tuple[tuple[str, ...], ...]:
        """Multi-CVE scopes named together by one block or one of its sentences.

        Paragraph and list blocks own complete recommendations whose
        qualifications can span several sentences, so a block is a joint scope
        as well as each sentence in it.
        """
        joint: dict[tuple[str, ...], None] = {}
        table_lines = {
            index for table in self.tables for index in range(table.start, table.end)
        }
        blocks = dict.fromkeys(
            block for index, block in enumerate(self.blocks) if index not in table_lines
        )
        for block in blocks:
            for text in [block, *_sentences(block)]:
                cves = tuple(sorted(extract_cve_ids(text)))
                if len(cves) > 1:
                    joint[cves] = None
        for table in self.tables:
            for index in range(1, len(table.rows)):
                scope = _table_row_scope(table, index)
                if scope.kind == "cves" and len(scope.cves) > 1:
                    joint[tuple(sorted(scope.cves))] = None
        return tuple(joint)

    @cached_property
    def has_cve_sections(self) -> bool:
        return any(
            extract_cve_ids(match[2])
            for line in self.content.splitlines()
            if (match := re.match(r"^(#{1,6})\s+(.+)", line.strip()))
        )

    @cached_property
    def spans(self) -> tuple[SpanRow, ...]:
        """Heading and body-sentence rows in source order."""
        rows: list[SpanRow] = []
        sections: list[tuple[int, frozenset[str], tuple[str, ...]]] = []
        previous_block = None
        preceding: list[str] = []
        block_has_recommendation = False
        block_cves: frozenset[str] = frozenset()
        tables = {table.start: table for table in self.tables}
        skip_until = 0
        for line_index, (line, source_block) in enumerate(
            zip(self.content.splitlines(), self.blocks)
        ):
            if line_index < skip_until:
                continue
            if table := tables.get(line_index):
                owner = sections[-1][1] if sections else frozenset()
                rows.extend(self._table_spans(table, owner))
                skip_until = table.end
                previous_block = None
                preceding = []
                continue
            if source_block != previous_block:
                preceding = []
                previous_block = source_block
                block_has_recommendation = bool(
                    re.search(
                        DETAIL_CUES["Recommended Actions"],
                        " ".join(source_block.split()),
                        re.I,
                    )
                )
                block_cves = frozenset(extract_cve_ids(source_block))
            heading = re.match(r"^(#{1,6})\s+(.+)", line.strip())
            if heading:
                level = len(heading[1])
                while sections and sections[-1][0] >= level:
                    sections.pop()
                mentioned = frozenset(extract_cve_ids(heading[2]))
                inherited = sections[-1][1] if sections else frozenset()
                inherited_fields = sections[-1][2] if sections and not mentioned else ()
                fields = _heading_detail_roles(heading[2]) or inherited_fields
                sections.append((level, mentioned or inherited, fields))
                rows.append(SpanRow(DetailSpan(heading[2], "heading"), sections[-1][1]))
                continue
            owner = sections[-1][1] if sections else frozenset()
            body_line = re.sub(r"^\s*(?:[-+*]|\d+[.)])\s+", "", line)
            for sentence in _sentences(body_line):
                # Position matters: later advice cannot change an earlier row's
                # role, even when the same release name occurs more than once.
                preceding.append(sentence)
                # Only cumulative-update role classification consumes this
                # prefix. Retain the exact original prefix when needed,
                # including wrapped recommendations; ordinary sentences must
                # not each copy an ever growing paragraph. Keep the prefix for
                # every CVE-bearing span too: later attribution normalization
                # can expose a cumulative cue. Do not run that validating
                # normalization here, where an unrelated malformed attribution
                # is harmless until a scope selects it.
                needs_context = re.search(
                    CUMULATIVE_UPDATE_CUE, sentence, re.I
                ) or CVE_ID_PATTERN.search(sentence)
                version_context = " ".join(preceding) if needs_context else ""
                mentioned = frozenset(extract_cve_ids(sentence))
                try:
                    body_fields = _detail_roles(sentence, version_context) or (
                        sections[-1][2] if sections else ()
                    )
                except EvidenceError as error:
                    # Every scan of this body stops here, so later rows are
                    # never read; keep the rejection for the filter to raise.
                    span = DetailSpan(
                        sentence,
                        "body",
                        (),
                        source_block,
                        version_context,
                        bool(owner or mentioned),
                    )
                    # The table outlives this frame and any exception being
                    # handled by the caller; keep none of their frames alive.
                    error = error.with_traceback(None)
                    error.__context__ = error.__cause__ = None
                    rows.append(
                        SpanRow(span, owner, mentioned, block_cves, role_error=error)
                    )
                    return tuple(rows)
                # Recommendation cues can themselves cross a physical line break.
                if block_has_recommendation:
                    body_fields = tuple(
                        dict.fromkeys((*body_fields, "Recommended Actions"))
                    )
                span = DetailSpan(
                    sentence,
                    "body",
                    body_fields,
                    source_block,
                    version_context,
                    bool(owner or mentioned),
                )
                foreign = (
                    _foreign_version_assertion(span)
                    if mentioned and not owner
                    else None
                )
                rows.append(SpanRow(span, owner, mentioned, block_cves, foreign))
        return tuple(rows)

    def _table_spans(
        self, table: SourceTable, enclosing: frozenset[str]
    ) -> list[SpanRow]:
        rows = [SpanRow(BOUNDARY, frozenset())]
        recognized = not table.opaque and tuple(
            cell.casefold().strip() for cell in table.rows[0]
        ) == ("product", "flaw", "status")
        start = 1 if recognized else 0
        for index in range(start, len(table.rows)):
            scope = _table_row_scope(table, index)
            if enclosing and (
                scope.kind == "separate" or scope.cves and not scope.cves <= enclosing
            ):
                scope = TableRowScope(
                    scope.table_line, scope.row, scope.product, scope.cves, "opaque"
                )
            for cell in table.rows[index]:
                rows.append(SpanRow(BOUNDARY, frozenset()))
                # A decoded cell is parsed for its own paragraphs/lists only;
                # its text can never recursively declare another carrier.
                evidence = SourceEvidence(cell, decode_tables=False)
                foreign_cell = not evidence.cve_set <= scope.cves
                cell_scope = (
                    TableRowScope(
                        scope.table_line, scope.row, scope.product, scope.cves, "opaque"
                    )
                    if foreign_cell
                    else scope
                )
                for child in evidence.spans:
                    role_error = child.role_error
                    if foreign_cell and "Recommended Actions" in child.span.fields:
                        role_error = EvidenceError(
                            "ambiguous recommendation block CVE scope",
                            code="ambiguous_recommendation_scope",
                            field="Recommended Actions",
                        )
                    rows.append(
                        SpanRow(
                            replace(
                                child.span,
                                explicit_version_scope=cell_scope.kind == "cves",
                            ),
                            cell_scope.cves,
                            child.cves,
                            child.block_cves,
                            role_error=role_error,
                            table_scope=cell_scope,
                        )
                    )
            rows.append(SpanRow(BOUNDARY, frozenset()))
        return rows


@lru_cache(maxsize=256)
def source_evidence(content: str) -> SourceEvidence:
    """The evidence table of exact source content, shared by every scope and run."""
    return SourceEvidence(content)


def _foreign_version_assertion(span: DetailSpan) -> frozenset[str] | None:
    """CVEs of a whole block that only asserts ``CVE affects product vN``.

    A foreign mention or prefix cannot certify a whole paragraph's owner, so a
    span that is not its complete block, or says anything else, yields None.
    """
    if not span.source_block or _plain(span.source_block) != _plain(span.text):
        return None
    assertion = re.fullmatch(
        rf"(?P<cve>{CVE_ID_PATTERN.pattern}) (?:affects?|impacts?) "
        r"[a-z][a-z0-9_+/-]* v?\d+(?:[a-z0-9.*+-]*[a-z0-9*+-])?",
        span.text.strip().removesuffix("."),
        re.I,
    )
    return frozenset(extract_cve_ids(assertion["cve"])) if assertion else None


def _partition_detail_spans(source: Any, cves: Sequence[str]) -> DetailScope:
    """Retain scope selection plus evidence whose exclusion is not justified.

    Existing selected output stays compatible. Unaccounted evidence never
    supplies a new fact; it can only prevent certification of a version scope.
    Both views retain boundaries so excluded material cannot join a new list.
    """
    return _partition_content_spans(str(_value(source, "content")), tuple(cves))


BOUNDARY = DetailSpan("", "boundary")


@lru_cache(maxsize=8192)
def _partition_content_spans(content: str, cves: tuple[str, ...]) -> DetailScope:
    # A scope is a filter over the source's evidence rows: only ownership,
    # selection and the recommendation-scope check depend on the CVEs asked
    # about. Pure in (content, cves) and immutable, so one process-wide cache
    # serves every run. An EvidenceError is not cached and is raised again.
    evidence = source_evidence(content)
    wanted = set(cves)
    source_owned = bool(
        not evidence.has_cve_sections
        and not evidence.tables
        and evidence.cve_set
        and evidence.cve_set <= wanted
    )
    # Boundaries prevent version-list context crossing sources or excluded spans.
    boundary = BOUNDARY
    result = [boundary]
    unaccounted = [boundary]
    result_append = result.append
    unaccounted_append = unaccounted.append
    for row in evidence.spans:
        span, owner = row.span, row.owner
        if span.role == "boundary":
            result_append(boundary)
            unaccounted_append(boundary)
            continue
        if row.table_scope is not None:
            scope = row.table_scope
            if scope.kind == "opaque":
                if row.role_error is not None:
                    raise copy.copy(row.role_error)
                result_append(boundary)
                unaccounted_append(span)
                continue
            conflict = bool(row.cves and not row.cves <= scope.cves)
            selected = (
                scope.kind == "cves"
                and bool(wanted)
                and scope.cves <= wanted
                and not conflict
            )
            foreign = (
                bool(wanted)
                and scope.kind in {"cves", "separate"}
                and not scope.cves & wanted
                and not row.cves & wanted
            )
            if row.role_error is not None and not foreign:
                raise copy.copy(row.role_error)
            if (
                selected
                and "Recommended Actions" in span.fields
                and not row.block_cves <= wanted
            ):
                raise EvidenceError(
                    "ambiguous recommendation block CVE scope",
                    code="ambiguous_recommendation_scope",
                    field="Recommended Actions",
                )
            result_append(span if selected else boundary)
            unaccounted_append(span if not selected and not foreign else boundary)
            continue
        owned = not wanted or bool(
            owner and owner <= wanted or not owner and source_owned
        )
        if span.role == "heading":
            result_append(span if owned else boundary)
            unaccounted_append(
                span if not owned and (not owner or bool(owner & wanted)) else boundary
            )
            continue
        if row.role_error is not None:
            # The grammar rejected this sentence's roles; rows before it may
            # still reject the scope first, exactly as a sequential scan does.
            raise copy.copy(row.role_error)
        mentioned = row.cves
        selected = mentioned <= wanted if mentioned and wanted else owned
        if (
            selected
            and "Recommended Actions" in span.fields
            and wanted
            and not row.block_cves <= wanted
        ):
            raise EvidenceError(
                "ambiguous recommendation block CVE scope",
                code="ambiguous_recommendation_scope",
                field="Recommended Actions",
            )
        result_append(span if selected else boundary)
        conflicting_owner = bool(owner and mentioned and not mentioned <= owner)
        proven_foreign = (
            bool(owner and not owner & wanted and not conflicting_owner)
            if owner
            else bool(
                mentioned
                and not mentioned & wanted
                and row.foreign_assertion is not None
                and not row.foreign_assertion & wanted
            )
        )
        unaccounted_append(
            span
            if conflicting_owner or (not selected and not proven_foreign)
            else boundary
        )
    return DetailScope(tuple(result), tuple(unaccounted))


def _scoped_detail_spans(source: Any, cves: Sequence[str]) -> list[DetailSpan]:
    """Compatibility view of source-selected details, without new assertions."""
    return list(_partition_detail_spans(source, cves).scoped)


def _copy_detail_context(context: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy every mutable container; span values are strings and tuples."""
    copied = []
    for item in context:
        entry = {
            **item,
            "cves": list(item["cves"]),
            "exploitation": dict(item["exploitation"]),
        }
        if "spans" in item:
            entry["spans"] = [dict(span) for span in item["spans"]]
        copied.append(entry)
    return copied


def build_finding_detail_context(
    catalog: Mapping[str, ReportingSource],
    *,
    exploitation_signals: "ExploitationSignalsSnapshot | None" = None,
) -> list[dict[str, Any]]:
    """Detail context for a catalog; memoized per exact sources in catalog order."""
    if exploitation_signals is not None:
        return _derive_finding_detail_context(
            catalog, exploitation_signals=exploitation_signals
        )
    return memoized(
        "detail_context",
        tuple(catalog.items()),
        lambda: _derive_finding_detail_context(catalog),
        _copy_detail_context,
    )


def _derive_finding_detail_context(
    catalog: Mapping[str, ReportingSource],
    *,
    exploitation_signals: "ExploitationSignalsSnapshot | None" = None,
) -> list[dict[str, Any]]:
    """Show generation the same per-CVE detail scope used by publication.

    These are eligible source spans, not assertions that every mentioned
    release is affected. Keep headings and boundaries distinct from body text.
    Full articles remain in the prompt for narrative and negative evidence.
    """
    context = []
    assessments = {}
    scopes = {}
    for source in catalog.values():
        evidence = source_evidence(source.content)
        scopes.update(dict.fromkeys((cve,) for cve in evidence.cves))
        # Actual source ownership supplies joint scopes, not a powerset of all
        # article CVEs.
        scopes.update(dict.fromkeys(evidence.joint_scopes))
    # A cut-off ID still marks text as another flaw's, but it cannot be a finding.
    scopes = {
        cves: None
        for cves in scopes
        if len(extract_complete_cve_ids(" ".join(cves))) == len(cves)
    }
    for source in catalog.values():
        source_cves = source_evidence(source.content).cve_set
        relevant_scopes = [scope for scope in scopes if source_cves & set(scope)]
        # A joint finding also includes other sources naming any member, even
        # if those sources do not themselves introduce the combined scope.
        for cves in relevant_scopes or [()]:
            if cves not in assessments:
                assessments[cves] = assess_exploitation(
                    list(catalog.values()),
                    cves,
                    exploitation_signals=exploitation_signals,
                )
            assessment = assessments[cves]
            item: dict[str, Any] = {
                "source_key": source.key,
                "cves": list(cves),
                "exploitation": {
                    "status": assessment.status,
                    "conflicting": assessment.conflicting,
                },
            }
            try:
                spans = _scoped_detail_spans(source, cves)
            except EvidenceError:
                # An unrelated CVE must not block all analysis. If a finding
                # uses this scope, the unchanged publication check rejects it.
                item["scope_error"] = "ambiguous_detail_scope"
            else:
                rendered = []
                recommendation_blocks = set()
                for span in spans:
                    # Consecutive excluded sentences have the same boundary
                    # effect. Do not multiply them by every CVE in a recap.
                    if (
                        span.role == "boundary"
                        and rendered
                        and rendered[-1]["role"] == "boundary"
                    ):
                        continue
                    entry: dict[str, Any] = {
                        "text": span.text,
                        "role": span.role,
                        "fields": span.fields,
                    }
                    if (
                        "Recommended Actions" in span.fields
                        and span.source_block not in recommendation_blocks
                    ):
                        entry["source_block"] = span.source_block
                        recommendation_blocks.add(span.source_block)
                    rendered.append(entry)
                item["spans"] = rendered
            context.append(item)
    return context


def assess_exploitation(
    sources: Sequence[Any],
    cves: Sequence[str],
    *,
    exploitation_signals: "ExploitationSignalsSnapshot | None" = None,
) -> ExploitationAssessment:
    unique_cves = tuple(dict.fromkeys(cves))
    if len(unique_cves) > 1:
        assessments = [
            assess_exploitation(
                sources, [cve], exploitation_signals=exploitation_signals
            )
            for cve in unique_cves
        ]
        statuses = {item.status for item in assessments}
        return ExploitationAssessment(
            assessments[0].status if len(statuses) == 1 else "unknown",
            tuple(text for item in assessments for text in item.negative),
            tuple(text for item in assessments for text in item.positive),
            any(item.conflicting for item in assessments)
            or ("active" in statuses and "not_observed" in statuses),
        )
    positive, negative, potential = [], [], []
    for source in sources:
        for sentence, direct in _scoped_sentences(source, cves):
            for statement in _statements(sentence):
                attributed = bool(set(cves) & set(statement.cves))
                if direct and not attributed:
                    continue
                if statement.status == "not_observed":
                    negative.append(sentence)
                elif statement.status == "potential":
                    potential.append(sentence)
                elif attributed and statement.status == "active":
                    positive.append(sentence)
    conflict = bool(positive and negative)
    attested_signal = False
    if exploitation_signals is not None and len(unique_cves) == 1 and not negative:
        signal = exploitation_signals.signal_for_cve(unique_cves[0])
        if signal is not None and signal.attested_active_exploitation:
            attested_signal = True
    status = (
        "unknown"
        if conflict
        else (
            "not_observed"
            if negative
            else (
                "active"
                if (positive or attested_signal)
                else "potential" if potential else "unknown"
            )
        )
    )
    return ExploitationAssessment(status, tuple(negative), tuple(positive), conflict)


def collect_affected_version_constraints(
    detail_spans: Sequence[DetailSpan],
) -> tuple[list[str], list[str], bool]:
    """Collect complete source constraints using the publication grammar."""
    # Version lists are easy to lose even when one supported version remains.
    version_lines = []
    excluded_version_lines = []
    list_state: Literal["none", "pending", "active", "asserted"] = "none"
    known_version_list = False
    range_target: list[str] | None = None
    for span in detail_spans:
        if span.role == "boundary":
            list_state = "none"
            range_target = None
            continue
        line = _version_source_text(span.text) if span.role == "body" else span.text
        if not line and span.role == "body" and extract_cve_ids(span.text):
            continue
        if span.role != "body":
            list_state = "none"
            range_target = None
        cue = _version_list_cue(line)
        if cue and cue.requires_explicit_owner and not span.explicit_version_scope:
            raise EvidenceError(
                "version predicate lacks explicit subject ownership",
                code="unowned_version_evidence",
                field="Affected Versions",
            )
        if cue and cue.kind == "pending":
            list_state = "pending"
            range_target = None
            continue
        if list_state == "pending":
            release_row = bool(re.search(r"\d|\bRTM\b", line, re.I)) and all(
                clause.kind == "list" for _, clause in _version_clauses(line)
            )
            list_state = "active" if release_row else "none"
            known_version_list = known_version_list or release_row
        cumulative_list = not cue and _cumulative_version_list(
            line, span.version_context
        )
        if (
            not cue
            and re.search(CUMULATIVE_UPDATE_CUE, line, re.I)
            and not cumulative_list
            and not (
                list_state == "active"
                and all(clause.kind == "list" for _, clause in _version_clauses(line))
            )
        ):
            list_state = "none"
            range_target = None
            continue
        if cue or cumulative_list:
            known_version_list = True
            list_state = "active"
            if span.role == "heading":
                continue
            remainder = re.sub(
                r"^\s*(?:(?:are|is|include|includes)\b)?\s*[:=-]?\s*",
                "",
                line[cue.end :] if cue else line,
                flags=re.I,
            ).rstrip(". ")
            included, excluded = _version_constraints(
                remainder, explicit_owner=span.explicit_version_scope
            )
            if _complete_version_predicate(line):
                list_state = "asserted"
            excluded_version_lines.extend(excluded)
            version_lines.extend(
                entry for entry in included if re.search(r"\d|\bRTM\b", entry)
            )
            range_target = (
                excluded_version_lines
                if excluded and not included
                else version_lines if included and not excluded else None
            )
            continue
        if list_state == "asserted":
            # A finite assertion cannot lend an owner to a dangling fragment.
            # The scope validator retains every unconsumed follow-up instead.
            list_state = "none"
            range_target = None
            continue
        if list_state == "active":
            continuation = re.sub(r"^(?:and|or)\s+", "", line, flags=re.I)
            if VERSION_RANGE_QUALIFIER.match(continuation):
                if not range_target:
                    raise EvidenceError(
                        "ambiguous affected-version range continuation",
                        code="ambiguous_affected_version_range_continuation",
                        field="Affected Versions",
                    )
                range_target[-1] = (
                    range_target[-1].rstrip(". ") + " " + line.rstrip(". ")
                )
                continue
            if re.search(r"\d|\bRTM\b", line):
                included, excluded = _version_constraints(
                    line, explicit_owner=span.explicit_version_scope
                )
                # Advice/information can contain a product version before
                # its wrapped target. End the list at that typed clause.
                list_state = "active" if included or excluded else "none"
                version_lines.extend(included)
                excluded_version_lines.extend(excluded)
                range_target = (
                    excluded_version_lines
                    if excluded and not included
                    else version_lines if included and not excluded else None
                )
            else:
                list_state = "none"
                range_target = None
    return version_lines, excluded_version_lines, known_version_list


def _validate_finding(
    row: FindingRow,
    catalog: Mapping[str, ReportingSource],
    nonconfirmed: list[tuple[str, list[str]]],
    *,
    exploitation_signals: "ExploitationSignalsSnapshot | None" = None,
) -> None:
    title = row.title
    body = row.body
    pairs = row.pairs
    fields = dict(pairs)
    if len(pairs) != len(fields):
        raise EvidenceError(
            f"{title}: duplicate finding field",
            code="duplicate_finding_field",
            expected=len(fields),
            observed=len(pairs),
        )
    keys = [key.strip() for key in fields.get("Reporting", "").split(",")]
    if not keys or any(key not in catalog for key in keys):
        raise EvidenceError(
            f"{title}: missing retained source evidence",
            code="missing_retained_source_evidence",
            field="Reporting",
            expected=True,
            observed=False,
        )
    sources = [catalog[key] for key in keys]
    if any(not source.content.strip() for source in sources):
        raise EvidenceError(
            f"{title}: missing retained source content",
            code="missing_retained_source_content",
            field="Reporting",
            expected=True,
            observed=False,
        )
    cves = extract_cve_ids(fields.get("CVE IDs", "") + " " + title)
    # Assess every supplied source naming this CVE, even when the model
    # omits that source from its chosen citations.
    relevant = list(sources)
    relevant.extend(
        source
        for source in catalog.values()
        if source not in relevant and set(cves) & set(extract_cve_ids(source.content))
    )
    assessment = assess_exploitation(
        relevant, cves, exploitation_signals=exploitation_signals
    )
    status = fields.get("Exploitation Status", "")
    allowed = {assessment.status}
    if assessment.status == "active":
        allowed.add("observed")
    if status not in allowed:
        raise EvidenceError(
            f"{title}: unsupported exploitation status {status!r}; source evidence is {assessment.status}",
            code="unsupported_exploitation_status",
            field="Exploitation Status",
            expected=assessment.status,
            observed=status or "missing",
        )
    # Check narrative separately; changing only the badge cannot pass.
    narrative = FIELD.sub(
        lambda match: (
            ""
            if match.group(1) in {"Reporting", "CVE IDs", "Exploitation Status"}
            else match.group(2)
        ),
        body,
    )
    if status not in {"active", "observed"}:
        nonconfirmed.append((title, cves))
        if _positive_claim(title + "\n\n" + narrative):
            raise EvidenceError(
                f"{title}: unsupported exploitation claim in prose",
                code="unsupported_finding_exploitation_claim",
                field="prose",
                expected=False,
                observed=True,
            )
    if assessment.negative and not NEGATIVE.search(narrative):
        raise EvidenceError(
            f"{title}: prose omits negative exploitation evidence",
            code="missing_negative_exploitation_evidence",
            field="prose",
            expected=True,
            observed=False,
        )
    if assessment.conflicting and not re.search(r"\bconflict\w*\b", narrative, re.I):
        raise EvidenceError(
            f"{title}: prose must disclose conflicting exploitation evidence",
            code="missing_conflicting_exploitation_evidence",
            field="prose",
            expected=True,
            observed=False,
        )
    if (
        fields.get("Action") in {"patch", "mitigate"}
        and fields.get("Recommended Actions") == ABSENT
    ):
        raise EvidenceError(
            f"{title}: action badge omits a supported recommendation",
            code="action_without_recommendation",
            field="Action",
            expected=True,
            observed=False,
        )
    detail_spans = [
        span for source in relevant for span in _scoped_detail_spans(source, cves)
    ]
    # Headings guide parsing, but only body text can ground a detail value.
    scoped = "\n".join(span.text for span in detail_spans if span.role == "body")
    field_evidence = {
        name: "\n".join(
            span.text
            for span in detail_spans
            if span.role == "body" and name in span.fields
        )
        for name in DETAIL_CUES
    }
    version_lines, excluded_version_lines, known_version_list = (
        collect_affected_version_constraints(detail_spans)
    )
    unresolved_versions = False
    if STATE_FIELD in fields:
        # Import at call time: the source-scope resolver uses the pure parsing
        # helpers in this module, but never calls this publication validator.
        from .version_references import (
            cve_scope_index,
            validate_resolved_version_status,
        )

        validate_resolved_version_status(
            fields, catalog, cves=cves, scopes=cve_scope_index(catalog)
        )
        unresolved_versions = fields[STATE_FIELD] == VersionEvidenceStatus.UNRESOLVED
    reported_versions = {
        _plain(entry)
        for entry in (
            []
            if unresolved_versions
            else _version_entries(fields.get("Affected Versions", ""))
        )
        if fields.get("Affected Versions") != ABSENT
    }
    if any(_plain(line) not in reported_versions for line in version_lines):
        raise EvidenceError(
            f"{title}: Affected Versions omits supplied version list entries",
            code="missing_affected_version_entries",
            field="Affected Versions",
            expected=len({_plain(line) for line in version_lines}),
            observed=len(reported_versions),
        )
    if (
        known_version_list
        or re.search(CUMULATIVE_UPDATE_CUE, fields.get("Affected Versions", ""), re.I)
    ) and reported_versions - {_plain(line) for line in version_lines}:
        raise EvidenceError(
            f"{title}: unsupported affected-version entry",
            code="unsupported_affected_version_entry",
            field="Affected Versions",
            expected=len({_plain(line) for line in version_lines}),
            observed=len(reported_versions),
        )
    if any(
        not _supported_version_text(exclusion, fields.get("Exceptions", ""))
        for exclusion in excluded_version_lines
    ):
        raise EvidenceError(
            f"{title}: Exceptions omits supplied source exclusions",
            code="missing_source_exclusions",
            field="Exceptions",
            expected=True,
            observed=False,
        )
    for name in DETAIL_FIELDS:
        value = fields.get(name, "")
        if name == "Affected Versions" and unresolved_versions:
            # The state gate recomputed an eligible source-bound unresolved
            # scope. Other fields, exclusions and exploitation checks still run.
            continue
        if not value:
            raise EvidenceError(
                f"{title}: missing {name}; use {ABSENT!r} when absent",
                code="missing_detail_field",
                field=name,
                expected=True,
                observed=False,
            )
        if value == ABSENT:
            if (
                name == "Affected Versions"
                and known_version_list
                and excluded_version_lines
                and not version_lines
            ):
                continue
            if name in DETAIL_CUES and (
                field_evidence[name]
                or name == "Affected Versions"
                and known_version_list
            ):
                raise EvidenceError(
                    f"{title}: {name} omits supplied source details",
                    code="missing_source_details",
                    field=name,
                    expected=True,
                    observed=False,
                )
            continue
        entries = [entry.strip() for entry in value.split(";")]
        if name == "Vendor Links":
            links = {link for source in sources for link in source.links}
            try:
                normalized = [normalize_reporting_url(entry) for entry in entries]
            except ReportingGroundingError as exc:
                raise EvidenceError(
                    f"{title}: unsupported vendor link",
                    code="invalid_vendor_link",
                    field=name,
                    expected=True,
                    observed=False,
                ) from exc
            if any(entry not in links for entry in normalized):
                raise EvidenceError(
                    f"{title}: unsupported vendor link",
                    code="unsupported_vendor_link",
                    field=name,
                    expected=True,
                    observed=False,
                )
        elif name == "Recommended Actions":
            _validate_recommendation_statements(value, detail_spans)
        elif name == "Exceptions":
            for entry in entries:
                roles = _detail_roles(entry)
                parsed_exclusion = any(
                    _plain(entry) == _plain(item) for item in excluded_version_lines
                )
                # A phrase with no role cue can inherit one unambiguous
                # source role. Mixed-role sentences require a role-bearing
                # phrase so truncation cannot turn advice into an exception.
                grounded = (
                    any(
                        span.role == "body"
                        and name in span.fields
                        and (name in roles or span.fields == (name,))
                        and _plain(entry) in _plain(span.text)
                        for span in detail_spans
                    )
                    or parsed_exclusion
                )
                if (
                    roles and name not in roles and not parsed_exclusion
                ) or not grounded:
                    raise EvidenceError(
                        f"{title}: {name} must preserve exact source-supported details with the matching semantic role",
                        code="exception_not_grounded",
                        field=name,
                        expected=True,
                        observed=False,
                    )
        elif name == "Affected Versions":
            # Parsed lists already establish exact complete constraints above.
            # Compare that canonical representation, not raw attribution tags.
            # Without a list, grounding must enforce source token boundaries,
            # and a release group must be the whole constraint the prose states.
            group_sources = [
                text
                for span in detail_spans
                if span.role == "body"
                for text in (span.text, _version_source_text(span.text))
            ]
            if not known_version_list and any(
                not _supported_version_text(entry, scoped)
                or (
                    _opens_with_release_group(entry)
                    and not any(
                        _whole_release_group_in(entry, text) for text in group_sources
                    )
                )
                for entry in entries
            ):
                raise EvidenceError(
                    f"{title}: {name} must preserve exact source-supported details",
                    code="affected_version_not_grounded",
                    field=name,
                    expected=True,
                    observed=False,
                )
        elif any(_plain(entry) not in _plain(scoped) for entry in entries):
            raise EvidenceError(
                f"{title}: {name} must preserve exact source-supported details",
                code="detail_not_grounded",
                field=name,
                expected=True,
                observed=False,
            )


def validate_finding_evidence(
    report: str,
    catalog: Mapping[str, ReportingSource],
    *,
    exploitation_signals: "ExploitationSignalsSnapshot | None" = None,
) -> None:
    with derivation_scope():
        _validate_finding_evidence(
            report, catalog, exploitation_signals=exploitation_signals
        )


def _validate_finding_evidence(
    report: str,
    catalog: Mapping[str, ReportingSource],
    *,
    exploitation_signals: "ExploitationSignalsSnapshot | None" = None,
) -> None:
    table = report_findings(report)
    if not table.has_section:
        raise EvidenceError(
            "Missing finding evidence section",
            code="missing_finding_section",
            expected=True,
            observed=False,
        )
    nonconfirmed = []
    for row in table.rows:
        try:
            _validate_finding(
                row,
                catalog,
                nonconfirmed,
                exploitation_signals=exploitation_signals,
            )
        except EvidenceError as exc:
            _identify(exc, row, catalog)
            raise
    # Free-standing aggregate claims cannot safely inherit the heading's state.
    # Require explicit CVEs for confirmed claims outside finding bodies whenever
    # the report contains mixed evidence states.
    outside = table.outside()
    for statement in _rendered_statements(outside):
        if statement.status != "active":
            continue
        mentioned = set(statement.cves)
        if nonconfirmed and (
            not mentioned or any(mentioned & set(cves) for _, cves in nonconfirmed)
        ):
            raise EvidenceError(
                "Unsupported exploitation claim in summary or cross-finding prose",
                code="unsupported_summary_exploitation_claim",
                field="summary",
                expected=False,
                observed=True,
            )


STANCE_CORROBORATED_INDEPENDENT = "corroborated_independent"
STANCE_SINGLE_OR_ECHO_SOURCE = "single_or_echo_source"
STANCE_CONFLICTING_CLAIMS = "conflicting_claims"
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>)\"']+", re.IGNORECASE)
_ACTOR_ATTRIBUTION_RE = re.compile(
    r"\b(?:by\s+(?:an?\s+)?)?(?:unknown|unidentified|unattributed|unnamed)\s+"
    r"(?:threat\s+)?(?:actors?|attackers?|groups?|adversaries|operators?|hackers?)\b",
    re.I,
)
_DOUBLE_NEGATIVE_EPISTEMIC_RE = re.compile(
    r"\b(?:not|never|no\s+longer)\s+(?:yet\s+)?(?:unconfirmed|unverified|unknown|unclear)\b",
    re.I,
)
_MITIGATION_ONLY_NEGATION_RE = re.compile(
    r"\bno\s+(?:confirmed\s+|known\s+|available\s+)?(?:evidence\s+of\s+)?(?:an?\s+)?"
    r"exploit\s+(?:mitigations?|workarounds?|patch(?:es)?|fix(?:es)?|guidance|rules?|signatures?|detections?)\b",
    re.I,
)
_EXPLOIT_NOUN_PATTERN = (
    r"(?:in-the-wild\s+)?(?:exploitation(?:\s+attempts?)?|exploits|in-the-wild\s+attacks?)"
    r"(?!\s+(?:mitigations?|workarounds?|patch(?:es)?|fix(?:es)?|guidance|rules?|signatures?|detections?)\b)"
)
_STANCE_DENIAL_RE = re.compile(
    rf"\b(?:no\s+(?:confirmed|observed|detected|verified|known)\s+(?:in-the-wild\s+|active\s+)?{_EXPLOIT_NOUN_PATTERN}"
    rf"|{_EXPLOIT_NOUN_PATTERN}\s+(?:of\s+[^.;,]{{1,80}}?\s+)?(?:has|have|is|was|were)\s+not\s+(?:yet\s+|been\s+)*(?:observed|detected|confirmed)"
    rf"|not\s+(?:yet\s+)?(?:observed|detected|confirmed)\s+(?:in-the-wild\s+|active\s+)?{_EXPLOIT_NOUN_PATTERN})\b",
    re.I,
)
_STANCE_UNCONFIRMED_RE = re.compile(
    rf"\b(?:{_EXPLOIT_NOUN_PATTERN}\s+(?:of\s+[^.;,]{{1,80}}?\s+)?(?:status\s+)?(?:is|are|was|were|remains?|stay(?:s)?)\s+(?:still\s+)?(?:unconfirmed|unverified|unknown|unclear)"
    rf"|(?:unconfirmed|unverified)\s+(?:reports?\s+of\s+)?(?:active\s+|in-the-wild\s+)?{_EXPLOIT_NOUN_PATTERN}"
    rf"|(?:it\s+is\s+)?(?:unknown|unclear|unconfirmed|unverified)\s+whether\s+[^.;,]{{1,120}}?\b(?:exploit\w*|weaponiz\w*|in-the-wild\s+attacks?))\b",
    re.I,
)
_MULTI_LABEL_PUBLIC_SUFFIXES = frozenset(
    {
        "co.uk",
        "org.uk",
        "gov.uk",
        "ac.uk",
        "me.uk",
        "net.uk",
        "com.au",
        "net.au",
        "org.au",
        "gov.au",
        "edu.au",
        "co.jp",
        "or.jp",
        "ne.jp",
        "go.jp",
        "ac.jp",
        "co.nz",
        "org.nz",
        "govt.nz",
        "co.in",
        "org.in",
        "gov.in",
        "com.br",
        "org.br",
        "gov.br",
        "com.sg",
        "gov.sg",
        "co.kr",
        "or.kr",
        "go.kr",
        "co.za",
        "gov.za",
        "com.cn",
        "gov.cn",
        "com.hk",
        "com.tw",
        "com.mx",
        "co.il",
        "gov.il",
        "gc.ca",
    }
)
_TRACKING_QUERY_KEYS = frozenset({"fbclid", "gclid", "ref"})


@dataclass(frozen=True)
class SourceStanceQuote:
    """Verbatim source stance statement bound to its stable reporting fragment."""

    source_key: str
    reporting_fragment: str
    publisher: str
    host: str
    stance: Literal["affirmative", "not_observed", "unconfirmed"]
    quote: str


@dataclass(frozen=True)
class FindingSourceStance:
    """Deterministic corroboration and conflict classification over cited sources."""

    classification: Literal[
        "corroborated_independent",
        "single_or_echo_source",
        "conflicting_claims",
    ]
    distinct_publisher_hosts: tuple[str, ...]
    independent_source_count: int
    shared_upstream_urls: tuple[str, ...]
    affirmative_claims: tuple[SourceStanceQuote, ...] = ()
    contradicting_claims: tuple[SourceStanceQuote, ...] = ()


@dataclass(frozen=True)
class _EvaluatedSource:
    source_key: str
    reporting_fragment: str
    publisher: str
    url: str
    echo_url: str
    host: str
    publisher_domain: str
    upstream_urls: frozenset[str]
    normalized_body: str
    has_affirmative: bool


def _normalized_host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def _registrable_domain(host: str) -> str:
    cleaned = host.lower().strip(".")
    if not cleaned:
        return ""
    try:
        ipaddress.ip_address(cleaned.strip("[]"))
    except ValueError:
        pass
    else:
        return cleaned
    parts = [part for part in cleaned.split(".") if part]
    if len(parts) <= 2:
        return ".".join(parts)
    if ".".join(parts[-2:]) in _MULTI_LABEL_PUBLIC_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _echo_canonical_url(normalized_url: str) -> str:
    """Canonicalize an already-normalized URL solely for echo-equivalence matching."""
    parsed = urlsplit(normalized_url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if isinstance(address, ipaddress.IPv6Address):
            host = f"[{address.compressed}]"
    port = parsed.port
    if port and port not in (80, 443):
        host = f"{host}:{port}"
    path = (parsed.path or "/").rstrip("/") or "/"
    kept_params = sorted(
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not (
            key.lower().startswith("utm_")
            or key.lower().startswith("mc_")
            or key.lower() in _TRACKING_QUERY_KEYS
        )
    )
    query = f"?{urlencode(kept_params, doseq=True)}" if kept_params else ""
    return f"https://{host}{path}{query}"


def _extract_source_upstream_urls(
    source: Any, own_echo_url: str, body: str
) -> frozenset[str]:
    candidates: list[str] = []
    for field_name in ("links", "source_links", "upstream_urls", "cited_urls"):
        raw = _value(source, field_name, ())
        if isinstance(raw, (list, tuple, set, frozenset)):
            candidates.extend(str(item) for item in raw if isinstance(item, str))
    single_upstream = _value(source, "upstream_url", "")
    if isinstance(single_upstream, str) and single_upstream.strip():
        candidates.append(single_upstream)
    for match in _URL_IN_TEXT_RE.finditer(body):
        candidates.append(match.group(0).rstrip(".,;:!?"))

    normalized: set[str] = set()
    for candidate in candidates:
        try:
            url = normalize_reporting_url(candidate)
        except ReportingGroundingError:
            continue
        echo_url = _echo_canonical_url(url)
        if echo_url != own_echo_url:
            normalized.add(echo_url)
    return frozenset(normalized)


def _source_stance_sentences(body: str, cves: Sequence[str]) -> list[tuple[str, bool]]:
    if cves:
        return _scoped_sentences({"content": body}, cves)
    return [(sentence, False) for sentence, _ in source_evidence(body).sentences]


def _classify_stance_clause(
    clause_text: str, statement_status: str, attributed: bool
) -> Literal["affirmative", "not_observed", "unconfirmed"] | None:
    cleaned = " ".join(_ACTOR_ATTRIBUTION_RE.sub(" ", clause_text).split())
    if _MITIGATION_ONLY_NEGATION_RE.search(cleaned):
        return None
    if statement_status == "not_observed" or _STANCE_DENIAL_RE.search(cleaned):
        return "not_observed"
    if not _DOUBLE_NEGATIVE_EPISTEMIC_RE.search(
        cleaned
    ) and _STANCE_UNCONFIRMED_RE.search(cleaned):
        return "unconfirmed"
    if attributed:
        if statement_status == "active":
            return "affirmative"
        if cleaned != clause_text and any(
            item.status == "active" for item in _statements(cleaned)
        ):
            return "affirmative"
    return None


def _independent_cluster_count(sources: Sequence[_EvaluatedSource]) -> int:
    if not sources:
        return 0
    parent = list(range(len(sources)))

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left: int, right: int) -> None:
        root_left = find(left)
        root_right = find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for left_index in range(len(sources)):
        left = sources[left_index]
        for right_index in range(left_index + 1, len(sources)):
            right = sources[right_index]
            same_domain = bool(
                left.publisher_domain
                and left.publisher_domain == right.publisher_domain
            )
            direct_echo = (
                left.echo_url in right.upstream_urls
                or right.echo_url in left.upstream_urls
            )
            shared_upstream = bool(left.upstream_urls & right.upstream_urls)
            identical_body = bool(
                left.normalized_body and left.normalized_body == right.normalized_body
            )
            if same_domain or direct_echo or shared_upstream or identical_body:
                union(left_index, right_index)
    return len({find(index) for index in range(len(sources))})


def classify_finding_source_stances(
    sources: Sequence[Any],
    cves: Sequence[str] = (),
) -> FindingSourceStance:
    """Classify a finding's cited sources as corroborated, echo/single, or conflicting."""
    unique_cves = tuple(dict.fromkeys(cve.strip().upper() for cve in cves if cve))
    evaluated_by_key: dict[str, _EvaluatedSource] = {}
    affirmative_claims: list[SourceStanceQuote] = []
    contradicting_claims: list[SourceStanceQuote] = []
    seen_affirmative: set[tuple[str, str]] = set()
    seen_contradicting: set[tuple[str, str]] = set()

    for source in sources:
        raw_url = _value(source, "url", "") or _value(source, "link", "")
        url = normalize_reporting_url(raw_url)
        source_key = str(_value(source, "key", "") or reporting_key(url))
        if source_key in evaluated_by_key:
            continue
        fragment = f"#{reporting_fragment(url)}"
        host = _normalized_host(url)
        publisher_domain = _registrable_domain(host)
        echo_url = _echo_canonical_url(url)
        publisher = str(
            _value(source, "publisher", "") or _value(source, "source", "") or host
        )
        body = str(_value(source, "content", "") or _value(source, "summary", ""))
        normalized_body = " ".join(body.split()).casefold()
        upstream_urls = _extract_source_upstream_urls(source, echo_url, body)

        source_has_affirmative = False
        for sentence, direct in _source_stance_sentences(body, unique_cves):
            for statement in _statements(sentence):
                attributed = (
                    bool(set(unique_cves) & set(statement.cves))
                    if unique_cves
                    else True
                )
                if unique_cves and direct and not attributed:
                    continue
                stance = _classify_stance_clause(
                    statement.text, statement.status, attributed
                )
                if stance in ("not_observed", "unconfirmed"):
                    quote_key = (source_key, sentence)
                    if quote_key not in seen_contradicting:
                        seen_contradicting.add(quote_key)
                        contradicting_claims.append(
                            SourceStanceQuote(
                                source_key=source_key,
                                reporting_fragment=fragment,
                                publisher=publisher,
                                host=host,
                                stance=stance,
                                quote=sentence,
                            )
                        )
                elif stance == "affirmative":
                    source_has_affirmative = True
                    quote_key = (source_key, sentence)
                    if quote_key not in seen_affirmative:
                        seen_affirmative.add(quote_key)
                        affirmative_claims.append(
                            SourceStanceQuote(
                                source_key=source_key,
                                reporting_fragment=fragment,
                                publisher=publisher,
                                host=host,
                                stance="affirmative",
                                quote=sentence,
                            )
                        )

        evaluated_by_key[source_key] = _EvaluatedSource(
            source_key=source_key,
            reporting_fragment=fragment,
            publisher=publisher,
            url=url,
            echo_url=echo_url,
            host=host,
            publisher_domain=publisher_domain,
            upstream_urls=upstream_urls,
            normalized_body=normalized_body,
            has_affirmative=source_has_affirmative,
        )

    evaluated = tuple(evaluated_by_key[key] for key in sorted(evaluated_by_key))
    distinct_hosts = tuple(sorted({item.host for item in evaluated if item.host}))

    # Identify any echo-canonical upstream URL shared across 2+ cited sources,
    # including when one cited source directly echoes another cited source's URL.
    cited_echo_urls = {item.echo_url for item in evaluated}
    upstream_ref_counts: dict[str, int] = {}
    for item in evaluated:
        referenced = set(item.upstream_urls)
        if item.echo_url in cited_echo_urls and any(
            item.echo_url in other.upstream_urls
            for other in evaluated
            if other.source_key != item.source_key
        ):
            referenced.add(item.echo_url)
        for upstream in referenced:
            upstream_ref_counts[upstream] = upstream_ref_counts.get(upstream, 0) + 1
    shared_upstream_urls = tuple(
        sorted(url for url, count in upstream_ref_counts.items() if count >= 2)
    )

    affirmative_sources = tuple(item for item in evaluated if item.has_affirmative)
    cluster_basis = affirmative_sources if affirmative_sources else evaluated
    independent_source_count = _independent_cluster_count(cluster_basis)

    affirmative_sorted = tuple(
        sorted(
            affirmative_claims,
            key=lambda item: (item.reporting_fragment, item.source_key, item.quote),
        )
    )
    contradicting_sorted = tuple(
        sorted(
            contradicting_claims,
            key=lambda item: (item.reporting_fragment, item.source_key, item.quote),
        )
    )

    if affirmative_sorted and contradicting_sorted:
        classification: Literal[
            "corroborated_independent",
            "single_or_echo_source",
            "conflicting_claims",
        ] = STANCE_CONFLICTING_CLAIMS
    elif (
        len(
            {
                item.publisher_domain
                for item in affirmative_sources
                if item.publisher_domain
            }
        )
        >= 2
        and independent_source_count >= 2
    ):
        classification = STANCE_CORROBORATED_INDEPENDENT
    else:
        classification = STANCE_SINGLE_OR_ECHO_SOURCE

    return FindingSourceStance(
        classification=classification,
        distinct_publisher_hosts=distinct_hosts,
        independent_source_count=independent_source_count,
        shared_upstream_urls=shared_upstream_urls,
        affirmative_claims=affirmative_sorted,
        contradicting_claims=contradicting_sorted,
    )
