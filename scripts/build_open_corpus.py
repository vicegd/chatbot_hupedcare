#!/usr/bin/env python3
"""
Build the open-access evaluation corpus from downloaded PMC articles and the WHO guideline.

Keeps article text only: title, abstract and body sections. Reference lists, tables, figures
and bibliographic citation markers are removed. Each document is written with the provenance
header the pipeline expects, and an attribution table records the source and licence of each one.
No model is called.

Usage:
    python -I scripts/build_open_corpus.py --selection selection.csv --raw raw --who who.pdf --out OUT_DIR
"""

import argparse
import csv
import hashlib
import os
import re
import sys
import xml.etree.ElementTree as ET

SKIPPED = {
    "table-wrap", "table-wrap-group", "fig", "fig-group", "supplementary-material", "graphic",
    "media", "ack", "fn-group", "ref-list", "app-group", "disp-formula", "disp-formula-group",
}
BLOCKS = {"p", "title", "sec", "list", "boxed-text", "list-item", "def-list", "def-item", "def"}
BACK_MATTER = re.compile(
    r"author.{0,3} contribution|funding|conflicts? of interest|competing interest|data availability|"
    r"availability of data|supplementary|ethic|publisher.s note|acknowledg|consent|abbreviations",
    re.I,
)
EMPTY_BRACKETS = re.compile(r"[\[(]\s*[,;:\-–—\s]*[\])]")
SPACE_BEFORE_PUNCT = re.compile(r"\s+([,.;:])")
NUMERIC_CITATION = re.compile(r"\s*\[\d+(?:\s*[,–-]\s*\d+)*\]")  # would be read as passage references
CONTENTS_LINE = re.compile(r"^.*-{5,}.*$\n?", re.M)
WHO_ID = "WHO-9789240017870"
WHO_SOURCE = "who_guidelines_management_chronic_pain_children_2020.pdf"
WHO_LICENCE = "https://creativecommons.org/licenses/by-nc-sa/3.0/igo/"
ADAPTATION = "Text extracted and split into passages; tables, figures and reference lists removed."


def local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def inline_text(element):
    """Text of an element without skipped children or bibliographic citation markers."""
    parts = [element.text or ""]
    for child in element:
        name = local(child.tag)
        citation = name == "xref" and child.get("ref-type") in ("bibr", "ref", None)
        if name not in SKIPPED and not citation:
            parts.append(inline_text(child))
        parts.append(child.tail or "")
    return "".join(parts)


def clean(text):
    text = NUMERIC_CITATION.sub("", " ".join(text.split()))
    for _ in range(2):
        text = EMPTY_BRACKETS.sub("", text)
    return SPACE_BEFORE_PUNCT.sub(r"\1", " ".join(text.split())).strip()


def blocks(element):
    """Paragraph-level strings in document order."""
    found = []
    for child in element:
        name = local(child.tag)
        if name in SKIPPED:
            continue
        if name == "sec":
            title = clean(inline_text(child.find("title"))) if child.find("title") is not None else ""
            if title and BACK_MATTER.search(title):
                continue
            found += blocks(child)
        elif name in ("title", "p"):
            text = clean(inline_text(child))
            if text:
                found.append(text)
        elif name in BLOCKS:
            found += blocks(child)
    return found


def article_record(path):
    root = ET.parse(path).getroot()
    meta = root.find("front/article-meta")
    title = clean(inline_text(meta.find("title-group/article-title")))
    ids = {a.get("pub-id-type"): a.text for a in meta.findall("article-id")}
    licences = sorted({
        value.strip() for lic in meta.iter("license") for item in lic.iter() for key, value in item.attrib.items()
        if key.endswith("href") and "creativecommons" in value
    } | {
        (item.text or "").strip() for lic in meta.iter("license") for item in lic
        if local(item.tag) == "license_ref" and "creativecommons" in (item.text or "")
    })
    if not licences or not all(re.search(r"licenses/by/\d", value) for value in licences):
        raise ValueError(f"{path}: not CC BY: {licences}")
    authors = [
        f"{name.findtext('surname')} {name.findtext('given-names') or ''}".strip()
        for contrib in meta.findall("contrib-group/contrib[@contrib-type='author']")
        for name in contrib.findall("name")
    ]
    abstract = [text for item in meta.findall("abstract") for text in blocks(item)]
    body = root.find("body")
    years = [date.findtext("year") for date in meta.findall("pub-date") if date.findtext("year")]
    return {
        "title": title, "doi": ids.get("doi", ""), "licence": licences[0], "authors": "; ".join(authors),
        "journal": (root.findtext("front/journal-meta/journal-title-group/journal-title") or "").strip(),
        "year": max(years) if years else "", "paragraphs": [title] + abstract + blocks(body),
    }


def who_record(path):
    from PyPDF2 import PdfReader

    pages = [page.extract_text() or "" for page in PdfReader(path).pages]
    text = "\n\n".join(pages)
    if "CC BY-NC-SA 3.0 IGO" not in " ".join(text.split()):
        raise ValueError("WHO licence statement not found in the PDF")
    text = NUMERIC_CITATION.sub("", CONTENTS_LINE.sub("", text))
    return {
        "title": "Guidelines on the management of chronic pain in children", "doi": "",
        "licence": WHO_LICENCE, "authors": "World Health Organization", "journal": "World Health Organization",
        "year": "2020", "paragraphs": [re.sub(r"[ \t]+", " ", re.sub(r"\n{3,}", "\n\n", text)).strip()],
    }


def source_name(title, identifier):
    slug = "_".join(re.findall(r"[a-z0-9]+", title.lower()))[:60].rstrip("_")
    return f"{slug}_{identifier.lower()}.txt"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--selection", required=True)
    parser.add_argument("--raw", required=True)
    parser.add_argument("--who", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    with open(args.selection, encoding="utf-8") as handle:
        included = [row["id"] for row in csv.DictReader(handle) if row["decision"] == "include"]

    documents = []
    for identifier in included:
        if identifier == WHO_ID:
            record = who_record(args.who)
            name = WHO_SOURCE
        else:
            record = article_record(os.path.join(args.raw, identifier + ".xml"))
            name = source_name(record["title"], identifier)
        text = "\n\n".join(record["paragraphs"])
        if "--- SOURCE:" in text or "[DB |" in text:
            raise ValueError(f"{identifier}: text contains a provenance marker")
        documents.append((identifier, name, record, text))

    os.makedirs(args.out, exist_ok=True)
    corpus = "\n\n".join(f"--- SOURCE: {name} ---\n{text}" for _, name, _, text in documents) + "\n"
    corpus_path = os.path.join(args.out, "corpus.txt")
    with open(corpus_path, "w", encoding="utf-8") as handle:
        handle.write(corpus)
    fields = ["source", "id", "title", "authors", "journal", "year", "doi", "licence", "adaptation"]
    with open(os.path.join(args.out, "ATTRIBUTION.csv"), "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for identifier, name, record, _ in documents:
            writer.writerow({
                "source": name, "id": identifier, "adaptation": ADAPTATION,
                **{key: record[key] for key in ("title", "authors", "journal", "year", "doi", "licence")},
            })

    lengths = sorted(len(text.split()) for *_, text in documents)
    print(f"documents {len(documents)}  words {sum(lengths)}  min {lengths[0]}  median {lengths[len(lengths) // 2]}  max {lengths[-1]}")
    print("short documents", [(i, len(t.split())) for i, _, _, t in documents if len(t.split()) < 1500])
    print("chars", len(corpus), "sha256", hashlib.sha256(corpus.encode()).hexdigest())
    return 0


if __name__ == "__main__":
    sys.exit(main())
