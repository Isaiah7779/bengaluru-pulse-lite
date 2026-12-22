# Ask assistant: retrieval-augmented generation with Claude

Status: implemented on branch `claude/ask-claude-rag` (December 2026). Supersedes the
"no production LLM" decision (D2) in ADR-0001 for answer *writing* only: retrieval,
safety, scope, intent routing and the facts lane are unchanged and still decide what
may be said.

## Pipeline

```
question
  → safety rules (assistant/safety.py)            refusal → fixed text, Claude never called
  → intent rules (assistant/intent.py)
  → scope check (assistant/scope.py, frozen)      out of scope → fixed text
  → evidence
       documentation: PostgreSQL full-text search → top 4 passages
       live facts:   TomTom readings, forecast registry, Open-Meteo → verified fact lines
  → rules answer (extractive sentences / facts lines, as before)
  → Claude composer (assistant/llm.py)             only if ANTHROPIC_API_KEY is set
       sources sent as numbered data blocks (D1.., F1..), question with e-mail/phone masked
       structured JSON reply: answer, cited_sources, sources_cover_question
       checks: every number appears in the sources; every [Dn]/[Fn] was sent
  → answer shown: Claude's (answer_mode "ai") or the rules answer (answer_mode "rules",
    fallback_reason says why)
```

The rules answer is always computed first, so a Claude failure never costs the user an
answer.

## When the rules answer is shown instead

| fallback_reason | meaning |
|---|---|
| `ai_not_configured` | no `ANTHROPIC_API_KEY` on the server |
| `daily_user_limit` / `daily_global_limit` | today's Claude budget is used up |
| `timeout` / `api_error` | Claude did not answer in time or the call failed |
| `stop_refusal`, `stop_max_tokens`, `stop_schema_enforcement_failed` | no usable reply |
| `bad_output` | the reply was not the expected JSON |
| `ungrounded_number` | Claude wrote a number that is not in the sources |
| `unknown_source` | Claude cited a source that was not sent |
| `no_evidence` | nothing was retrieved to write from |

Refusals (safety, scope, "no live data", "no forecast model") never reach Claude.

## Safety and privacy

* The key is read on the server only (`ANTHROPIC_API_KEY`, Render environment). It is not
  in the code, GitHub, the frontend or logs. `/health/ready` reports only whether it is set.
* Sent to Claude: the cleaned question with e-mail addresses and phone numbers masked, the
  retrieved passages and the verified fact lines. Never a user name, e-mail or id.
* Prompt injection: safety rules block override phrasing before retrieval; passages are
  sanitised (`safety.sanitize_passage`), angle brackets are escaped, and the system prompt
  tells Claude that sources and question are data, not instructions.
* Grounding: the number check is the same rule as RAG_SAFETY.md §2 rule 1, now applied to
  Claude's text. Numbers that appear only in the question are not accepted as evidence.

## Limits and cost

| setting | default | |
|---|---|---|
| `ASSISTANT_LLM_MODEL` | `claude-opus-5-6` | `claude-haiku-5-5` is about 40× cheaper and faster |
| `ASSISTANT_LLM_EFFORT` | `low` | short grounded answers do not need more |
| `ASSISTANT_LLM_TIMEOUT_SECONDS` | 20 | no retries: the rules answer is the retry |
| `ASSISTANT_LLM_DAILY_PER_USER` | 20 | counted per keyed hash of the user id |
| `ASSISTANT_LLM_DAILY_GLOBAL` | 200 | all users together |
| `ASSISTANT_LLM_ENABLED` | true | set false to switch Claude off without removing the key |

The existing 30-questions-per-10-minutes limit still applies. Counters live in
`assistant_llm_usage` (migration 0005); failed calls count too.

Rough cost per question on Claude Opus 5.6 ($4 / $20 per million input / output tokens,
pricing page checked 22 Dec 2026): about 2,000 to 3,500 input tokens and 300 to 800
output tokens, so roughly 1 to 3 US cents. 200 questions a day caps spend near $5 a day.
Claude Opus 5.6 needs the API organisation's default 30-day data retention.

## Evaluation

```
cd backend
python -m assistant.llm_eval --golden 20 --out ../docs/v3/eval/LLM_EVAL_RESULTS.md
```

Runs the demo questions plus 20 golden questions through the rules pipeline and through
Claude, with the same checks as the live API, and reports answer rate, fallbacks, golden
must-include terms, whether the expected document section was cited, latency, tokens and
cost. Without `ANTHROPIC_API_KEY` only the rules column runs and the report says so.

Rules column on SQLite (no key, 22 Dec 2026): 26/28 answered, golden must-include terms
21/23, expected section cited 17/20. Live-traffic questions report "no data" on an empty
local database; run against the production database for those.

Unit tests (`tests/test_assistant_llm.py`) use a fake Claude client: they prove the checks,
fallbacks, limits and privacy rules, not the quality of real answers.
