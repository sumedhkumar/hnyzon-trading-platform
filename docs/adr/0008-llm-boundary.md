# ADR 0008: The LLM boundary (what model text can and cannot do)

Status: accepted (Module 5)

## Context
The platform lets language models read untrusted text (news, calendar titles, chart labels, shared skills) and produce an
opinion. The PRD's first principle is "LLM proposes, code disposes". This ADR records how that is enforced structurally
rather than by prompting.

## Decisions
1. **No path from model text to an order parameter.** A `Verdict` carries `take`, `direction`, `confidence`, prose and
   *advisory* levels. `RiskInputs.Signal` takes only direction/confidence/source and optional hints; entry, stop, target and
   size are produced by `app.risk.engine.assess`, which imports no LLM code. `OrderIntent.params_origin` is the literal
   `"risk_engine"`. Tests assert the field sets are disjoint and that the pipeline never calls a broker order method.
2. **Layering is enforced by import-linter.** `app.llm`, `app.agents`, `app.skills` may not import `app.execution`,
   `app.brokers`, `app.risk` or `app.pipeline`; `app.execution` may not import the agent layer. Only `app.pipeline` (the
   composition root) touches both sides.
3. **Direction belongs to the trigger.** When a trigger carries a direction the judge can only agree or refuse; a
   disagreement becomes `take=false`. With no direction the judge may choose one, and the risk engine still decides.
4. **Fail closed, spend nothing on data we would refuse.** Unusable market data blocks the run BEFORE any LLM call. Missing
   broker/account/limits blocks AFTER the verdict and names the missing input. The AI is never asked to fill a data gap.
5. **Degrade, don't die.** One analyst failing is a partial run; all failing yields an `unavailable` verdict handled by the
   strategy's `skip` (default) or `rules_only` fallback (flagged `ai_reviewed=false`); a spent daily budget behaves the same.
6. **Untrusted text is data.** Everything external passes `app.data.sanitizer` and is embedded as quoted
   `<untrusted_data>` blocks; the trigger's raw webhook payload never reaches a prompt; analyst reports are re-quoted for the
   judge. This is defence in depth - the guarantee is (1), not the sanitiser.
7. **Provenance cannot be laundered.** A claim tagged `live` whose numbers do not appear in the data given to the model is
   downgraded to `model_reasoning`. Advisory levels outside the observed range (+3 ATR) are dropped.
8. **Skills are content.** They are parsed with `yaml.safe_load`, rejected on prompt/override/tool/network/hidden-character
   patterns on a normalised view, stored as immutable versions, and changed only through a human-approved diff.
   Automation actors (`system:`, `agent:`, `llm:`, ...) cannot approve.
9. **Reproducibility.** Every decision stores prompt version, model id, skill versions, a hash of the exact context and an
   archived copy of it, plus per-call token/cost rows. Unknown pricing is `NULL` ("unpriced"), never zero.
10. **Prompt changes are gated.** Template text is hashed into `eval_baseline.json`; CI fails when a template changes without
    a green eval run recorded via `python -m app.agents.evals --update-baseline`.

## Consequences
* A model that is wrong, manipulated or unavailable can at worst cause a skipped trade or a trade the risk engine
  independently approved within hard limits.
* The eval gate protects prompts but a scripted model can only verify plumbing and properties; real-model quality needs
  `--real` runs, which cost money and are manual.
