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
import hashlib
import re
from typing import TYPE_CHECKING, Any, Literal, Mapping, Sequence

from markdown_it import MarkdownIt
from markdown_it.token import Token

from ..services.source_tables import SourceTable, source_tables

from .derivations import derivation_scope, memoized
from .cve import CVE_ID_PATTERN, extract_cve_ids
from .heading_identity import normalize_heading_identity
from .version_state import ABSENT, STATE_FIELD, VersionEvidenceStatus
from .report_findings import FIELD, FindingRow, report_findings
from .report_validation import has_meaningful_list_suffix, indentation_columns
from .reporting import (
    ReportingGroundingError,
    ReportingSource,
    normalize_reporting_url,
)

if TYPE_CHECKING:
    from .exploitation_signals import ExploitationSignalsSnapshot

_MARKDOWN_PARSER = MarkdownIt("commonmark")

DETAIL_FIELDS = (
    "Affected Versions",
    "Exceptions",
    "Recommended Actions",
    "Vendor Links",
)
VERSION_LIST_CUE = r"\b(?:affected (?:versions?|releases?)|versions? (?:are )?(?:impacted|affected)|supported releases?)\b"
CUMULATIVE_UPDATE_CUE = r"\bcumulative updates?\b"
DETAIL_CUES = {
    "Affected Versions": VERSION_LIST_CUE,
    "Exceptions": r"\b(?:need(?:s)? no action|not (?:required|affected|impacted|vulnerable)|no longer (?:affected|impacted|vulnerable)|unaffected|exempt|does not allow|no customer action)\b",
    "Recommended Actions": r"\b(?:install (?:the )?(?:updates?|patch)|apply (?:the )?(?:fix|patch|update)|advised to|recommended to|(?:should|must) (?:install|apply|patch|upgrade|update)|restart (?:the )?service)\b",
}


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


NEGATIVE = re.compile(
    r"\b(?:exploit\w* (?:has |have |is |was |were )?not (?:yet |been )*(?:observed|detected|confirmed)|"
    r"no (?:known exploitation|evidence|signs?|reports?|exploitation)|"
    r"(?:not|never) (?:yet |been |being |actively |publicly |known to be |observed to be )*(?:exploit\w*|weaponiz\w*)|"
    r"(?:has|have) not been (?:actively )?(?:exploit\w*|weaponiz\w*)|"
    r"(?:not|never) (?:yet )?(?:observed|detected|recorded|confirmed) (?:\d+ )?(?:in-the-wild |active )?exploit\w*|"
    r"(?:not|never) (?:yet )?(?:been )?(?:added|listed) (?:(?:the (?:flaw|bug|vulnerability)|it|CVE-\d{4}-\d{4,}) )?(?:to|in) (?:its |the |CISA(?:'s)? )?Known Exploited Vulnerabilities|"
    r"without (?:evidence|reports?) of exploitation)\b",
    re.I,
)
UNCERTAIN_ADVERBS = ("potentially", "likely", "possibly", "probably", "unlikely")
UNCERTAIN = re.compile(
    rf"\b(?:{'|'.join(UNCERTAIN_ADVERBS)}|may|might|could|potential|possible|risk|proof.of.concept|assessment|unknown|unclear|unconfirmed|unverified|investigat\w*|whether)\b",
    re.I,
)
CONFIRMED = re.compile(
    r"\b(?:actively exploited|"
    r"(?:(?:come|came) )?under active exploitation|"
    r"active exploitation(?: attempts)?|"
    r"(?:is|are|was|were|been|being) (?:actively )?exploited (?:in (?:the wild|(?:active )?(?:cyber)?attacks?)|in|by|as (?:a )?(?:zero-day|0-day))|"
    r"(?:attackers?|actors?|operators?|hackers?|adversaries) (?:are |were |have |had )?(?:actively )?exploit(?:ing|ed)?|"
    r"exploitation (?:was |is )?(?:confirmed|observed|detected)|"
    r"(?:added|listed) (?:(?:the (?:flaw|bug|vulnerability)|it|CVE-\d{4}-\d{4,}) )?(?:to|in) (?:its |the |CISA(?:'s)? )?Known Exploited Vulnerabilities|"
    r"(?:observed|recorded|detected) (?:\d+ )?(?:in-the-wild )?exploitation attempts|"
    r"draws exploitation attempts|"
    r"weaponized in (?:the wild|attacks))\b",
    re.I,
)
EXPLOIT = re.compile(r"\b(?:exploit\w*|weaponiz\w*)\b", re.I)
EPISTEMIC = re.compile(r"\b(?:unknown|unclear|unconfirmed|unverified|whether)\b", re.I)
MODAL = re.compile(r"\b(?:may|might|could)\b", re.I)
CORRELATIVE_START = re.compile(r"\bnot (?:only|just|merely|simply)\b", re.I)
CLAUSE_BOUNDARY = re.compile(
    r"([;,]\s*(?:and|but|while|whereas)\b|[;,]|\b(?:and|but|while|whereas)\b)",
    re.I,
)
PREDICATE_MODIFIERS = frozenset(UNCERTAIN_ADVERBS) | {
    "also",
    "currently",
    "now",
    "still",
    "not",
    "never",
    "actively",
    "newly",
    "recently",
    "widely",
    "publicly",
    "successfully",
}
FINITE_PREDICATE_HEADS = frozenset(
    {
        "is",
        "are",
        "was",
        "were",
        "has",
        "have",
        "had",
        "may",
        "might",
        "could",
        "can",
        "will",
        "would",
    }
)
PARTICIPIAL_PREDICATE_HEADS = frozenset(
    {
        "exploited",
        "weaponized",
        "affected",
        "vulnerable",
        "exploitable",
    }
)
PREDICATE_HEADS = (
    FINITE_PREDICATE_HEADS | PARTICIPIAL_PREDICATE_HEADS | {"be", "been", "being"}
)
ADJUNCT_INTRODUCERS = frozenset(
    {
        "after",
        "before",
        "when",
        "because",
        "since",
        "until",
        "once",
        "although",
        "though",
        "unless",
        "if",
        "where",
        "during",
        "upon",
        "in",
        "by",
        "on",
        "at",
        "through",
        "via",
        "against",
        "for",
        "to",
        "from",
        "with",
        "without",
        "as",
        "within",
        "across",
        "under",
        "over",
        "throughout",
        "around",
        "despite",
    }
)
PREDICATE_ADVERBS = frozenset(
    {
        "worldwide",
        "abroad",
        "overseas",
        "here",
        "there",
        "today",
        "yesterday",
        "tomorrow",
        "tonight",
        "earlier",
        "later",
        "again",
        "already",
        "often",
        "sometimes",
        "always",
        "ever",
        "soon",
        "twice",
        "ago",
        "overnight",
    }
)
TIME_UNIT = r"(?:second|minute|hour|day|week|fortnight|month|quarter|year|weekend|night|morning|afternoon|evening)s?"
WEEKDAY = r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)(?: (?:morning|afternoon|evening|night))?"
QUANTITY = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|several|many|multiple|numerous|a|an|(?:hundreds|thousands|millions|dozens) of)"
NOMINAL_ADJUNCT = re.compile(
    rf"(?:(?:the )?(?:last|next|previous|following|this|that|every|each|all) (?:{QUANTITY} )?(?:{TIME_UNIT}|{WEEKDAY})"
    rf"|{QUANTITY} {TIME_UNIT}"
    rf"|{WEEKDAY}"
    rf"|(?:(?:more|less|fewer) than |at (?:least|most) |up to )?{QUANTITY} (?:times|occasions))(?= |$)"
)


class EvidenceError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "finding_evidence_rejected",
        field: str | None = None,
        expected: str | int | bool | None = None,
        observed: str | int | bool | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.field = field
        self.expected = expected
        self.observed = observed
        self.finding_index: int | None = None
        self.cves: tuple[str, ...] = ()
        self.source_keys: tuple[str, ...] = ()
        self.finding_sha256: str | None = None


@dataclass(frozen=True)
class ExploitationAssessment:
    status: str
    negative: tuple[str, ...] = ()
    positive: tuple[str, ...] = ()
    conflicting: bool = False


@dataclass(frozen=True)
class ExploitationStatement:
    """A source span with its own subject attribution and evidence state."""

    text: str
    cves: tuple[str, ...]
    attribution: Literal["explicit", "coordinated", "unscoped"]
    relation: Literal["root", "additive", "adversative", "correlative", "boundary"]
    status: str


def _sentences(text: str) -> list[str]:
    return [
        part.strip() for part in re.split(r"(?<=[.!?])\s+|\n+", text) if part.strip()
    ]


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
    for source in catalog.values():
        source_cves = source_evidence(source.content).cve_set
        relevant_scopes = [scope for scope in scopes if source_cves & set(scope)]
        # A joint finding also includes other sources naming any member, even
        # if those sources do not themselves introduce the combined scope.
        for cves in relevant_scopes if source_cves else [()]:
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


def _safe_diagnostic_value(value: str | int | bool | None) -> str | int | bool | None:
    """Only categorical states, booleans and bounded counts may reach logs."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if 0 <= value <= 1_000_000 else "invalid"
    return (
        value
        if value
        in {
            "active",
            "observed",
            "potential",
            "not_observed",
            "unknown",
            "missing",
            "invalid",
        }
        else "invalid"
    )


def grounding_failure_diagnostic(
    report: str,
    catalog: Mapping[str, ReportingSource],
    error: EvidenceError | ReportingGroundingError,
) -> dict[str, Any]:
    """Bounded metadata for logs; never include source, candidate, URL or error text."""
    evidence_error = error if isinstance(error, EvidenceError) else None
    cves = evidence_error.cves if evidence_error else ()
    logged_cves = [cve for cve in cves if len(cve) <= 64][:32]
    selected = evidence_error.source_keys if evidence_error else ()
    relevant = [catalog[key] for key in dict.fromkeys(selected) if key in catalog]
    relevant.extend(
        source
        for key, source in catalog.items()
        if key not in selected
        and (not cves or set(cves) & set(extract_cve_ids(source.content)))
    )
    return {
        "schema_version": 1,
        "stage": (
            "finding_evidence"
            if evidence_error and evidence_error.code != "finding_cve_identity_mismatch"
            else "reporting_identity"
        ),
        "code": (
            evidence_error.code if evidence_error else "reporting_identity_rejected"
        ),
        "field": (
            evidence_error.field
            if evidence_error
            and evidence_error.field
            in {
                *DETAIL_FIELDS,
                "Exploitation Status",
                "Reporting",
                "CVE IDs",
                "Action",
                "prose",
                "summary",
            }
            else None
        ),
        "expected": (
            _safe_diagnostic_value(evidence_error.expected) if evidence_error else None
        ),
        "observed": (
            _safe_diagnostic_value(evidence_error.observed) if evidence_error else None
        ),
        "finding_index": evidence_error.finding_index if evidence_error else None,
        "finding_sha256": evidence_error.finding_sha256 if evidence_error else None,
        "cves": logged_cves,
        "cves_truncated": len(cves) - len(logged_cves),
        "report_sha256": hashlib.sha256(report.encode()).hexdigest(),
        "sources": [
            {
                "key": source.key,
                "content_kind": (
                    source.content_kind
                    if source.content_kind in {"feed", "article"}
                    else "unknown"
                ),
                "content_chars": len(source.content),
                "content_sha256": hashlib.sha256(source.content.encode()).hexdigest(),
            }
            for source in relevant[:32]
        ],
        "sources_truncated": max(0, len(relevant) - 32),
    }


def _clause_status(clause: str) -> str:
    if not EXPLOIT.search(clause):
        return "unknown"
    if NEGATIVE.search(clause):
        return "not_observed"
    if UNCERTAIN.search(clause):
        if EPISTEMIC.search(clause):
            return "unknown"
        return "potential"
    return "active" if CONFIRMED.search(clause) else "unknown"


def _predicate_head(clause: str) -> str:
    # Only known modifiers may precede an inherited predicate. In particular,
    # an arbitrary -ly suffix is not enough: it can also occur in noun subjects.
    words = clause.casefold().rstrip(".!?").split()
    for index, word in enumerate(words):
        if word not in PREDICATE_MODIFIERS:
            if word in PARTICIPIAL_PREDICATE_HEADS:
                # An adjective/participle can instead introduce a noun subject:
                # "newly affected issue" is not the prior CVE's predicate.
                # Parse the continuation as adverbs followed by an optional
                # adjunct. A new noun phrase ends attribution regardless of
                # which lexical verb follows it. An adjunct's own finite verb
                # does not establish a new subject for the main predicate.
                tail = words[index + 1 :]
                while tail:
                    token = tail[0]
                    if token in ADJUNCT_INTRODUCERS:
                        break
                    nominal = NOMINAL_ADJUNCT.match(" ".join(tail))
                    if nominal:
                        tail = tail[len(nominal.group().split()) :]
                        continue
                    if (
                        token in PREDICATE_MODIFIERS | PREDICATE_ADVERBS
                        or re.fullmatch(r"[a-z]+ly", token)
                    ):
                        tail = tail[1:]
                        continue
                    return ""
            return word
    return ""


def _statements(sentence: str) -> list[ExploitationStatement]:
    """Track subjects and stance through recognized coordinated predicates.

    This deliberately does not resolve pronouns, new noun subjects, or subjects
    across sentences/semicolons. Relative ``which`` stays in its original span.
    A shared modal or negation qualifies a bare coordinated predicate; a new
    finite auxiliary starts its own assertion. Epistemic scope ("unknown
    whether ... and ...") also applies when the CVE is repeated. Adversative
    ``but`` may retain the subject but starts a new assertion scope. Paired
    ``not only ... but [also]`` is correlative addition and keeps its opener's
    scope; consuming the pair lets a later adversative start a new assertion.
    """
    parts = CLAUSE_BOUNDARY.split(sentence)
    statements: list[ExploitationStatement] = []
    subjects: tuple[str, ...] = ()
    epistemic = modal = negative = False
    correlative_scopes: list[tuple[bool, bool, bool]] = []
    for index in range(0, len(parts), 2):
        clause = parts[index].strip()
        if not clause:
            continue
        boundary = " ".join(parts[index - 1].lower().split()) if index else ""
        relation: Literal["root", "additive", "adversative", "correlative", "boundary"]
        correlative_scope = None
        if boundary in {"but", ", but"} and correlative_scopes:
            relation = "correlative"
            correlative_scope = correlative_scopes.pop()
        elif boundary in {"but", ", but"}:
            relation = "adversative"
        elif boundary in {"and", ", and"}:
            relation = "additive"
        else:
            relation = "boundary" if index else "root"
            correlative_scopes.clear()
        additive = relation in {"additive", "correlative"}
        coordinate = relation in {"additive", "correlative", "adversative"}
        head = _predicate_head(clause)
        predicate = coordinate and head in PREDICATE_HEADS
        finite = head in FINITE_PREDICATE_HEADS
        mentioned = tuple(extract_cve_ids(clause))
        attribution: Literal["explicit", "coordinated", "unscoped"]
        if mentioned:
            subjects = mentioned
            attribution = "explicit"
        elif predicate and len(subjects) == 1:
            attribution = "coordinated"
        else:
            subjects = ()
            attribution = "unscoped"

        shared_predicate = additive and predicate and not finite
        if correlative_scope is not None:
            inherited_epistemic, inherited_modal, inherited_negative = correlative_scope
        else:
            inherited_epistemic = epistemic and additive
            inherited_modal = modal and shared_predicate
            inherited_negative = negative and shared_predicate
        epistemic = bool(EPISTEMIC.search(clause)) or inherited_epistemic
        modal = bool(MODAL.search(clause)) or inherited_modal
        negative = bool(NEGATIVE.search(clause)) or inherited_negative
        status = _clause_status(clause)
        if EXPLOIT.search(clause):
            if epistemic:
                status = "unknown"
            elif negative:
                status = "not_observed"
            elif modal:
                status = "potential"
        for opener in CORRELATIVE_START.finditer(clause):
            # Only qualifiers governing the pair transfer to its second part.
            # A qualifier inside the first constituent belongs to that part.
            prefix = clause[: opener.start()]
            correlative_scopes.append(
                (
                    inherited_epistemic or bool(EPISTEMIC.search(prefix)),
                    inherited_modal or bool(UNCERTAIN.search(prefix)),
                    inherited_negative or bool(NEGATIVE.search(prefix)),
                )
            )
        statements.append(
            ExploitationStatement(clause, subjects, attribution, relation, status)
        )
    return statements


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


def _plain(text: str) -> str:
    return " ".join(text.split()).casefold()


@dataclass(frozen=True)
class VersionClause:
    kind: Literal[
        "affected",
        "unaffected",
        "audience",
        "exception",
        "recommendation",
        "information",
        "list",
    ]
    text: str
    requires_explicit_owner: bool = False


VERSION_AUDIENCE = r"customers|users|admins|administrators|operators|owners|vendors|maintainers|organizations|you"
VERSION_FINITE_PREDICATE = (
    r"\b(?:"
    + "|".join(
        sorted(
            FINITE_PREDICATE_HEADS
            | {"must", "should", "remain", "remains", "need", "needs"}
        )
    )
    + r")\b"
)
VERSION_AUDIENCE_QUALIFIER = re.compile(
    rf"(?!.*{VERSION_FINITE_PREDICATE})(?:{VERSION_AUDIENCE}) (?:only|with .+)", re.I
)
VERSION_AFFECTED_CLAUSE = re.compile(
    rf"\b(?:{VERSION_AUDIENCE}) of (?P<versions>.+?) "
    r"(?:are|were|remain) (?P<qualifiers>(?:(?:also|still|not|no longer) )*)"
    r"(?P<state>affected|impacted|vulnerable|unaffected)\b",
    re.I,
)
VERSION_DIRECT_AFFECTED_CLAUSE = re.compile(
    r"(?P<versions>(?:(?:all|the|these|those) )?(?:versions?|releases?|builds?)\b.+?) "
    r"(?:are|were|remain) (?P<qualifiers>(?:(?:also|still|not|no longer) )*)"
    r"(?P<state>affected|impacted|vulnerable|unaffected)",
    re.I,
)
VERSION_AUTHORITY_AFFECTED_CLAUSE = re.compile(
    r"NVD lists (?P<versions>.+?) as (?P<qualifiers>)(?P<state>affected)",
    re.I,
)
VERSION_FIXED_INFORMATION_CLAUSE = re.compile(
    r"v?\d+(?:\.[a-z0-9]+)+ (?:is|was) the (?:fixed|patched) (?:version|release)"
    r"(?: \(\s*(?:release notes|advisory)\s*\))?",
    re.I,
)
VERSION_RECOMMENDATION_CLAUSE = re.compile(
    rf"\b(?:{VERSION_AUDIENCE})\b.*?\b"
    r"(?:should|must|needs? to|(?:are|is) (?:advised|recommended|urged|encouraged) to) "
    r"(?:\w+ly )*(?:install|apply|patch|upgrade|update|consult|review|contact)\b.*",
    re.I,
)
VERSION_INFORMATION_CLAUSE = re.compile(
    r"\b(?:(?:further|more) )?(?:details|information)\b.*?\b(?:is|are) "
    r"(?:available|provided|published)\b.*",
    re.I,
)
VERSION_AUDIENCE_ASSERTION = re.compile(
    rf"\b(?P<audience>(?:{VERSION_AUDIENCE}) (?:only|with .+?)) "
    r"(?:are|were|remain) (?P<qualifiers>(?:(?:also|still|not|no longer) )*)"
    r"(?P<state>affected|impacted|vulnerable|unaffected)\b",
    re.I,
)
VERSION_STATE = r"affected|impacted|vulnerable|unaffected"
VERSION_DESCRIPTIVE_STATE = re.compile(
    rf"\b(?:on|for|to|in|within|across) (?:(?:all|any|the|these|those|their) )?"
    rf"(?:{VERSION_STATE}) (?:systems?|servers?|devices?|installations?|deployments?|"
    r"versions?|releases?|products?|applications?|software|platforms?|hosts?)\b(?=[.!?…]*\s*$)",
    re.I,
)


@dataclass(frozen=True)
class VersionListCue:
    end: int
    kind: Literal["explicit", "pending"]
    requires_explicit_owner: bool = False


def _version_list_cue(text: str) -> VersionListCue | None:
    """Separate an actual list cue from a terminal advice description."""
    description = VERSION_DESCRIPTIVE_STATE.search(text)
    advice = VERSION_RECOMMENDATION_CLAUSE.fullmatch(text)
    information = VERSION_INFORMATION_CLAUSE.fullmatch(text)
    pending = None
    for cue in re.finditer(VERSION_LIST_CUE, text, re.I):
        if (
            description
            and (advice or information)
            and description.start() <= cue.start() < description.end()
        ):
            pending = VersionListCue(cue.end(), "pending")
            continue
        return VersionListCue(cue.end(), "explicit")
    if pending is None and (
        VERSION_DIRECT_AFFECTED_CLAUSE.match(text)
        or VERSION_AUTHORITY_AFFECTED_CLAUSE.match(text)
    ):
        clauses = _version_clauses(text)
        if any(clause.requires_explicit_owner for _, clause in clauses):
            return VersionListCue(0, "explicit", True)
    return pending


def _version_assertion_is_negative(match: re.Match[str]) -> bool:
    negated = bool(re.search(r"\b(?:not|no longer)\b", match["qualifiers"], re.I))
    if negated and match["state"].casefold() == "unaffected":
        raise EvidenceError(
            "ambiguous affected-version polarity",
            code="ambiguous_affected_version_polarity",
            field="Affected Versions",
        )
    return negated or match["state"].casefold() == "unaffected"


def _version_clause(text: str) -> VersionClause:
    """Classify complete clauses before interpreting their version constraints."""
    direct = VERSION_DIRECT_AFFECTED_CLAUSE.fullmatch(
        text
    ) or VERSION_AUTHORITY_AFFECTED_CLAUSE.fullmatch(text)
    if direct:
        if re.search(
            rf"{VERSION_FINITE_PREDICATE}|\b(?:{VERSION_STATE})\b",
            direct["versions"],
            re.I,
        ):
            raise EvidenceError(
                "ambiguous affected-version predicate",
                code="ambiguous_affected_version_clause",
                field="Affected Versions",
            )
        return VersionClause(
            "unaffected" if _version_assertion_is_negative(direct) else "affected",
            direct["versions"],
            True,
        )
    if VERSION_FIXED_INFORMATION_CLAUSE.fullmatch(text):
        return VersionClause("information", text)
    affected = VERSION_AFFECTED_CLAUSE.fullmatch(text)
    if affected:
        return VersionClause(
            "unaffected" if _version_assertion_is_negative(affected) else "affected",
            affected["versions"],
        )
    audience = VERSION_AUDIENCE_ASSERTION.fullmatch(text)
    if audience:
        if not VERSION_AUDIENCE_QUALIFIER.fullmatch(audience["audience"]):
            raise EvidenceError(
                "ambiguous affected-version audience",
                code="ambiguous_affected_version_audience",
                field="Affected Versions",
            )
        return VersionClause(
            "exception" if _version_assertion_is_negative(audience) else "audience",
            text,
        )
    recommendation = VERSION_RECOMMENDATION_CLAUSE.fullmatch(text)
    information = VERSION_INFORMATION_CLAUSE.fullmatch(text)
    # Only complete typed assertions above can establish a version state.
    # Advice may end with supported prepositional descriptions, but any other
    # state token is unclassified evidence, regardless of the preceding verb.
    # This deliberately rejects unknown grammar instead of treating it as
    # advice or an implicit release name.
    unclassified = (
        VERSION_DESCRIPTIVE_STATE.sub("", text)
        if recommendation or information
        else text
    )
    if re.search(rf"\b(?:{VERSION_STATE})\b", unclassified, re.I):
        raise EvidenceError(
            "ambiguous affected-version clause",
            code="ambiguous_affected_version_clause",
            field="Affected Versions",
        )
    if recommendation or information:
        # Known independent clauses were separated by _version_clauses. A
        # remaining structural boundary is ambiguous; never let the broad
        # advice/information tail swallow it based on a finite-verb vocabulary.
        if re.search(r"[;|—–]|\s/\s|\s-\s", text):
            raise EvidenceError(
                "ambiguous affected-version clause",
                code="ambiguous_affected_version_clause",
                field="Affected Versions",
            )
        return VersionClause(
            "recommendation" if recommendation else "information", text
        )
    if re.search(
        rf"\b(?:{VERSION_AUDIENCE}) (?:only\b|with\b).*{VERSION_FINITE_PREDICATE}",
        text,
        re.I,
    ):
        raise EvidenceError(
            "ambiguous affected-version audience predicate",
            code="ambiguous_affected_version_audience_predicate",
            field="Affected Versions",
        )
    # Recognizable clauses left inside a numeric fragment are not list entries.
    # Reuse the same grammar so an unknown separator cannot bypass role checks.
    if re.match(rf"(?:{VERSION_AUDIENCE}) of\b", text, re.I) or any(
        pattern.search(text)
        for pattern in (
            VERSION_AFFECTED_CLAUSE,
            VERSION_AUDIENCE_ASSERTION,
            VERSION_RECOMMENDATION_CLAUSE,
            VERSION_INFORMATION_CLAUSE,
        )
    ):
        raise EvidenceError(
            "ambiguous affected-version clause",
            code="ambiguous_affected_version_clause",
            field="Affected Versions",
        )
    return VersionClause("list", text)


def _cumulative_version_list(text: str, context: str = "") -> bool:
    """An update named by advice is not an implicit affected-release list.

    Use the same role decision for required fields and version collection.
    Context ends at this source occurrence. Advice can govern an update name
    on a following line, but cannot reach backward into preceding release rows.
    Complete version clauses keep later advice separate from list constraints.
    """
    if not re.search(CUMULATIVE_UPDATE_CUE, text, re.I):
        return False
    clauses = _version_clauses(text)
    # Explicit assertions own their role regardless of surrounding advice.
    # Context is needed only for implicit release names and wrapped targets.
    if any(
        clause.kind in {"affected", "unaffected", "audience", "exception"}
        for _, clause in clauses
    ):
        return True
    current = _plain(text)
    prior = _sentences(_plain(context or text))[-1].removesuffix(current)
    update = re.search(CUMULATIVE_UPDATE_CUE, current, re.I)
    advice = re.search(DETAIL_CUES["Recommended Actions"], current, re.I)
    if re.search(DETAIL_CUES["Recommended Actions"], prior, re.I) or (
        update and advice and advice.start() < update.start()
    ):
        return False
    if not re.search(r"\d|\bRTM\b", text, re.I):
        # A heading can introduce following rows; generic advice/information
        # does not establish a release list just by naming cumulative updates.
        return any(clause.kind == "list" for _, clause in clauses)
    included, excluded = _version_constraints(text)
    return bool(included or excluded)


VERSION_RANGE_QUALIFIER = re.compile(
    r"(?:(?:all|any|the|other)\s+)*(?:(?:versions?|releases?|builds?)\s+)?"
    r"(?:earlier|later|older|newer|higher|lower|above|below|before|after|prior|previous|subsequent|up|down|greater|less|lesser|onwards?|beyond|through|to)\b",
    re.I,
)


def _version_list_parts(text: str, *, attribution: bool = False) -> list[str]:
    """Retain grouped qualifiers while separating top-level release entries."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    closing: list[str] = []
    parts: list[str] = []
    separator_pattern = (
        r"\s*[,;:|—–]|\s+-(?=\s)|\s+(?:and|or|for)(?=\s)"
        if attribution
        else r"[,;]|\s+(?:and|or)\s+"
    )
    start = index = 0
    while index < len(text):
        char = text[index]
        if char in pairs:
            closing.append(pairs[char])
        elif char in pairs.values():
            if not closing or closing.pop() != char:
                raise EvidenceError(
                    "ambiguous affected-version grouping",
                    code="ambiguous_affected_version_grouping",
                    field="Affected Versions",
                )
        if not closing:
            separator = re.match(separator_pattern, text[index:], re.I)
            if separator:
                end = index + separator.end()
                parts.extend((text[start:index], text[index:end]))
                start = index = end
                continue
        index += 1
    if closing:
        raise EvidenceError(
            "ambiguous affected-version grouping",
            code="ambiguous_affected_version_grouping",
            field="Affected Versions",
        )
    parts.append(text[start:])
    return parts


def _unversioned_release_name(text: str) -> bool:
    # Range words and audience phrases qualify releases; they never name one.
    return bool(text) and not (
        re.search(r"\d|\bRTM\b", text, re.I)
        or VERSION_RANGE_QUALIFIER.match(text)
        or re.match(rf"(?:{VERSION_AUDIENCE})\b", text, re.I)
    )


def _serial_release_group_end(parts: Sequence[str], start: int) -> int | None:
    """Return the versioned member closing an "A, B, and C 2.0" release group.

    Commas join unversioned release names only when "and"/"or", optionally
    after a serial comma, closes the series and its final member carries the
    version. Without that conjunction the commas may separate list entries.
    """
    if not _unversioned_release_name(parts[start].strip()):
        return None
    end = start
    while (
        end + 2 < len(parts)
        and parts[end + 1] == ","
        and _unversioned_release_name(parts[end + 2].strip())
    ):
        end += 2
    if end == start:
        return None
    if end + 4 < len(parts) and parts[end + 1] == "," and not parts[end + 2].strip():
        end += 2
    if (
        end + 2 < len(parts)
        and parts[end + 1].strip().casefold() in {"and", "or"}
        and re.search(r"\d|\bRTM\b", parts[end + 2], re.I)
    ):
        return end + 2
    return None


# All prose before a release group must form one of these introductions.
# Release names can contain any word, so a single preceding word cannot mark
# where a name starts; a cut inside a name leaves words no introduction matches.
# An article after the verb may belong to the name; retain it in the constraint.
VERSION_GROUP_INTRODUCTION = re.compile(
    r"(?:(?:(?:the|this|that|these|those|its|a|an)\s+)?"
    r"(?:flaws?|bugs?|vulnerabilit(?:y|ies)|issues?|weakness(?:es)?|defects?)"
    rf"|it|{CVE_ID_PATTERN.pattern})"
    r"\s+(?:affect(?:s|ed)?|impact(?:s|ed)?|include(?:s|d)?)",
    re.I,
)
VERSION_TRAILING_PREDICATE = re.compile(rf"\s+{VERSION_FINITE_PREDICATE}", re.I)


def _opens_with_release_group(text: str) -> bool:
    try:
        parts = _version_list_parts(text)
    except EvidenceError:
        return False
    return _serial_release_group_end(parts, 0) is not None


def _whole_release_group_in(entry: str, sentence: str) -> bool:
    """Match a release group only as the complete constraint a prose source states.

    A token-bounded substring can start inside the opening release name or stop
    before a range bound. Without a list cue, the sentence must begin with the
    group or with a recognized introduction ("The flaw impacts"), and the group
    must run through every range or audience qualifier the source attaches, up
    to any following predicate.
    """
    entry, sentence = _plain(entry), _plain(sentence)
    for match in re.finditer(rf"(?<![^\s,;()\[\]{{}}\"']){re.escape(entry)}", sentence):
        tail = re.match(r"[^\s,;()\[\]{}\"']*", sentence[match.end() :])
        before = sentence[: match.start()].rstrip()
        if (tail and tail.group().strip(".!?:")) or (
            before and not VERSION_GROUP_INTRODUCTION.fullmatch(before)
        ):
            continue
        try:
            parts = _version_list_parts(sentence[match.start() :])
        except EvidenceError:
            continue
        end = _serial_release_group_end(parts, 0)
        if end is None:
            continue
        for index in range(end + 2, len(parts), 2):
            fragment = parts[index].strip()
            if fragment and not (
                VERSION_RANGE_QUALIFIER.match(fragment)
                or VERSION_AUDIENCE_QUALIFIER.fullmatch(fragment)
            ):
                break
            if fragment:
                end = index
        # The constraint ends before a predicate following its last version.
        last = parts[end]
        versions = list(re.finditer(r"\d|\bRTM\b", last, re.I))
        predicate = VERSION_TRAILING_PREDICATE.search(
            last, versions[-1].end() if versions else 0
        )
        constraint = (
            "".join(parts[:end]) + last[: predicate.start() if predicate else None]
        )
        if len(match.group()) >= len(constraint.rstrip(" .!?")):
            return True
    return False


def _version_list_entries(text: str) -> list[str]:
    """Split constraints without detaching range tails or product names."""
    parts = _version_list_parts(text)
    entries: list[str] = []
    pending = ""
    pending_index = consumed = 0
    for index in range(0, len(parts), 2):
        entry = parts[index].strip()
        if index < consumed or not entry:
            continue
        if pending:
            separator = parts[index - 1].strip().casefold()
            # Only a series that opens the constraint, starting from a single
            # release name, can be one group; later commas stay ambiguous.
            end = (
                _serial_release_group_end(parts, pending_index)
                if separator == ","
                and not entries
                and pending == parts[pending_index].strip()
                else None
            )
            if end is not None:
                # Keep the group's exact source text, including its commas.
                entry = "".join(parts[pending_index : end + 1]).strip()
                consumed = end + 1
            elif separator not in {"and", "or"}:
                raise EvidenceError(
                    "ambiguous affected-version continuation",
                    code="ambiguous_affected_version_continuation",
                    field="Affected Versions",
                )
            else:
                entry = pending + parts[index - 1] + entry
            pending = ""
        qualifier = VERSION_RANGE_QUALIFIER.match(entry)
        if entries and (qualifier or VERSION_AUDIENCE_QUALIFIER.fullmatch(entry)):
            entries[-1] += parts[index - 1] + entry
        elif not re.search(r"\d|\bRTM\b", entry, re.I):
            pending = entry
            pending_index = index
        else:
            entries.append(entry)
    if pending:
        raise EvidenceError(
            "ambiguous affected-version continuation",
            code="ambiguous_affected_version_continuation",
            field="Affected Versions",
        )
    return entries


def _version_clauses(text: str) -> list[tuple[str, VersionClause]]:
    """Share complete clause classification between list detection and collection."""
    if text == ABSENT:
        return []
    parts = re.split(
        r"((?:[,;—–]|\s+-\s+)\s*(?:(?:and|or|but)\s+)?|\s+(?:and|or|but)\s+)"
        rf"(?=(?:{VERSION_AUDIENCE}|(?:(?:further|more) )?(?:details|information)|versions?|releases?|builds?|NVD|v?\d)\b)",
        text.strip().rstrip("."),
        flags=re.I,
    )
    clauses = [("", parts[0])]
    for index in range(1, len(parts), 2):
        separator, candidate = parts[index : index + 2]
        if any(
            pattern.fullmatch(candidate.strip())
            for pattern in (
                VERSION_AFFECTED_CLAUSE,
                VERSION_AUDIENCE_ASSERTION,
                VERSION_RECOMMENDATION_CLAUSE,
                VERSION_INFORMATION_CLAUSE,
                VERSION_DIRECT_AFFECTED_CLAUSE,
                VERSION_AUTHORITY_AFFECTED_CLAUSE,
                VERSION_FIXED_INFORMATION_CLAUSE,
            )
        ):
            clauses.append((separator, candidate))
        else:
            # An audience restriction is part of the complete constraint.
            prefix, previous = clauses[-1]
            clauses[-1] = (prefix, previous + separator + candidate)
    return [
        (separator, _version_clause(value.strip()))
        for separator, value in clauses
        if value.strip()
    ]


def _version_constraints(
    text: str, *, require_affected: bool = False, explicit_owner: bool = True
) -> tuple[list[str], list[str]]:
    """Retain separate affected and explicitly excluded constraint sets."""
    entries: list[str] = []
    exclusions: list[str] = []
    for separator, clause in _version_clauses(text):
        if clause.requires_explicit_owner and not explicit_owner:
            raise EvidenceError(
                "version predicate lacks explicit subject ownership",
                code="unowned_version_evidence",
                field="Affected Versions",
            )
        if require_affected and clause.kind not in {"affected", "audience", "list"}:
            raise EvidenceError(
                "Affected Versions contains a non-affected clause",
                code="non_affected_version_clause",
                field="Affected Versions",
            )
        if clause.kind in {"affected", "list"}:
            entries.extend(_version_list_entries(clause.text))
        elif clause.kind == "audience":
            if not entries:
                raise EvidenceError(
                    "ambiguous affected-version audience",
                    code="ambiguous_affected_version_audience",
                    field="Affected Versions",
                )
            entries[-1] += separator + clause.text
        elif clause.kind == "unaffected":
            exclusions.extend(_version_list_entries(clause.text))
        elif clause.kind == "exception":
            exclusions.append(clause.text)
    return entries, exclusions


def _version_entries(text: str) -> list[str]:
    """Validate the report field without dropping any non-affected clauses."""
    return _version_constraints(text, require_affected=True)[0]


def _complete_version_predicate(text: str) -> bool:
    """A finite assertion is complete; it does not introduce an open list."""
    cue = _version_list_cue(text)
    if not cue:
        return False
    remainder = re.sub(
        r"^\s*(?:(?:are|is|include|includes)\b)?\s*[:=-]?\s*",
        "",
        text[cue.end :],
        flags=re.I,
    ).rstrip(". ")
    return any(
        clause.requires_explicit_owner for _, clause in _version_clauses(remainder)
    )


def _version_group_members(text: str) -> str:
    """Remove attribution members without inventing or duplicating connectors."""
    parts = _version_list_parts(text, attribution=True)
    retained: list[str] = []
    for index in range(0, len(parts), 2):
        member = parts[index]
        if not member.strip() or re.fullmatch(
            rf"(?:for\s+)?(?:{CVE_ID_PATTERN.pattern})", member.strip(), re.I
        ):
            continue
        if CVE_ID_PATTERN.search(member):
            raise EvidenceError(
                "ambiguous CVE attribution in version constraint",
                code="ambiguous_version_cve_attribution",
                field="Affected Versions",
            )
        if retained:
            retained.append(parts[index - 1])
        retained.append(member)
    return "".join(retained).strip()


def _version_attribution_groups(text: str) -> str:
    """Normalize nested qualifier groups while preserving their boundaries."""
    if not CVE_ID_PATTERN.search(text):
        return text
    pairs = {"(": ")", "[": "]", "{": "}"}
    pieces: list[str] = []
    start = index = 0
    while index < len(text):
        if text[index] not in pairs:
            index += 1
            continue
        closing = [pairs[text[index]]]
        end = index + 1
        while closing and end < len(text):
            char = text[end]
            if char in pairs:
                closing.append(pairs[char])
            elif char in pairs.values():
                if closing.pop() != char:
                    raise EvidenceError(
                        "ambiguous affected-version grouping",
                        code="ambiguous_affected_version_grouping",
                        field="Affected Versions",
                    )
            end += 1
        if closing:
            raise EvidenceError(
                "ambiguous affected-version grouping",
                code="ambiguous_affected_version_grouping",
                field="Affected Versions",
            )
        original = text[index + 1 : end - 1]
        content = _version_attribution_groups(original)
        if CVE_ID_PATTERN.search(original):
            content = _version_group_members(content)
        pieces.append(text[start:index])
        if content.strip():
            pieces.append(text[index] + content + text[end - 1])
        start = index = end
    pieces.append(text[start:])
    return "".join(pieces)


def _version_source_text(text: str) -> str:
    """Remove attribution tags only after detail spans have established CVE scope."""
    if not CVE_ID_PATTERN.search(text):
        return text
    text = _version_attribution_groups(text)
    text = re.sub(
        rf"(?:\s*[,;:|—–-]\s*|\s+(?:for|and|or)\s+)?(?:{CVE_ID_PATTERN.pattern})",
        " ",
        text,
        flags=re.I,
    )
    text = text.strip(" \t.,;:|—–-")
    text = re.sub(r"\bfor\s*$", "", text, flags=re.I)
    return " ".join(text.split())


def _supported_version_text(entry: str, source: str) -> bool:
    """Match full source tokens, including unknown version suffix syntax."""
    source = _plain(source)
    for match in re.finditer(
        rf"(?<![^\s,;()\[\]{{}}\"']){re.escape(_plain(entry))}", source
    ):
        tail = re.match(r"[^\s,;()\[\]{}\"']*", source[match.end() :])
        if tail and not tail.group().strip(".!?:"):
            return True
    return False


def _rendered_text(tokens: Sequence[Token]) -> str:
    parts = []
    for token in tokens:
        if token.type in {"softbreak", "hardbreak"}:
            parts.append(" ")
        elif token.children:
            parts.append(_rendered_text(token.children))
        elif token.type in {"text", "code_inline"}:
            parts.append(token.content)
    return "".join(parts)


def _rendered_statements(text: str) -> list[ExploitationStatement]:
    # Check reader-visible Markdown text so emphasis/entities cannot split a
    # claim into a form that the evidence guard fails to recognize.
    blocks = []
    for token in _MARKDOWN_PARSER.parse(text):
        if token.type == "inline":
            blocks.append(_rendered_text(token.children or []))
        elif token.type in {"fence", "code_block"}:
            blocks.append(" ".join(token.content.split()))
    text = "\n".join(blocks)
    return [
        statement
        for sentence in _sentences(text)
        for statement in _statements(sentence)
    ]


def _positive_claim(text: str) -> bool:
    return any(statement.status == "active" for statement in _rendered_statements(text))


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


VENDOR_LINKS_FIELD = re.compile(
    r"^(?P<prefix>-[ \t]+\*\*Vendor Links(?:\*\*:|:\*\*)[ \t]*)(?P<value>[^\r\n]*)$",
    re.MULTILINE,
)
EMPTY_DETAIL_FIELD = re.compile(
    r"^(?P<prefix>-[ \t]+\*\*(?P<name>Exceptions|Recommended Actions)(?:\*\*:|:\*\*)[ \t]*)(?P<value>[^\r\n]*)$",
    re.MULTILINE,
)
CVE_IDS_FIELD_LINE = re.compile(
    r"^(?P<prefix>-[ \t]+\*\*CVE IDs?(?:\*\*:|:\*\*)[ \t]*)(?P<value>[^\r\n]*)(?:\r?\n|$)",
    re.MULTILINE,
)
ARTIFACT_FIELD_LINE = re.compile(
    r"^(?P<prefix>-[ \t]+\*\*(?P<name>Severity|Exploitation Status|Action|Exceptions|Recommended Actions|Vendor Links)(?:\*\*:|:\*\*)[ \t]*)(?P<value>[^\r\n]*)(?P<eol>\r?\n|$)",
    re.MULTILINE,
)
PARTIAL_CVE_RE = re.compile(r"\bCVE-\d{4}-\d{0,3}(?!\d)", re.IGNORECASE)
COMPLETE_CVE_RE = re.compile(r"^CVE-\d{4}-\d{4,}$", re.IGNORECASE)
UNICODE_DASH_RE = re.compile("[\u2010\u2011\u2012\u2013\u2014\u2212]")
CVE_PLACEHOLDERS = frozenset(
    {
        "none",
        "n/a",
        "na",
        "none assigned",
        "not assigned",
        "unassigned",
        "not applicable",
        "none stated",
        "not stated",
        "not stated in supplied sources",
        "pending",
        "tbd",
        "unknown",
        "not available",
        "no cve",
        "no cves",
        "no cve assigned",
    }
)
TRIAGE_ENUMS: dict[str, tuple[frozenset[str], str]] = {
    "Severity": (
        frozenset({"critical", "high", "medium", "low", "unknown"}),
        "unknown",
    ),
    "Exploitation Status": (
        frozenset({"active", "observed", "potential", "not_observed", "unknown"}),
        "unknown",
    ),
    "Action": (
        frozenset({"patch", "mitigate", "investigate", "monitor", "none"}),
        "none",
    ),
}
SEVERITY_WITH_NOTE_RE = re.compile(
    r"^(critical|high|medium|low|unknown)(?:\s*\([^)]*\)|\s*[-—–]\s*cvss\b.*)?$",
    re.IGNORECASE,
)


def _clean_inline_enum(value: str) -> str:
    cleaned = value.strip().rstrip(".,;").strip()
    while len(cleaned) >= 2 and (
        (cleaned.startswith("`") and cleaned.endswith("`"))
        or (cleaned.startswith("**") and cleaned.endswith("**"))
        or (cleaned.startswith("*") and cleaned.endswith("*"))
    ):
        if cleaned.startswith("**") and cleaned.endswith("**"):
            cleaned = cleaned[2:-2].strip()
        else:
            cleaned = cleaned[1:-1].strip()
        cleaned = cleaned.rstrip(".,;").strip()
    return cleaned


def _normalize_triage_value(name: str, raw: str) -> tuple[str, bool]:
    """Normalize unambiguous formatting slips; fall back conservatively if invalid."""
    allowed, fallback = TRIAGE_ENUMS[name]
    stripped = raw.strip()
    if stripped.casefold() in allowed:
        return stripped.casefold(), False
    cleaned = _clean_inline_enum(stripped).casefold()
    if name == "Exploitation Status" and cleaned in {"not observed", "not-observed"}:
        return "not_observed", True
    if cleaned in allowed:
        return cleaned, True
    if name == "Severity":
        note_match = SEVERITY_WITH_NOTE_RE.fullmatch(cleaned)
        if note_match:
            return note_match.group(1).casefold(), True
    return fallback, True


def _finding_slug(title: str) -> str:
    slug = normalize_heading_identity(title)
    if COMPLETE_CVE_RE.fullmatch(slug):
        return f"finding-{slug}"
    return slug


def _append_finding_lines(body: str, extra_lines: list[str]) -> str:
    if not extra_lines:
        return body
    stripped = body.rstrip("\r\n")
    trailing = body[len(stripped) :]
    prefix = "\n" if stripped else ""
    return stripped + prefix + "\n".join(extra_lines) + (trailing or "\n")


def sanitize_finding_artifact_fields(
    report: str,
    catalog: Mapping[str, ReportingSource],
    *,
    on_drop: Any = None,
) -> str:
    """Advisory-only deterministic normalization for finding contract fields.

    Runs before vendor-link sanitization and grouping so duplicate fields,
    omitted required fields, triage formatting slips, and placeholder/formatted
    CVE IDs cannot crash report artifact parsing. Never invents higher
    severity, exploitation claims, or CVE identifiers.
    """
    table = report_findings(report)
    if not table.has_section:
        return report
    replacements: list[tuple[int, int, str]] = []
    for row in table.rows:
        body = row.body
        changed = False

        def emit(
            code: str,
            message: str,
            field: str,
            *,
            expected: str | int | bool | None = True,
            observed: str | int | bool | None = False,
        ) -> None:
            if on_drop is None:
                return
            error = EvidenceError(
                message,
                code=code,
                field=field,
                expected=expected,
                observed=observed,
            )
            _identify(error, row, catalog)
            on_drop(error)

        # 1. Collapse duplicate detail/triage fields and normalize triage values.
        grouped_matches: dict[str, list[re.Match[str]]] = {}
        for match in ARTIFACT_FIELD_LINE.finditer(body):
            grouped_matches.setdefault(match["name"], []).append(match)

        body_edits: list[tuple[int, int, str]] = []
        for name, matches in grouped_matches.items():
            if name in {"Exceptions", "Recommended Actions", "Vendor Links"}:
                if len(matches) > 1:
                    changed = True
                    emit(
                        "duplicate_finding_field",
                        f"Duplicate {name} field",
                        name,
                    )
                    values: list[str] = []
                    for match in matches:
                        val = match["value"].strip()
                        if val and val != ABSENT and val not in values:
                            values.append(val)
                    merged = "; ".join(values) if values else ABSENT
                    eol = matches[0]["eol"]
                    body_edits.append(
                        (
                            matches[0].start(),
                            matches[0].end(),
                            f"- **{name}**: {merged}{eol}",
                        )
                    )
                    for extra in matches[1:]:
                        body_edits.append((extra.start(), extra.end(), ""))
                continue

            # Triage fields: Severity, Exploitation Status, Action.
            normalized_values = [
                _normalize_triage_value(name, match["value"]) for match in matches
            ]
            if len(matches) > 1:
                changed = True
                emit("duplicate_finding_field", f"Duplicate {name} field", name)
                distinct = list(dict.fromkeys(val for val, _ in normalized_values))
                chosen = distinct[0] if len(distinct) == 1 else TRIAGE_ENUMS[name][1]
                eol = matches[0]["eol"]
                body_edits.append(
                    (
                        matches[0].start(),
                        matches[0].end(),
                        f"- **{name}**: {chosen}{eol}",
                    )
                )
                for extra in matches[1:]:
                    body_edits.append((extra.start(), extra.end(), ""))
            else:
                chosen, altered = normalized_values[0]
                if altered:
                    changed = True
                    code = (
                        "unsupported_exploitation_status"
                        if name == "Exploitation Status"
                        else "detail_not_grounded"
                    )
                    emit(code, f"Normalized invalid {name} value", name)
                    eol = matches[0]["eol"]
                    body_edits.append(
                        (
                            matches[0].start(),
                            matches[0].end(),
                            f"- **{name}**: {chosen}{eol}",
                        )
                    )

        # 2. Normalize CVE IDs to the complete identifiers it names, or drop a line
        # that names none. A partial identifier may be a truncated real CVE, so
        # its line is left for artifact parsing to reject. Commentary is never
        # kept, and no identifier is added that the finding did not already state.
        cve_matches = list(CVE_IDS_FIELD_LINE.finditer(body))
        if len(cve_matches) == 1 and not PARTIAL_CVE_RE.search(
            UNICODE_DASH_RE.sub("-", cve_matches[0]["value"])
        ):
            cve_match = cve_matches[0]
            raw_cve = cve_match["value"].strip()
            eol = "\n" if cve_match.group(0).endswith("\n") else ""
            dashed = UNICODE_DASH_RE.sub("-", raw_cve)
            named = extract_cve_ids(dashed)
            stated = [cve for cve in named if COMPLETE_CVE_RE.fullmatch(cve)]
            if raw_cve and stated and len(stated) == len(named):
                canonical_cves = ", ".join(stated)
                if canonical_cves != raw_cve:
                    changed = True
                    emit(
                        "detail_not_grounded",
                        "Normalized CVE IDs formatting",
                        "CVE IDs",
                    )
                    body_edits.append(
                        (
                            cve_match.start(),
                            cve_match.end(),
                            f"- **CVE IDs**: {canonical_cves}{eol}",
                        )
                    )
            elif raw_cve and not named:
                changed = True
                cleaned_placeholder = _clean_inline_enum(raw_cve).casefold()
                emit(
                    "missing_detail_field",
                    (
                        "Dropped placeholder CVE IDs"
                        if cleaned_placeholder in CVE_PLACEHOLDERS
                        else "Dropped CVE IDs without a complete identifier"
                    ),
                    "CVE IDs",
                )
                body_edits.append((cve_match.start(), cve_match.end(), ""))

        if body_edits:
            for start, end, text in sorted(body_edits, reverse=True):
                body = body[:start] + text + body[end:]

        # 3. Insert omitted required triage or detail fields with conservative defaults.
        present = {match["name"] for match in ARTIFACT_FIELD_LINE.finditer(body)}
        missing_lines: list[str] = []
        for name, (_, default_value) in TRIAGE_ENUMS.items():
            if name not in present:
                changed = True
                emit("missing_detail_field", f"Missing {name}", name)
                missing_lines.append(f"- **{name}**: {default_value}")
        for name in ("Exceptions", "Recommended Actions", "Vendor Links"):
            if name not in present:
                changed = True
                emit("missing_detail_field", f"Missing {name}", name)
                missing_lines.append(f"- **{name}**: {ABSENT}")
        if missing_lines:
            body = _append_finding_lines(body, missing_lines)

        if changed:
            replacements.append((row.body_start, row.end, body))

    return table.render(replacements) if replacements else report


def disambiguate_duplicate_finding_slugs(
    report: str,
    catalog: Mapping[str, ReportingSource],
    *,
    on_drop: Any = None,
) -> str:
    """Advisory-only disambiguation for distinct findings that produce the same slug."""
    table = report_findings(report)
    if not table.has_section:
        return report
    seen: set[str] = set()
    replacements: list[tuple[int, int, str]] = []
    for row in table.rows:
        slug = _finding_slug(row.title)
        if not slug:
            continue
        if slug not in seen:
            seen.add(slug)
            continue
        suffix = 2
        candidate_title = f"{row.title} ({suffix})"
        candidate_slug = _finding_slug(candidate_title)
        while candidate_slug in seen:
            suffix += 1
            candidate_title = f"{row.title} ({suffix})"
            candidate_slug = _finding_slug(candidate_title)
        seen.add(candidate_slug)
        if on_drop is not None:
            error = EvidenceError(
                "Disambiguated duplicate finding heading",
                code="duplicate_finding_field",
                expected=True,
                observed=False,
            )
            _identify(error, row, catalog)
            on_drop(error)
        eol = "\n" if row.heading.endswith("\n") else ""
        replacements.append((row.start, row.body_start, f"### {candidate_title}{eol}"))
    return table.render(replacements) if replacements else report


def _has_indented_follower(body: str, line_end: int) -> bool:
    for line in body[line_end:].splitlines():
        if not line.strip():
            continue
        return indentation_columns(line) > 0
    return False


def sanitize_empty_finding_fields(
    report: str,
    catalog: Mapping[str, ReportingSource],
    *,
    on_drop: Any = None,
) -> str:
    """Advisory fallback for empty or punctuation-only finding detail/CVE fields.

    Replaces empty or punctuation-only Exceptions and Recommended Actions values
    with the explicit absence marker without inventing content, and omits an
    empty CVE IDs line on a finding that names no CVEs.
    """
    table = report_findings(report)
    replacements: list[tuple[int, int, str]] = []
    for row in table.rows:
        for match in EMPTY_DETAIL_FIELD.finditer(row.body):
            value = match["value"].strip()
            if has_meaningful_list_suffix(value) or _has_indented_follower(
                row.body, match.end()
            ):
                continue
            name = match["name"]
            error = EvidenceError(
                f"Missing {name}",
                code="missing_detail_field",
                field=name,
                expected=True,
                observed=False,
            )
            _identify(error, row, catalog)
            if on_drop is not None:
                on_drop(error)
            replacements.append(
                (
                    row.body_start + match.start(),
                    row.body_start + match.end(),
                    f"- **{name}**: {ABSENT}",
                )
            )
        if not row.cves:
            for match in CVE_IDS_FIELD_LINE.finditer(row.body):
                value = match["value"].strip()
                if has_meaningful_list_suffix(value) or _has_indented_follower(
                    row.body, match.end()
                ):
                    continue
                replacements.append(
                    (
                        row.body_start + match.start(),
                        row.body_start + match.end(),
                        "",
                    )
                )
    return table.render(sorted(replacements)) if replacements else report


def sanitize_vendor_links(
    report: str,
    catalog: Mapping[str, ReportingSource],
    *,
    on_drop: Any = None,
) -> str:
    """Drop invalid or unsupported vendor links from findings without dropping the finding.

    Valid, source-supported vendor links on the same finding are preserved. If no
    supported links remain, the field is replaced with the explicit absence marker.
    """
    table = report_findings(report)
    replacements: list[tuple[int, int, str]] = []
    for row in table.rows:
        keys = row.cited_keys
        links = {link for key in keys if key in catalog for link in catalog[key].links}
        for match in VENDOR_LINKS_FIELD.finditer(row.body):
            value = match["value"].strip()
            if value == ABSENT:
                continue
            if not value:
                if _has_indented_follower(row.body, match.end()):
                    continue
                error = EvidenceError(
                    "Missing Vendor Links",
                    code="missing_detail_field",
                    field="Vendor Links",
                    expected=True,
                    observed=False,
                )
                _identify(error, row, catalog)
                if on_drop is not None:
                    on_drop(error)
                replacements.append(
                    (
                        row.body_start + match.start(),
                        row.body_start + match.end(),
                        f"- **Vendor Links**: {ABSENT}",
                    )
                )
                continue
            entries = [entry.strip() for entry in value.split(";")]
            kept: list[str] = []
            changed = False
            for entry in entries:
                if not entry:
                    changed = True
                    error = EvidenceError(
                        "Unsupported vendor link",
                        code="invalid_vendor_link",
                        field="Vendor Links",
                        expected=True,
                        observed=False,
                    )
                    _identify(error, row, catalog)
                    if on_drop is not None:
                        on_drop(error)
                    continue
                try:
                    normalized = normalize_reporting_url(entry)
                except ReportingGroundingError:
                    changed = True
                    error = EvidenceError(
                        "Unsupported vendor link",
                        code="invalid_vendor_link",
                        field="Vendor Links",
                        expected=True,
                        observed=False,
                    )
                    _identify(error, row, catalog)
                    if on_drop is not None:
                        on_drop(error)
                    continue
                if normalized not in links:
                    changed = True
                    error = EvidenceError(
                        "Unsupported vendor link",
                        code="unsupported_vendor_link",
                        field="Vendor Links",
                        expected=True,
                        observed=False,
                    )
                    _identify(error, row, catalog)
                    if on_drop is not None:
                        on_drop(error)
                    continue
                if normalized not in kept:
                    kept.append(normalized)
            if changed:
                replacement = "; ".join(kept) if kept else ABSENT
                replacements.append(
                    (
                        row.body_start + match.start(),
                        row.body_start + match.end(),
                        f"- **Vendor Links**: {replacement}",
                    )
                )
    return table.render(replacements) if replacements else report


def validate_vendor_links(report: str, catalog: Mapping[str, ReportingSource]) -> None:
    """Every vendor link must be a supplied link of the finding's cited sources.

    This is source identity, not grounding, so advisory grounding still runs
    it for every finding. Strict validation applies the same rule in place.
    """
    for row in report_findings(report).rows:
        fields = row.fields()
        value = fields.get("Vendor Links", "").strip()
        if not value or value == ABSENT:
            continue
        keys = row.cited_keys
        links = {link for key in keys if key in catalog for link in catalog[key].links}
        code = None
        try:
            normalized = [
                normalize_reporting_url(entry.strip()) for entry in value.split(";")
            ]
        except ReportingGroundingError:
            code = "invalid_vendor_link"
        else:
            if any(entry not in links for entry in normalized):
                code = "unsupported_vendor_link"
        if code is not None:
            error = EvidenceError(
                "Unsupported vendor link",
                code=code,
                field="Vendor Links",
                expected=True,
                observed=False,
            )
            _identify(error, row, catalog)
            raise error


def _identify(
    error: EvidenceError, row: FindingRow, catalog: Mapping[str, ReportingSource]
) -> None:
    """Attach the rejected finding's bounded identity: index, scope and digest."""
    error.finding_index = row.index
    error.cves = row.cves
    error.source_keys = tuple(key for key in row.cited_keys if key in catalog)
    error.finding_sha256 = row.sha256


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
