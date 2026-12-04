# Open-access test corpus for the HUPEDCARE attribution evaluation

**These documents are published literature used as test material. They were not curated or reviewed for clinical use. This corpus is not clinical guidance.**

| File | Contents |
|---|---|
| `selection.csv` | Every candidate, with the decision and the reason for each exclusion |
| `corpus.txt` | Text of the included documents, with one source header per document |
| `ATTRIBUTION.csv` | Source, authors, journal, year, DOI, licence and adaptation of each document |
| `search/` | PubMed Central search of 2026-11-09 (query in `survey_pmc.py`) and screening scripts |
| `questions.json` | The 418 answerable and 185 near-miss questions, with the translations |
| `PREREGISTRATION.md` | Analysis plan, with its amendments |

SHA-256 of `corpus.txt`: `fd56b8230d2213cd99b18204e5c3f485dbed00b3cdeb74fa560a6be85ee7c5de`. SHA-256 of `questions.json`: `1cd45ba0f70c88ff22c3272ef264728ccb67478ab6862c9c20ec678c461b716c`.

The analysis plan was committed with the evaluation code on 2026-11-09, before any answer to the final question bank was generated, in the project's development history; this public copy was added on 2026-11-10. The evaluation code and model outputs are available from the authors on request.

111 articles are licensed CC BY (verified in each article's metadata). Text was extracted and split into passages, and tables, figures and reference lists were removed.

The WHO guideline is licensed CC BY-NC-SA 3.0 IGO, which differs from the other documents: it may not be used commercially, and adaptations must keep the same licence.
