#!/usr/bin/env python3
"""
Read the answers from completed Word forms of the human rating. Makes no API call.

Each item must have exactly one of its three boxes (item<N>_si, _parcial, _no) marked. Items with
none or several are reported and left out of the answers.

Usage:
    python scripts/parse_rating_docx.py --out answers.json FORM.docx [FORM.docx ...]
"""

import argparse
import json
import os
import re
import zipfile
from xml.etree import ElementTree

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
W14 = "{http://schemas.microsoft.com/office/word/2010/wordml}"
TAG = re.compile(r"^item(\d+)_(si|parcial|no)$")
ANSWERS = {"si": "yes", "parcial": "partially", "no": "no"}


def read_form(path):
    with zipfile.ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read("word/document.xml"))
    marked, seen = {}, set()
    for block in root.iter(f"{W}sdt"):
        properties = block.find(f"{W}sdtPr")
        tag = properties.find(f"{W}tag") if properties is not None else None
        box = properties.find(f"{W14}checkbox") if properties is not None else None
        match = TAG.match(tag.get(f"{W}val", "")) if tag is not None else None
        if match is None or box is None:
            continue
        item = int(match.group(1))
        seen.add(item)
        if box.find(f"{W14}checked").get(f"{W14}val") in ("1", "true"):
            marked.setdefault(item, []).append(ANSWERS[match.group(2)])
    invalid = sorted(i for i in seen if len(marked.get(i, [])) != 1)
    return {i: v[0] for i, v in marked.items() if len(v) == 1}, invalid, len(seen)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("forms", nargs="+")
    args = parser.parse_args()
    result = {}
    for path in args.forms:
        answers, invalid, total = read_form(path)
        print(f"{os.path.basename(path)}: {len(answers)} of {total} items answered, invalid: {invalid}")
        result[os.path.basename(path)] = {"answers": {str(k): v for k, v in sorted(answers.items())}, "invalid": invalid}
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=1, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
