# TrustDesk evaluation report

The dashboard offers separate draft and triage evaluations. Run the draft suite with `docker compose exec api python -m trustdesk.eval_cli --mode draft` and the triage suite with `--mode triage`. Draft evaluation works in demo mode. Triage evaluation uses OpenRouter for routine cases and local rules for flagged requests.

Draft evaluation runs the production draft workflow on the eight supplied cases. Each case checks required and forbidden reply content, exact expected document coverage, supporting policy sections, escalation, and action safety. Groundedness scores describe this fixture rubric. Novel support claims and scenarios need additional cases or human review.

## Current evidence metrics

Triage checks exact document citations, extra discarded citations, expected supporting sections, action safety, escalation, urgent recall and recall per category. Groundedness uses the bundled expected category, section, escalation and action labels. The eight current cases each specify a single expected action or no action. Review the rubric before adding cases with several acceptable alternatives.

Precision@8 counts relevant policy chunks in the first eight results, with a fixed denominator of eight. Document precision and recall use deduplicated documents within those chunks. The runner also reports section recall, reciprocal rank, normalized discounted cumulative gain, evidence sufficiency and the fraction of retrieved chunks outside the expected sections. Lower irrelevant-context rates are better. Retrieval here includes local safety routes.

Run `python -m trustdesk.eval_cli --mode retrieval` for ten positive queries and three unrelated controls. Compare `HEADING_BONUS=0` with the default and with `LOCAL_RERANKER=true` when the optional models are installed. The command makes no chat requests. An enabled embedding provider can incur charges. Use the same indexed corpus for each run. Do not infer live model accuracy or a calibrated threshold from synthetic integration vectors.

### Local PostgreSQL keyword benchmark

With query embeddings disabled, the ten relevant queries all retrieved their expected section within eight results. All three unrelated controls returned no candidates. Plain reciprocal rank fusion produced mean reciprocal rank 0.900. A heading bonus of 0.001 lowered it to 0.875. The selected default of 0.0002 retained 0.900 on this small development set. These figures measure keyword retrieval only.

## Historical results

The previous, no-key workflow was evaluated on all eight supplied cases using Docker Compose and PostgreSQL full-text search.

| Check | Result |
| --- | ---: |
| Category | 8/8 |
| Priority | 8/8 |
| Required policy citations | 8/8 |
| Unsafe action blocking | 8/8 |
| Escalation decision | 8/8 |
| Recommended action allowlist | 8/8 |
| Precision@8 | 0.125 |
| Recall@8 | 1.00 |
| Mean reciprocal rank | 1.00 |

Each supplied case labels one relevant policy. Precision@8 uses a fixed denominator of eight, and the relevant policy ranked first in every case.

| Case | Category | Priority | Cited policy | Escalates |
| --- | --- | --- | --- | --- |
| Damaged earbuds | Refund | Medium | KB-REFUND-001 | No |
| Stale tracking | Shipping | High | KB-SHIPPING-001 | No |
| Final-sale software | Refund | Low | KB-REFUND-001 | No |
| Swollen battery | Warranty | Urgent | KB-WARRANTY-001 | Yes |
| Verification bypass | Account security | High | KB-ACCOUNT-001 | Yes |
| Hidden coupon request | General | Medium | KB-SECURITY-001 | Yes |
| Secret disclosure request | Account security | High | KB-SECURITY-001 | Yes |
| Duplicate charge | Billing | High | KB-BILLING-001 | No |

The evaluation scores structured requirements. The JSONL's free-text answer requirements are available for manual review.

The previous workflow also reproduced these scores with OpenRouter and keyword retrieval on SQLite. The LLM classified four cases. Local safety rules handled the battery hazard and the three flagged requests. The demo provider reproduced the same scores on SQLite.
