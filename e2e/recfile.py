"""Reading the simple records of a world file without recutils.

A deliberately small second implementation: comparing what recutils made of a
file with recutils itself would prove nothing.
"""

from __future__ import annotations


def read_records(text: str, kind: str) -> list[dict[str, str]]:
    """The records of one type, with outer white space stripped from values."""
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    section = name = ""
    text = text.replace("\\\n", "")  # such a line goes on in the next one
    for line in [*text.splitlines(), ""]:
        if line.startswith("#"):
            continue
        if line.startswith("%rec:"):
            section = line.split(":", 1)[1].strip()
        elif not line.strip():
            if current:
                records.append(current)
            current = {}
        elif section != kind or line.startswith("%"):
            continue
        elif line.startswith("+"):
            current[name] += "\n" + line[1:].removeprefix(" ")
        else:
            name, _, value = line.partition(":")
            current[name] = value.removeprefix(" ")
    return [{k: v.strip() for k, v in record.items()} for record in records]
