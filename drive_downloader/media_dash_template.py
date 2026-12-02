"""Bounded, pure DASH URL-template substitution.

This module does not validate the resulting URL or perform network access.
"""

import re


MAX_INPUT_LENGTH = 16_384
MAX_OUTPUT_LENGTH = 16_384
MAX_FORMAT_WIDTH = 64
MAX_INTEGER = (1 << 63) - 1


class DASHTemplateError(ValueError):
    """Sanitized failure that never includes a template or substituted value."""


_TOKEN = re.compile(r"(RepresentationID|Bandwidth|Number|Time)(%0([0-9]+)d)?\Z")


def _integer(value: int | None) -> int:
    if type(value) is not int or not 0 <= value <= MAX_INTEGER:
        raise DASHTemplateError("dash_template_value")
    return value


def _check_text(value: str) -> None:
    if any(ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F for char in value):
        raise DASHTemplateError("dash_template_control")


def expand_template(
    template: str,
    *,
    representation_id: str | None = None,
    bandwidth: int | None = None,
    number: int | None = None,
    time: int | None = None,
) -> str:
    """Substitute DASH identifiers once, with strict resource and syntax bounds."""
    if type(template) is not str or len(template) > MAX_INPUT_LENGTH:
        raise DASHTemplateError("dash_template_input")
    _check_text(template)

    values = {
        "RepresentationID": representation_id,
        "Bandwidth": bandwidth,
        "Number": number,
        "Time": time,
    }
    if representation_id is not None:
        if (type(representation_id) is not str or
                len(representation_id) > MAX_INPUT_LENGTH):
            raise DASHTemplateError("dash_template_value")
        _check_text(representation_id)
    for name in ("Bandwidth", "Number", "Time"):
        if values[name] is not None:
            values[name] = _integer(values[name])

    output: list[str] = []
    output_length = 0

    def append(value: str) -> None:
        nonlocal output_length
        output_length += len(value)
        if output_length > MAX_OUTPUT_LENGTH:
            raise DASHTemplateError("dash_template_output")
        output.append(value)

    index = 0
    while index < len(template):
        if template[index] != "$":
            end = template.find("$", index)
            if end == -1:
                end = len(template)
            append(template[index:end])
            index = end
            continue

        if template.startswith("$$", index):
            append("$")
            index += 2
            continue

        end = template.find("$", index + 1)
        if end == -1:
            raise DASHTemplateError("dash_template_syntax")
        match = _TOKEN.fullmatch(template[index + 1:end])
        if match is None:
            raise DASHTemplateError("dash_template_syntax")
        name, format_tag, width_text = match.groups()
        value = values[name]
        if value is None:
            raise DASHTemplateError("dash_template_missing")
        if name == "RepresentationID":
            if format_tag is not None:
                raise DASHTemplateError("dash_template_format")
            replacement = value
        else:
            if format_tag is None:
                replacement = str(value)
            else:
                if len(width_text) > 2:
                    raise DASHTemplateError("dash_template_format")
                width = int(width_text)
                if width > MAX_FORMAT_WIDTH:
                    raise DASHTemplateError("dash_template_format")
                replacement = f"{value:0{width}d}"
        append(replacement)
        index = end + 1
    return "".join(output)
