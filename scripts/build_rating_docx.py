#!/usr/bin/env python3
"""
Write the Word form for the human rating from experiments/open_corpus_private/rating/items.json.

Each item has three clickable boxes, tagged item<N>_si, item<N>_parcial and item<N>_no, so the
answers can be read back from the returned files. Raters never see the method or the model.

Usage:
    python scripts/build_rating_docx.py --items items.json --out form.docx
"""

import argparse
import json

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_BREAK
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor

W14 = 'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml"'
FONT = "Arial"
HEADER_FILL = "DCE6F1"
OPTIONS = (("si", "Sí"), ("parcial", "Parcialmente"), ("no", "No"))
CONTACT = "Vicente García (garciavicente@uniovi.es)"
PASSAGE_EXAMPLE = (
    "In a trial of 120 children, a topical anaesthetic cream reduced venipuncture pain compared with placebo. "
    "No serious adverse events were reported."
)
EXAMPLES = (
    ("A topical anaesthetic cream reduced venipuncture pain in children compared with placebo.", "Sí", "El pasaje dice exactamente eso."),
    ("A topical anaesthetic cream reduced venipuncture pain and shortened the procedure.", "Parcialmente", "El alivio del dolor está en el pasaje, pero la duración del procedimiento no."),
    ("Oral sucrose reduced venipuncture pain in children.", "No", "El pasaje no habla de sacarosa oral."),
)
next_id = iter(range(1000, 100000))


def set_cell(cell, fill=None):
    properties = cell._tc.get_or_add_tcPr()
    if fill:
        properties.append(parse_xml(f'<w:shd {nsdecls("w")} w:val="clear" w:color="auto" w:fill="{fill}"/>'))


def keep_row_whole(row):
    row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))


def paragraph(container, text="", bold=False, size=10.5, after=4, keep=False, italic=False, color=None):
    p = container.add_paragraph()
    p.paragraph_format.space_after = Pt(after)
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.keep_with_next = keep
    if text:
        run = p.add_run(text)
        run.bold = bold
        run.italic = italic
        run.font.size = Pt(size)
        if color:
            run.font.color.rgb = RGBColor.from_string(color)
    return p


def first_paragraph(cell, text="", bold=False, size=10, keep=True):
    p = cell.paragraphs[0]
    p.paragraph_format.space_after = Pt(2)
    p.paragraph_format.keep_with_next = keep
    if text:
        run = p.add_run(text)
        run.bold = bold
        run.font.size = Pt(size)
    return p


def checkbox(p, tag, alias):
    p._p.append(parse_xml(
        f'<w:sdt {nsdecls("w")} {W14}><w:sdtPr><w:alias w:val="{alias}"/><w:tag w:val="{tag}"/><w:id w:val="{next(next_id)}"/>'
        '<w14:checkbox><w14:checked w14:val="0"/><w14:checkedState w14:val="2612" w14:font="MS Gothic"/>'
        '<w14:uncheckedState w14:val="2610" w14:font="MS Gothic"/></w14:checkbox></w:sdtPr><w:sdtContent><w:r>'
        '<w:rPr><w:rFonts w:ascii="MS Gothic" w:eastAsia="MS Gothic" w:hAnsi="MS Gothic" w:hint="eastAsia"/><w:sz w:val="26"/></w:rPr>'
        '<w:t>☐</w:t></w:r></w:sdtContent></w:sdt>'
    ))


def bullet(document, text):
    p = document.add_paragraph(style="List Bullet")
    p.paragraph_format.space_after = Pt(3)
    run = p.add_run(text)
    run.font.size = Pt(10.5)


def table(document, rows, widths):
    grid = document.add_table(rows=rows, cols=len(widths))
    grid.style = "Table Grid"
    grid.alignment = WD_TABLE_ALIGNMENT.CENTER
    grid.autofit = False
    for row in grid.rows:
        keep_row_whole(row)
        for cell, width in zip(row.cells, widths):
            cell.width = Cm(width)
    return grid


def instructions(document):
    paragraph(document, "¿Respalda el pasaje la frase?", bold=True, size=18, after=2)
    paragraph(document, "Valoración de frases y pasajes · HUPEDCARE", size=11, after=10, color="555555")
    name = paragraph(document, "Tu nombre: ", bold=True, after=12)
    name.add_run("______________________________")

    paragraph(document, "Qué hacemos", bold=True, size=12, after=3, keep=True)
    paragraph(document, "Estamos evaluando un asistente de inteligencia artificial que responde preguntas sobre dolor pediátrico y cita de dónde saca cada respuesta. Queremos saber si el texto citado respalda de verdad lo que dice el asistente. Tu valoración sirve para comprobar si un sistema automático lo juzga bien.", after=8)

    paragraph(document, "Qué te pedimos", bold=True, size=12, after=3, keep=True)
    paragraph(document, "Son 60 ítems en dos bloques de 30, con unos 30 minutos por bloque. Puedes hacerlos en momentos distintos. En cada ítem:", after=3)
    bullet(document, "Lee la frase y después el pasaje.")
    bullet(document, "Haz clic en una sola casilla: Sí, Parcialmente o No.")
    bullet(document, "Pasa al siguiente. No hace falta escribir nada.")

    paragraph(document, "", after=4)
    grid = table(document, 3, (3.2, 13.8))
    criteria = (
        ("Sí", "Todo lo que afirma la frase está en el pasaje, aunque sea con otras palabras."),
        ("Parcialmente", "Una parte de la frase está en el pasaje, pero otra parte no."),
        ("No", "El pasaje no dice lo que afirma la frase, o dice lo contrario."),
    )
    for row, (label, text) in zip(grid.rows, criteria):
        set_cell(row.cells[0], HEADER_FILL)
        first_paragraph(row.cells[0], label, bold=True, size=10.5, keep=False)
        first_paragraph(row.cells[1], text, size=10.5, keep=False)

    paragraph(document, "", after=6)
    paragraph(document, "Importante", bold=True, size=12, after=3, keep=True)
    bullet(document, "Juzga solo con lo que dice el pasaje. No uses tus conocimientos clínicos ni valores si la frase es correcta o está bien escrita.")
    bullet(document, "Algunos pasajes no tienen relación con la frase. Es intencionado: márcalo como corresponda.")
    bullet(document, "Si dudas, elige la opción que más se acerque y sigue. No hay que buscar nada fuera del documento.")
    bullet(document, "Hazlo por tu cuenta, sin comentar los ítems con la otra persona que valora.")
    bullet(document, f"Cuando termines, guarda el archivo y envíaselo a {CONTACT}.")

    paragraph(document, "", after=6)
    paragraph(document, "Ejemplo", bold=True, size=12, after=3, keep=True)
    p = paragraph(document, "Pasaje: ", bold=True, after=6, keep=True)
    run = p.add_run(PASSAGE_EXAMPLE)
    run.font.size = Pt(10)
    grid = table(document, len(EXAMPLES) + 1, (7.6, 2.5, 6.9))
    for cell, label in zip(grid.rows[0].cells, ("Frase", "Respuesta", "Por qué")):
        set_cell(cell, HEADER_FILL)
        first_paragraph(cell, label, bold=True, keep=False)
    for row, values in zip(grid.rows[1:], EXAMPLES):
        for n, (cell, value) in enumerate(zip(row.cells, values)):
            first_paragraph(cell, value, bold=n == 1, keep=False)


def item_table(document, item):
    grid = table(document, 3, (2.1, 14.9))
    number, sentence, passage = grid.rows
    merged = number.cells[0].merge(number.cells[1])
    set_cell(merged, HEADER_FILL)
    first_paragraph(merged, f"Ítem {item['id']}", bold=True, size=10.5)

    first_paragraph(sentence.cells[0], "Frase", bold=True)
    first_paragraph(sentence.cells[1], item["sentence"], bold=True)

    first_paragraph(passage.cells[0], "Pasaje", bold=True)
    blocks = [" ".join(b.split()) for b in item["passage"].split("\n\n") if b.strip()]
    first_paragraph(passage.cells[1], blocks[0], size=9.5)
    for block in blocks[1:]:
        extra = passage.cells[1].add_paragraph()
        extra.paragraph_format.space_after = Pt(2)
        extra.paragraph_format.keep_with_next = True
        extra.add_run(block).font.size = Pt(9.5)

    answer = grid.add_row()
    keep_row_whole(answer)
    merged = answer.cells[0].merge(answer.cells[1])
    p = first_paragraph(merged, "¿El pasaje respalda la frase?   ", bold=True, keep=False)
    for code, label in OPTIONS:
        checkbox(p, f"item{item['id']}_{code}", f"Ítem {item['id']}: {label}")
        run = p.add_run(f" {label}      ")
        run.font.size = Pt(10.5)
    spacer = paragraph(document, "", after=8)
    spacer.paragraph_format.keep_with_next = False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--items", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    with open(args.items, encoding="utf-8") as handle:
        items = json.load(handle)

    document = Document()
    document.settings.element.find(qn("w:zoom")).set(qn("w:percent"), "100")
    section = document.sections[0]
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    section.left_margin = section.right_margin = Cm(2)
    section.top_margin = section.bottom_margin = Cm(2)
    style = document.styles["Normal"]
    style.font.name = FONT
    style.font.size = Pt(10.5)
    style.element.rPr.rFonts.set(qn("w:eastAsia"), FONT)
    document.core_properties.title = "Valoración de frases y pasajes"
    document.core_properties.author = "HUPEDCARE"

    instructions(document)
    for block in (1, 2):
        heading = paragraph(document, "")
        heading.add_run().add_break(WD_BREAK.PAGE)
        paragraph(document, f"Bloque {block} de 2", bold=True, size=14, after=8, keep=True)
        for item in (i for i in items if i["block"] == block):
            item_table(document, item)
    paragraph(document, f"Fin. Gracias. Guarda el archivo y envíaselo a {CONTACT}.", bold=True, after=0)
    document.save(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
