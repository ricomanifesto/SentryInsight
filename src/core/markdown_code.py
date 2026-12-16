"""Recognize code, escapes and HTML block boundaries before report validation."""

import re
from typing import Iterable

MARKDOWN_ESCAPE_PATTERN = re.compile(r"\\([!\"#$%&'()*+,\-./:;<=>?@\[\]^_`{|}~])")
LIST_ITEM_PATTERN = re.compile(r"^[ \t]{0,3}(?:[-+*]|\d+[.)])\s+")
NESTED_LIST_ITEM_PATTERN = re.compile(r"^[ \t]*(?:[-+*]|\d+[.)])\s+")
THEMATIC_BREAK_PATTERN = re.compile(r"^[ \t]{0,3}(?:[-*_][ \t]*){3,}$")
HTML_BLOCK_OPEN_PATTERN = re.compile(
    r"^<(?P<tag>[A-Za-z][A-Za-z0-9:-]*)(?:\s|>|/)",
    re.IGNORECASE,
)
HTML_BLOCK_CLOSE_PATTERN = re.compile(
    r"^</(?P<tag>[A-Za-z][A-Za-z0-9:-]*)\s*>",
    re.IGNORECASE,
)
VOID_HTML_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}


def strip_markdown_code(markdown: str) -> str:
    """Remove code regions before active-content validation."""
    without_block_code = strip_markdown_block_code(markdown)
    return strip_inline_code_spans(without_block_code)


def strip_markdown_block_code(markdown: str) -> str:
    """Remove Markdown code blocks while preserving inline code spans."""
    without_fenced_code = strip_fenced_code_blocks(markdown)
    return strip_indented_code_blocks(without_fenced_code)


def strip_fenced_code_blocks(markdown: str) -> str:
    lines = markdown.splitlines(keepends=True)
    output: list[str] = []
    index = 0
    html_block_stack: list[str] = []
    list_content_indent: int | None = None

    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        line_content = line.rstrip("\r\n")
        is_blank = not line_content.strip()
        is_indented = line_content.startswith(" ") or line_content.startswith("\t")

        max_fence_indent = (
            list_content_indent + 3 if list_content_indent is not None else 3
        )
        if not html_block_stack and (
            fence := parse_fence_opener(line, max_indent=max_fence_indent)
        ):
            index += 1
            while index < len(lines) and not is_fence_closer(
                lines[index],
                fence,
                max_indent=max_fence_indent,
            ):
                index += 1
            if index < len(lines):
                index += 1
            continue

        output.append(line)
        update_html_block_stack(stripped, html_block_stack)
        if (content_indent := list_item_content_indent(line_content)) is not None:
            list_content_indent = content_indent
        elif is_blank:
            pass
        elif not is_indented:
            list_content_indent = None
        index += 1

    return "".join(output)


def parse_fence_opener(line: str, max_indent: int = 3) -> str | None:
    stripped = line.lstrip(" \t")
    if indentation_columns(line) > max_indent:
        return None

    if stripped.startswith("```"):
        fence = stripped[: len(stripped) - len(stripped.lstrip("`"))]
        info = stripped[len(fence) :].strip()
        if "`" in info:
            return None
        return fence

    if stripped.startswith("~~~"):
        return stripped[: len(stripped) - len(stripped.lstrip("~"))]

    return None


def is_fence_closer(line: str, opener: str, max_indent: int = 3) -> bool:
    stripped = line.lstrip(" \t")
    if indentation_columns(line) > max_indent:
        return False

    fence_character = opener[0]
    closing_fence = stripped[: len(stripped) - len(stripped.lstrip(fence_character))]
    if len(closing_fence) < len(opener):
        return False

    return not stripped[len(closing_fence) :].strip()


def indentation_columns(line: str) -> int:
    columns = 0
    for character in line:
        if character == " ":
            columns += 1
        elif character == "\t":
            columns += 4 - (columns % 4)
        else:
            break
    return columns


def update_html_block_stack(stripped_line: str, stack: list[str]) -> None:
    for tag_type, tag in iter_html_tags(stripped_line):
        if tag_type == "close":
            if stack and stack[-1] == tag:
                stack.pop()
        elif tag not in VOID_HTML_TAGS:
            stack.append(tag)


def iter_html_tags(markup: str) -> Iterable[tuple[str, str]]:
    index = 0

    while index < len(markup):
        character = markup[index]
        if character != "<":
            index += 1
            continue

        tag_start = index + 1
        tag_type = "open"
        if tag_start < len(markup) and markup[tag_start] == "/":
            tag_type = "close"
            tag_start += 1

        if tag_start >= len(markup) or not markup[tag_start].isalpha():
            index += 1
            continue

        tag_end = tag_start
        while tag_end < len(markup) and (
            markup[tag_end].isalnum() or markup[tag_end] in ":-"
        ):
            tag_end += 1

        tag = markup[tag_start:tag_end].casefold()
        close_index = find_html_tag_close(markup, tag_end)
        if close_index == -1:
            index += 1
            continue

        tag_body = markup[tag_end:close_index].rstrip()
        if tag_type == "open" and tag_body.endswith("/"):
            tag_type = "selfclose"

        yield tag_type, tag
        index = close_index + 1


def find_html_tag_close(markup: str, start: int) -> int:
    quote: str | None = None
    index = start

    while index < len(markup):
        character = markup[index]
        if quote is not None:
            if character == quote:
                quote = None
        elif character in ("'", '"'):
            quote = character
        elif character == ">":
            return index

        index += 1

    return -1


def visual_columns(text: str) -> int:
    columns = 0
    for character in text:
        if character == "\t":
            columns += 4 - (columns % 4)
        else:
            columns += 1

    return columns


def list_item_content_indent(line: str) -> int | None:
    match = LIST_ITEM_PATTERN.match(line)
    if match is None:
        return None

    return visual_columns(line[: match.end()])


def strip_indented_code_blocks(markdown: str) -> str:
    lines = markdown.splitlines(keepends=True)
    output: list[str] = []
    previous_blank = True
    in_code_block = False
    list_content_indent: int | None = None
    html_block_stack: list[str] = []

    for line in lines:
        line_content = line.rstrip("\r\n")
        stripped = line_content.strip()
        is_blank = not line_content.strip()
        is_indented = line_content.startswith("    ") or line_content.startswith("\t")
        line_indent = indentation_columns(line_content)

        if html_block_stack:
            output.append(line)
            update_html_block_stack(stripped, html_block_stack)
            previous_blank = False
            in_code_block = False
            continue

        if (
            is_indented
            and list_content_indent is not None
            and line_indent >= list_content_indent + 4
            and (previous_blank or in_code_block)
        ):
            in_code_block = True
            previous_blank = False
            continue

        if is_indented and list_content_indent is not None:
            output.append(line)
            previous_blank = False
            in_code_block = False
            continue

        if is_indented and (previous_blank or in_code_block):
            in_code_block = True
            previous_blank = False
            continue

        if starts_html_block(stripped):
            output.append(line)
            update_html_block_stack(stripped, html_block_stack)
            previous_blank = False
            in_code_block = False
            continue

        if is_blank:
            output.append(line)
            previous_blank = True
            continue

        output.append(line)
        previous_blank = False
        in_code_block = False
        list_content_indent = list_item_content_indent(line_content)

    return "".join(output)


def strip_inline_code_spans(markdown: str) -> str:
    lines = markdown.splitlines(keepends=True)
    output: list[str] = []
    html_block_stack: list[str] = []

    for line in lines:
        stripped = line.strip()
        if html_block_stack or starts_html_block(stripped):
            output.append(line)
            update_html_block_stack(stripped, html_block_stack)
            continue

        output.append(strip_inline_code_spans_in_text(line))

    return "".join(output)


def strip_inline_code_spans_in_text(markdown: str) -> str:
    output: list[str] = []
    index = 0
    inside_html_tag = False
    html_quote: str | None = None

    def starts_html_tag(position: int) -> bool:
        if position + 1 >= len(markdown):
            return False

        next_character = markdown[position + 1]
        return next_character.isalpha() or next_character in "/!?"

    def append_and_track_html(characters: str, source_index: int | None = None) -> None:
        nonlocal inside_html_tag, html_quote
        for offset, character in enumerate(characters):
            output.append(character)
            if inside_html_tag:
                if html_quote:
                    if character == html_quote:
                        html_quote = None
                elif character in ('"', "'"):
                    html_quote = character
                elif character == ">":
                    inside_html_tag = False
            elif (
                character == "<"
                and source_index is not None
                and starts_html_tag(source_index + offset)
            ):
                inside_html_tag = True

    def is_escaped(position: int) -> bool:
        backslash_count = 0
        cursor = position - 1
        while cursor >= 0 and markdown[cursor] == "\\":
            backslash_count += 1
            cursor -= 1
        return bool(backslash_count % 2)

    def find_closing_delimiter(delimiter: str, start: int) -> int:
        search_index = start
        while True:
            candidate = markdown.find(delimiter, search_index)
            if candidate == -1:
                return -1

            previous_is_backtick = candidate > 0 and markdown[candidate - 1] == "`"
            next_index = candidate + len(delimiter)
            next_is_backtick = (
                next_index < len(markdown) and markdown[next_index] == "`"
            )
            if (
                not previous_is_backtick
                and not next_is_backtick
                and not is_escaped(candidate)
            ):
                return candidate

            search_index = candidate + 1

    def is_fence_like_opener(position: int, delimiter_length: int) -> bool:
        if delimiter_length < 3:
            return False

        line_start = markdown.rfind("\n", 0, position) + 1
        prefix = markdown[line_start:position]
        return len(prefix) <= 3 and prefix.strip(" \t") == ""

    while index < len(markdown):
        if markdown[index] != "`" or inside_html_tag or is_escaped(index):
            append_and_track_html(markdown[index], index)
            index += 1
            continue

        delimiter_length = 1
        while (
            index + delimiter_length < len(markdown)
            and markdown[index + delimiter_length] == "`"
        ):
            delimiter_length += 1

        if is_fence_like_opener(index, delimiter_length):
            append_and_track_html("`" * delimiter_length, index)
            index += delimiter_length
            continue

        delimiter = "`" * delimiter_length
        closing_index = find_closing_delimiter(delimiter, index + delimiter_length)
        if closing_index == -1:
            append_and_track_html(delimiter, index)
            index += delimiter_length
            continue

        index = closing_index + delimiter_length

    return "".join(output)


def normalize_markdown_escapes(markdown: str) -> str:
    """Resolve Markdown punctuation escapes before rendered-content checks."""
    return MARKDOWN_ESCAPE_PATTERN.sub(r"\1", markdown)


def find_closing_inline_code_delimiter(
    markdown: str, delimiter: str, start: int
) -> int:
    cursor = start
    while True:
        delimiter_index = markdown.find(delimiter, cursor)
        if delimiter_index == -1:
            return -1
        if not has_odd_backslash_escape(markdown, delimiter_index):
            return delimiter_index
        cursor = delimiter_index + len(delimiter)


def preserve_markdown_escaped_html(markdown: str) -> str:
    lines = markdown.splitlines(keepends=True)
    output: list[str] = []
    html_block_stack: list[str] = []

    for line in lines:
        stripped = line.strip()
        if html_block_stack or starts_html_block(stripped):
            output.append(line)
            update_html_block_stack(stripped, html_block_stack)
        else:
            output.append(preserve_markdown_escaped_html_in_text(line))

    return "".join(output)


def preserve_markdown_escaped_html_in_text(markdown: str) -> str:
    output: list[str] = []
    for index, character in enumerate(markdown):
        if character in "<>" and has_odd_backslash_escape(markdown, index):
            if output and output[-1] == "\\":
                output.pop()
            output.append("&lt;" if character == "<" else "&gt;")
        else:
            output.append(character)

    return "".join(output)


def has_odd_backslash_escape(markdown: str, position: int) -> bool:
    backslash_count = 0
    cursor = position - 1
    while cursor >= 0 and markdown[cursor] == "\\":
        backslash_count += 1
        cursor -= 1

    return bool(backslash_count % 2)


def starts_html_block(stripped_line: str) -> bool:
    return bool(
        HTML_BLOCK_OPEN_PATTERN.match(stripped_line)
        or HTML_BLOCK_CLOSE_PATTERN.match(stripped_line)
    )
