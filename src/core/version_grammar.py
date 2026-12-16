"""Classify version clauses and preserve constraints, qualifiers and exclusions."""

from dataclasses import dataclass
import re
from typing import Literal, Sequence

from .cve import CVE_ID_PATTERN
from .evidence_diagnostics import EvidenceError
from .exploitation_statements import FINITE_PREDICATE_HEADS, _sentences
from .version_state import ABSENT

VERSION_LIST_CUE = r"\b(?:affected (?:versions?|releases?)|versions? (?:are )?(?:impacted|affected)|supported releases?)\b"
CUMULATIVE_UPDATE_CUE = r"\bcumulative updates?\b"
DETAIL_CUES = {
    "Affected Versions": VERSION_LIST_CUE,
    "Exceptions": r"\b(?:need(?:s)? no action|not (?:required|affected|impacted|vulnerable)|no longer (?:affected|impacted|vulnerable)|unaffected|exempt|does not allow|no customer action)\b",
    "Recommended Actions": r"\b(?:install (?:the )?(?:updates?|patch)|apply (?:the )?(?:fix|patch|update)|advised to|recommended to|(?:should|must) (?:install|apply|patch|upgrade|update)|restart (?:the )?service)\b",
}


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
