# Chatbot evaluation

Measures how well the GraphRAG chatbot finds the right plants (retrieval) and
how faithfully Gemini uses them (answers). Expected answers come straight from
`omani_ethno.db`, which is built from the approved consolidated CSV.

## Run

From `backend/`:

```bash
python eval/build_gold.py                      # regenerate gold_questions.json after the dataset changes
python eval/run_eval.py                        # retrieval only, local, no API key
python eval/run_eval.py --answers https://medplant-api-88mn.onrender.com   # + answer checks via a deployed backend
python eval/run_eval.py --answers local        # + answer checks locally (needs GEMINI_API_KEY)
```

Each run writes `eval/results/<timestamp>/report.md` and `results.json`.

## Gold set (300 questions)

| type | example | gold |
|---|---|---|
| condition_label | Which plants are used for fever? | plants linked to the condition |
| condition_synonym | Which plants help with stomachache? | same, phrased without the label |
| condition_lay | What herbs soothe an upset tummy? | same, everyday wording |
| condition_ar | ما النباتات المستخدمة لعلاج الحمّى؟ | same, in Arabic |
| plant_scientific | What is Ecbolium viride used for…? | that plant |
| plant_local / plant_local_ar | What is Thwaimah used for? | that plant (unique local names only) |
| compound | Which plants contain Aloe emodin? | plants containing it |
| family | Which plants belong to the Fabaceae family? | plants in the family |
| out_of_scope | Which plants treat COVID-19? | none, the reply should abstain |

Condition gold labels come from the keyword extraction in `data_loader.py`, so
they inherit its coverage. The chatbot reuses those same keywords as condition
synonyms, so `condition_synonym` scores are optimistic. `condition_lay` was
written by the same author as the synonym list, so treat it as a sanity check
rather than a blind test.

## Metrics

Retrieval, over the top 10 plants passed to the LLM: hit@1/3/10, MRR,
precision@10, recall@10 (out of `min(|gold|, 10)`), nDCG@10.

Answers, checked with rules rather than an LLM judge:

- **gold_coverage**: share of gold plants named in the reply
- **context_citation**: share of retrieved gold plants that the reply names
- **replies_with_ungrounded**: replies naming a dataset plant that was not retrieved
- **language_match**, **disclaimer**, and **abstention_oos** (for out-of-scope questions)

Plants are matched by scientific name (`Boswellia sacra` or `B. sacra`), so a
reply that names a plant only in Arabic is not counted.
