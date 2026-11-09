# Analysis plan: source attribution on the open-access corpus

Written on 2026-11-09, before any answer to the final question bank was generated. The commit that adds this file fixes the code and the plan. A second commit on the same day, also before any such answer, added the cost outcome, the claim-level judge and the human rating.

## Frozen inputs

| Input | Value |
|---|---|
| Corpus | corpus.txt, 112 English documents, SHA-256 fd56b8230d2213cd99b18204e5c3f485dbed00b3cdeb74fa560a6be85ee7c5de |
| Question bank | questions.json, 418 answerable and 185 near-miss questions, SHA-256 1cd45ba0f70c88ff22c3272ef264728ccb67478ab6862c9c20ec678c461b716c |
| Answer model | gpt-4o-mini-2024-07-18, temperature 0 |
| Retrieval | text-embedding-3-small, top 6, chunks of 1100 characters with overlap 200 |
| Languages | English; Spanish, Portuguese, Turkish and Polish as translated queries over the English corpus |

## Unit of analysis and primary outcome

The unit is one answerable English question, using its first complete run (repeat 0). The primary outcome is gold-source F1 over the distinct sources an answer cites: 0 if the gold source is not cited, otherwise 2p/(p+1), where p is 1 divided by the number of distinct cited sources.

An answer with no citation, an unparseable reply, or an abstention scores 0. Citation of a source that was not retrieved counts as a wrong source. No question is excluded after this point.

## Primary comparisons

Twelve paired comparisons of F1, each two-sided, corrected together with the Holm procedure at alpha 0.05:

1. document vs none
2. labels_only vs document
3. chunk vs document
4. chunk vs labels_only
5. chunk vs top_chunk
6. to 12. each of clean_prompt, numbered, json_claims, quote_first, posthoc_similarity, posthoc_llm and ablation vs chunk

Each comparison reports the mean paired difference, a sign-flip permutation test on question-level differences (10,000 permutations, seed 20261109), and a 95% bootstrap interval resampling gold documents (10,000 samples, same seed), because questions from one document are not independent.

A non-significant comparison is reported as inconclusive, not as equivalence. No method is declared best unless it differs significantly from the reference.

## Secondary outcomes (descriptive, no correction)

- Recall and precision of the gold source; exact McNemar test on recall for the twelve comparisons.
- Mean distinct sources cited, answers without citation, citations outside the retrieved sources, invalid references, unparseable replies, and verified quotes.
- Near-miss questions: share of answers with no citation and share judged as abstaining.
- False abstention on answerable questions.
- Cost: input tokens, output tokens, calls and USD per answer for each method, and the total cost of the study by stage, including pilots and failed runs.
- Stability: 50 randomly chosen answerable English questions, 5 runs each (seed 20261109): modal citation agreement, identical citations, identical text, and standard deviation of F1.

## Languages

After the English run, three methods are run in the four other languages: chunk, and the two methods with the highest English F1 among clean_prompt, numbered, json_claims, quote_first, posthoc_similarity, posthoc_llm and ablation. Ties are broken by higher precision. If fewer than two differ from each other, the order in this list decides.

For each language and method the analysis reports F1 and its paired difference from English, with the same interval method. These analyses are descriptive. The selection depends on English results, so English performance of the selected methods is not an unbiased estimate.

## Claim-level support (secondary)

F1 shows whether the right document was named, not whether it supports what the answer says. This is measured on the five analysed methods: document, labels_only, chunk, and the two methods selected for the other languages. For these methods, a language-model judge (gpt-4.1-mini-2025-04-14) assesses each claim against the passages of the cited source among those retrieved, on 100 randomly chosen answerable English questions (seed 20261109), for each model run. The two selected methods are ablation and clean_prompt, chosen by the rule above from the English run.

An answer's support is the share of its claims the judge finds supported. An answer is fully supported if that share is at least 0.8. Answers that abstain, have no citation, or have no claims score 0. A control tests claims from another question against each passage set, using the chunk method, to measure judge leniency.

Exploratory, added after the English F1 results were seen: top_chunk is scored on the answer written without labels (the one used by ablation), to test whether naming the first retrieved source is also enough at claim level. Its result does not enter any corrected comparison.

## Human rating (after the automatic results)

Nurses from the project rate sentences after the automatic results exist, under these rules, which are fixed before those results are seen:

- 120 items: 21 sentences for each of the five analysed methods (105 in total), sampled with seed 20261109 from cited sentences in primary English answers, in equal numbers across the models run, plus 15 control pairs joining a sentence to a passage from an unrelated answer.
- Each item shows one sentence and the passages of its cited source. The rater answers whether the passages support the sentence. Raters do not see the method or the model, and items are shuffled.
- Each item is rated independently by two nurses who read clinical English. Agreement is reported as Cohen's kappa with a bootstrap 95% interval. Disagreements stay in the data as not agreed; they are not resolved afterwards.
- Reported outcomes are the share supported per method among agreed items with a 95% interval, the acceptance of control pairs, and the sensitivity and specificity of the language-model judge against agreed human ratings.
- If human ratings contradict the automatic results, both are reported. The rating does not assess clinical accuracy.

## Query translation (added after the language results were seen)

Attribution was worse in Turkish and Polish, and the gold document reached the model less often. This second experiment tests one mitigation. It is reported as a separate study, designed after those results.

Each translated question is translated into English by the answer model for retrieval only. The model still receives the original question and answers it from the passages retrieved for the translation. The methods are chunk and top_chunk.

The primary outcome is the paired difference in F1 for chunk between this condition and the earlier language run, in each of the four languages, on the same questions. Each uses a sign-flip permutation test and a document bootstrap as above, corrected together with Holm at alpha 0.05. Secondary outcomes are the gold document at first rank and among the top 6, and F1 relative to English. The language run for comparison is run_20261109T120655Z.json.

## Replication with other models

Added on 2026-11-09, before any answer from these models was generated. Two further answer models are called through OpenRouter: anthropic/claude-haiku-5.5 (closed) and google/gemma-4-31b-it (open weights). Reasoning is disabled and temperature 0 is requested, although the provider may not apply it to every model. Retrieval, passages, prompts and the abstention judge are unchanged.

For each model: the full English run with all methods and the stability subset; chunk alone in the four other languages, because the retrieval step does not depend on the answer model; query translation with chunk and top_chunk, translated by that same model; and the claim-level judge on the same five methods and 100 questions. This replaces the language selection rule for these two models.

The twelve primary comparisons are repeated within each model, with Holm correction within that model, and reported as replications. The gpt-4o-mini results remain the primary analysis.

Deviation from the frozen parsing, made before these runs: Claude Haiku wraps JSON replies in a Markdown code block, so the parser now removes such a block. gpt-4o-mini replies were produced in JSON mode and are not affected.

Deviation during the replication runs: some google/gemma-4-31b-it calls did not finish, and two runs stalled in the structured-output methods. Calls through OpenRouter were therefore limited to 4,096 output tokens (the longest answer of any other method was about 3,600 characters). The limit applies to the final Gemma English run and to the Gemma language and query translation runs. The Claude Haiku runs and the gpt-4o-mini runs were made without it. In the final Gemma English run, 149 calls reached the limit (json_claims 19, quote_first 53, posthoc_llm 77). Replies that remained unparseable after the retries score 0 under the existing rule: 28 records (posthoc_llm 14, quote_first 12, json_claims 2).

Aborted runs, repeated under the run rules below: the Gemma English run was killed when the session that launched it closed, and its records were lost; the Claude Haiku language run was killed in the same way; and a first Claude Haiku English attempt failed. The next Gemma English run stalled. It was then resumed from its saved records to completion, which the run rules do not allow, and its operational counts and its final scores were seen. That run (run_20261109T161348Z) is excluded. The primary Gemma English run is run_20261109T170742Z, made from scratch afterwards with the same settings and sharing no records with it.

## Run rules

- Prompts, methods, parsing and metrics do not change after this commit. Any necessary deviation is reported with its reason.
- The first complete run is primary. If a run aborts, its partial records are not inspected and the run is repeated, and this is reported.
- Other models, if run, follow this plan and are reported as replications.
- Citation correctness by a language-model judge is not part of this plan. Any later use is exploratory.

## Disclosed before this plan

- Earlier results on a fictional corpus (86 answerable questions) motivated this study.
- A 20-question smoke test on that earlier bank compared the methods. It is not used here.
- The final pipeline was tested on 26 questions from a pilot bank over 5 documents, excluding every question also in the final bank. Only operational counts were inspected: no citation, invalid references, parse errors and tokens. Gold-source scores were not inspected.

## Known limitations

- Questions and translations are model-generated. Translations were not reviewed by native speakers when this plan was frozen.
- The corpus is published literature used as test material. It was selected by title and metadata.
- Each question has a single gold source. Questions also answered by another retrieved passage were removed, using a language-model check on the per-chunk index.
- This evaluation measures attribution behaviour, not clinical accuracy or safety.
