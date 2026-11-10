# Open-access test corpus for the HUPEDCARE attribution evaluation

**These documents are published literature used as test material. They were not curated or reviewed for clinical use. This corpus is not clinical guidance.**

| File | Contents |
|---|---|
| `selection.csv` | Every candidate, with the decision and the reason for each exclusion |
| `corpus.txt` | Text of the included documents, with one source header per document |
| `ATTRIBUTION.csv` | Source, authors, journal, year, DOI, licence and adaptation of each document |
| `raw/`, `raw_who/` | Downloaded PubMed Central XML and the WHO PDF |
| `results/` | Per-question results of the primary runs (gpt-4o-mini, Claude Haiku 5.5, Gemma 4 31B: English, languages, query translation), claim-level judge results and analyses, compressed with gzip |
| `search/` | PubMed Central search of 2026-11-09 (query in `survey_pmc.py`), screening scripts, candidate tables and the retraction check |

111 articles are licensed CC BY (verified in each article's metadata). Text was extracted and split into passages, and tables, figures and reference lists were removed.

The WHO guideline is licensed CC BY-NC-SA 3.0 IGO, which differs from the other documents: it may not be used commercially, and adaptations must keep the same licence.

To rebuild: `python -I scripts/build_open_corpus.py --selection experiments/open_corpus/selection.csv --raw experiments/open_corpus/raw --who experiments/open_corpus/raw_who/who.pdf --out experiments/open_corpus`
