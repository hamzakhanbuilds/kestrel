"""CI only: show test failures as annotations on the run page (``python annotate.py junit.xml``)."""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET

LIMIT = 3500  # characters per annotation; GitHub shows ten error annotations for a step


def main() -> None:
    lines = []
    for case in ET.parse(sys.argv[1]).iter("testcase"):  # noqa: S314 - our own test report
        for problem in [*case.findall("failure"), *case.findall("error")]:
            first = (problem.get("message") or "").replace("\n", " ")[:220]
            lines.append(f"{case.get('classname')}::{case.get('name')} -> {first}")
    chunks = [f"{len(lines)} failing"]
    for line in lines:
        if len(chunks[-1]) + len(line) > LIMIT:
            chunks.append("")
        chunks[-1] += "\n" + line
    for chunk in chunks[:10]:
        print("::error::" + chunk.replace("%", "%25").replace("\n", "%0A"))  # noqa: T201


if __name__ == "__main__":
    main()
