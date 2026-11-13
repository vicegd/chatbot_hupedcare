#!/usr/bin/env python3
"""
Sample translated questions and write a Word review form per language. Makes no API call.

Each form has 40 questions: 20 at random and 20 among those for which retrieval did not rank the
gold document first, shuffled so that the reviewer cannot tell them apart. A key.json with the
group of each question is written next to the forms and must not go to reviewers.

Usage:
    python scripts/build_translation_review.py --run LANGUAGE_RUN.json --out OUT_DIR
"""

import argparse
import json
import os
import random
import sys

from docx import Document
from docx.enum.section import WD_ORIENT
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(SCRIPT_DIR, "..")
sys.path.insert(0, SCRIPT_DIR)

import build_rating_docx as form  # noqa: E402

BANK = os.path.join(ROOT, "experiments", "open_corpus_private", "questions.json")
SEED = 20261109
PER_GROUP = 20
LANGUAGES = {"es": "Spanish", "pt": "Portuguese", "tr": "Turkish", "pl": "Polish"}
WIDTHS = (1.0, 8.2, 8.2, 3.3, 3.3, 1.7)
MEANING = (("yes", "Yes"), ("minor", "Minor difference"), ("no", "No"))
NATURAL = (("yes", "Yes"), ("odd", "Odd but clear"), ("no", "No"))
CONTACT = "Vicente García (garciavicente@uniovi.es)"


def sample(records, to_english, code):
    """Twenty questions at random and twenty, not already drawn, whose gold document was not ranked first."""
    rng = random.Random(f"{SEED}-{code}")
    ordered = sorted(records, key=lambda r: r["question"])
    drawn = rng.sample(ordered, PER_GROUP)
    taken = {r["question"] for r in drawn}
    missed = [r for r in ordered if r["sources"][0] != r["gold"] and r["question"] not in taken]
    items = [{"group": "random", "row": r} for r in drawn] + [{"group": "retrieval_missed", "row": r} for r in rng.sample(missed, PER_GROUP)]
    rng.shuffle(items)
    return [
        {"id": n, "group": i["group"], "english": to_english[i["row"]["question"]], "translation": i["row"]["question"], "gold": i["row"]["gold"]}
        for n, i in enumerate(items, 1)
    ], len(missed) + PER_GROUP - sum(r["sources"][0] == r["gold"] for r in drawn)


def options(cell, prefix, choices):
    first = True
    for code, label in choices:
        p = cell.paragraphs[0] if first else cell.add_paragraph()
        p.paragraph_format.space_after = form.Pt(0)
        form.checkbox(p, f"{prefix}_{code}", f"{prefix}: {label}")
        p.add_run(f" {label}").font.size = Pt(9)
        first = False


def write_form(items, language, path):
    document = Document()
    document.settings.element.find(qn("w:zoom")).set(qn("w:percent"), "100")
    section = document.sections[0]
    section.orientation = WD_ORIENT.LANDSCAPE
    section.page_width, section.page_height = Cm(29.7), Cm(21)
    section.left_margin = section.right_margin = Cm(2)
    section.top_margin = section.bottom_margin = Cm(1.8)
    style = document.styles["Normal"]
    style.font.name = form.FONT
    style.font.size = Pt(10)
    style.element.rPr.rFonts.set(qn("w:eastAsia"), form.FONT)
    document.core_properties.title = f"Translation review: {language}"
    document.core_properties.author = "HUPEDCARE"

    form.paragraph(document, f"Translation review: {language}", bold=True, size=18, after=2)
    form.paragraph(document, "HUPEDCARE · about 25 to 30 minutes", size=11, after=8, color="555555")
    name = form.paragraph(document, "Your name: ", bold=True, after=10)
    name.add_run("______________________________")
    form.paragraph(document, "What this is", bold=True, size=12, after=3, keep=True)
    form.paragraph(document, f"We tested an artificial intelligence assistant with questions on pediatric pain that were machine-translated from English into {language}. We need a native speaker to tell us whether those translations are good. You do not need to judge whether the content is clinically correct.", after=8)
    form.paragraph(document, "What to do", bold=True, size=12, after=3, keep=True)
    form.paragraph(document, f"There are {len(items)} questions. For each one, read the English question and its translation, then click one box in each column.", after=6)
    grid = form.table(document, 2, (5.0, 20.7))
    rows = (
        ("Same meaning?", "Yes: says the same. Minor difference: small change that would not alter the answer. No: asks something different, or an important term is wrong."),
        ("Natural?", "Yes: a native speaker with health training would ask it this way. Odd but clear: understandable, but sounds translated. No: hard to understand."),
    )
    for row, (label, text) in zip(grid.rows, rows):
        form.set_cell(row.cells[0], form.HEADER_FILL)
        form.first_paragraph(row.cells[0], label, bold=True, keep=False)
        form.first_paragraph(row.cells[1], text, keep=False)
    form.paragraph(document, "", after=6)
    form.paragraph(document, f"If you mark No under Same meaning, please write a correct translation in the last column or below the table with its number. Otherwise leave it empty. When you finish, save the file and send it to {CONTACT}.", after=10)

    grid = form.table(document, len(items) + 1, WIDTHS)
    grid.rows[0]._tr.get_or_add_trPr().append(parse_xml(f'<w:tblHeader {nsdecls("w")}/>'))
    for cell, label in zip(grid.rows[0].cells, ("No.", "English", language, "Same meaning?", "Natural?", "Fix")):
        form.set_cell(cell, form.HEADER_FILL)
        form.first_paragraph(cell, label, bold=True, size=9.5, keep=False)
    for row, item in zip(grid.rows[1:], items):
        cells = row.cells
        form.first_paragraph(cells[0], str(item["id"]), bold=True, size=9.5, keep=False)
        form.first_paragraph(cells[1], item["english"], size=9.5, keep=False)
        form.first_paragraph(cells[2], item["translation"], size=9.5, keep=False)
        options(cells[3], f"q{item['id']}_meaning", MEANING)
        options(cells[4], f"q{item['id']}_natural", NATURAL)
    document.save(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    with open(BANK, encoding="utf-8") as handle:
        bank = json.load(handle)
    with open(args.run, encoding="utf-8") as handle:
        run = json.load(handle)
    os.makedirs(args.out, exist_ok=True)
    key = {"seed": SEED, "run": os.path.basename(args.run), "languages": {}}
    for code, language in LANGUAGES.items():
        records = [r for r in run["records"] if r["repeat"] == 0 and r["group"] == "answerable" and r["language"] == code and r["method"] == "chunk"]
        to_english = {q[code]: q["question"] for q in bank["answerable"]}
        items, missed = sample(records, to_english, code)
        write_form(items, language, os.path.join(args.out, f"Translation_review_{language}.docx"))
        key["languages"][code] = {"retrieval_missed_pool": missed, "questions_total": len(records), "items": items}
        print(language, len(items), "missed pool", missed)
    with open(os.path.join(args.out, "key.json"), "w", encoding="utf-8") as handle:
        json.dump(key, handle, indent=1, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
