# Assistant intent routing and the facts lane

Status: implemented 2026-11-06 at the owner's request ("How's traffic in Whitefield?"
was answered with route-comparison passages from the documentation). No LLM is used.

## Problem

`POST /v1/assistant/ask` ran safety → scope → documentation retrieval for every
question. There was no intent step, so a live-traffic question that passed the scope
check was answered with whichever documentation passages matched "traffic" and the
place name best (ROUTING.md, RESULTS_AND_LIMITATIONS.md, USER_GUIDE.md).

## Pipeline now

safety (`assistant/safety.py`, unchanged) → intent (`assistant/intent.py`) → scope
(`assistant/scope.py`, frozen, unchanged) → facts lane (`assistant/facts.py`) or
documentation retrieval (unchanged).

| Intent | Example | Source | When data is missing |
|---|---|---|---|
| `live_traffic` | How's traffic in Whitefield? | Latest collected TomTom reading at the place's monitored point; if older than 40 min, one on-demand TomTom Flow request; published incidents within 2.5 km | `no_live_data` with the reason (no monitored point / not configured / request failed / reading too old). Documentation is never substituted. |
| `historical_traffic` | How was traffic in Whitefield yesterday? · What's traffic usually like at 6 pm in Indiranagar? | Collected readings in the window (yesterday in IST, last N days up to 30, last month; optional IST hour): mean, min, max, count, first and last observation time. Place-less questions rank monitored points. | `no_historical_data` when a point has fewer than 3 readings in the window |
| `traffic_trend` | Is traffic getting worse at Silk Board? | The current reading against the earliest collected reading 20 min to 2 h before it; a change under 5 percentage points is "roughly steady". Place-less questions count points that worsened or eased. Labelled "not a projection". | No trend without a current reading and an earlier one; `no_live_data` when there is nothing to show |
| `location_comparison` | Compare Whitefield and Electronic City · Which area has higher congestion? | Readings for each place, plus 7-day average of collected readings (labelled historical); place-less questions rank monitored points with a current collected reading | Says which place lacks a reading; no comparison is made |
| `traffic_prediction` | Predict congestion in Indiranagar | `forecasting.predictor.forecast_lookup()` (active, evaluated segment model only) | `prediction_unavailable`; explains that the V1 Random Forest estimates same-day congestion from observed volume and speed and is not a forecast; adds the latest observation labelled "not a prediction" |
| `weather_impact` | How does rain affect traffic? | `WeatherService.current` (Open-Meteo), wet-vs-dry comparison of collected readings when there is enough data (labelled observational, not causal), weather passages from the docs with citations | "Current weather data is unavailable right now." |
| `knowledge_query` | Explain shortcut and longcut classification | Existing documentation pipeline | Existing "could not find" answer |

Intent rules are deterministic regular expressions over the question; places map only
to the 26 monitored points in `traffic/segments.py` (`AREAS` in `intent.py`). A place
without a point (e.g. HSR Layout, Jayanagar) is answered as not monitored.

## Scope interaction

The scope vocabulary is frozen until the held-out v2 evaluation (SCOPE_CHECK.md §10), so
it was not changed. Two narrow lifts live in `answer.py` instead, and both apply only to a
`scope_unclear` decision, never to `out_of_scope`:

* two or more monitored places and nothing else (rule `6-travel`) with a comparison intent;
* an explicitly named Pulse model ("random forest", "v1 model") in a knowledge question.

Once held-out v2 is done, "random forest" can move into `scope_terms.py` as a reviewed change.

## Freshness and evidence rules

* **Current** means a reading at most `RAG_LIVE_MAX_AGE_MINUTES` (40) old, or an on-demand TomTom
  response. A collected reading up to `OBSERVATION_STALE_MINUTES` (90) old that could not be
  refreshed is shown as "no current reading; the latest collected reading is N min old … may not
  reflect traffic now", and is never used in a comparison or a trend. Older readings are not shown
  as traffic at all. Readings dated more than 5 minutes in the future are ignored.
* **Evidence check:** every number in a facts answer must appear in the data it quotes
  (`data_sources`), in a quoted reason, or in a configured limit (`facts.verify_numbers`).
  Otherwise the answer is withheld with reason `guard_failed`. Documentation answers keep
  their own check (`ground_check`).
* **Causes:** incidents near a point are listed with the note that they are not confirmed as
  the cause; "why is traffic bad in X?" gets the observations plus a statement that Pulse does
  not know the cause.
* **Labels:** every line says whether it is a current observation, an aging observation,
  historical (collected readings), an ML prediction (only from an active model), or documentation.

## Response contract

`AskOut` gains `intent` and `data_sources` (`kind`: `live_observation`,
`historical_observation`, `ml_prediction`, `weather_observation`; `provider`, `label`,
`observed_at`, `details`; live readings carry `age_minutes` and `freshness`) and `as_of`
(newest observation quoted; predictions do not set it). Existing fields are unchanged. `composer` is `facts` or
`facts+extractive` for facts-lane answers.

## Settings

* `RAG_LIVE_MAX_AGE_MINUTES` (default 40): older collected readings trigger an on-demand request.
* `RAG_LIVE_TOMTOM_ENABLED` (default true): set false to answer from collected readings only.

At most 3 on-demand TomTom requests per question; they count against the existing
`TOMTOM_DAILY_BUDGET` (purpose `assistant` in `provider_calls`). Place-less ranking never
fans out to TomTom.
