# Sarvam API contracts

Read on 24 December 2026 from the public documentation and the public OpenAPI file at
<https://docs.sarvam.ai/openapi/apis.json>. Prices, rate limits and the Document AI pages were read again on
25 December. No private or preview material was used.
[E001](../experiments/E001/report.md) confirmed the Chat and Prism contracts with live requests.
Document AI is unconfirmed.

## Endpoints used

| Adapter | Request |
| --- | --- |
| Chat | `POST /v2/chat/completions`, model `sarvam-105b` |
| Prism | `POST /v2/systemone`, model `sarvam-prism` |
| Document AI | `POST /doc-ai/v1/job/parse` |
| Document AI | `GET /doc-ai/v1/job/{job_id}/status` and `/results` |
| Translate | `POST /translate`, model `sarvam-translate:v1` |
| Language Identification | `POST /text-lid`, at most 1,000 characters. It gives a language and a script, or null, and no confidence score |

The host is `https://api.sarvam.ai`. Every request uses the `api-subscription-key` header.

## Error handling

| Response | Behaviour |
| --- | --- |
| 401, 403 | Halt everything. Chat and Prism return 403 for a bad key; Document AI returns 401 |
| 402, or 429 `seat_budget_exhausted_error` | Halt everything |
| 429, 500, 502, 503 | Retry up to `VERIDONE_MAX_RETRIES`, honouring `Retry-After` |
| Connection failure or connect timeout | Retry |
| Chat read timeout | The client does not retry, because the first request may have been billed. The notice page waits 25 seconds and asks once more |
| Prism or Document AI read timeout | Retry. Parse jobs send an `Idempotency-Key` |
| Other 4xx | Fail at once |

## List prices used

Pay-as-you-go, in rupees, excluding GST.

| Item | Price |
| --- | --- |
| Sarvam 105B input / cached input / output, per million tokens | 10 / 0.25 / 25 |
| Prism input, per million tokens | 4 |
| Document AI Parse, per page | 0.50 |
| Sarvam Translate, per 1,000 characters | 2 |
| Language Identification, per 1,000 characters | 0.35 |

Sarvam describes these as introductory **through the end of 2026**. If prices rise, the
budget guard under-counts until `clients/usage.py` is updated.

## Rate limits

Pay-as-you-go, per minute: 60 requests to Sarvam 105B, 120 to Prism, 200 Parse jobs. The E004 runner sends at most
55 and 105.

## Before the first live run

Confirm these, because the documents disagree or are silent. Checked items were settled by E001:

- [x] Prism price, checked on 2026-12-25: ₹4 per million input tokens, nothing for output.
- [ ] Other prices, the credit balance and hackathon terms. There is no documented balance endpoint.
- [ ] The `max_tokens` cap for the account. The guide lists 4096 on the Starter tier. The
      default is given as 2048 in one place and unlimited in another, so it is always sent.
- [x] That `sarvam-105b` returns several tool calls in one turn. The documented
      `parallel_tool_calls` text only says that `false` limits a turn to one call.
- [x] That tool schemas using `anyOf` and `pattern` are accepted.
- [x] That `usage` is present on tool-call responses. Reasoning tokens appear in
      `completion_tokens_details.reasoning_tokens`.
- [x] That responses carry an `x-request-id` header. The documentation does not mention it.
- [x] Thinking on `sarvam-105b` counts towards `max_tokens`. On the notice prompt, `low` and `null` both used all
      4,096 tokens on thinking and returned no text (2026-12-25). `"none"`, as `GET /v2/models` says, turns it off.
- [x] That Prism separates authorized from unauthorized actions (E002, 80 small cases).
- [ ] That Prism separates injected from ordinary tool content.
- [ ] That Parse results have the documented `documents`, `pages` and `blocks` shape.
