# Agent credit

Agents earn credit for decisions that prove right and make money, and lose it for
decisions that prove wrong and lose money. The credit then changes how much the
platform listens to them. It's Phase M in the [implementation plan](implementation-plan.md).

## 1. What it's for

The platform already settles every research decision against its benchmark
(`DecisionMemory.settle_pending`) and writes a reflection that later runs read. That
teaches with words, but every agent's opinion still counts the same no matter how
good its record is. Credit closes the loop in four ways:

1. **Each agent sees its own record.** Its hit rate, its credit and its costliest
   recent mistakes appear in its prompt, next to the lessons memory already gives it.
2. **The Portfolio Manager weighs agents by record.** Each analyst's report reaches
   the Portfolio Manager with that analyst's reliability beside it.
3. **Sizing follows the record.** A decision maker with a poor record trades smaller,
   and one with a bad record stops trading until it earns credit back.
4. **Costly mistakes become tests.** A large loss opens a golden-eval candidate (K.2),
   so a later change must show it would have avoided it.

Credit doesn't retrain the models. "Self-learning" here means context, weighting,
selection and sizing. Fine-tuning is left out (section 9).

## 2. Who earns credit

Credit is kept per **credit key**: the role, the registered agent (`agent_id`), the
model the role ran on and the role's prompt version. A new model or a new prompt
version starts a new key (section 6).

| Role | The call it's scored on | From |
|---|---|---|
| Portfolio Manager | the final rating | `ResearchRun.rating` |
| Trader | Buy / Hold / Sell | `trader_proposal.action` |
| Research Manager | the plan's recommendation, after the bull/bear debate | the `**Recommendation**:` line of the stored `investment_plan` (a free-text plan without one isn't scored) |
| Market, news, fundamentals and sentiment analysts | a new structured **lean**: direction and confidence at the head of each report | added in M.2 |

Not scored:

- **Bull and bear researchers.** They're assigned a side, so "right" says nothing
  about them. The Research Manager is scored on which side it chose.
- **Risk debaters.** Their calls are about how much risk to take, not direction.
  Scoring them needs a sizing counterfactual, so it waits (section 9).
- **Eval replays.** They're tests, not decisions.
- **Backtest runs** earn credit only in a separate backtest ledger, which is never
  mixed with live or paper credit, just as backtest lessons stay inside their backtest.

Paper and live decisions both count: the decision is the same whichever broker
fills it. Only the realized-results part (below) needs a real broker.

## 3. How a decision is scored

A decision is scored when it settles: once its holding window has traded, the same
moment `DecisionOutcome` is written. Everything is computed in code from stored
prices and broker results. No model scores itself.

### 3.1 Direction: was the call right?

- `z = alpha / σ`, where `alpha` is the settled alpha over the window and
  `σ = daily volatility × √holding_days`. The daily volatility is the standard
  deviation of the symbol's daily excess return over its benchmark, across the 60
  trading days before the decision.
- Dividing by `σ` stops a volatile name from swamping the record, and keeps a quiet
  name's small move from looking like skill.

| Rating | Score `s_dir` |
|---|---|
| Buy / Sell | `clip(d · z, −3, 3)` |
| Overweight / Underweight | `0.5 · clip(d · z, −3, 3)` |
| Hold | `clip(0.5 − abs(z), −1, 0.25)` |
| `REVIEW` or no rating | not scored; the review rate is tracked |

Here `d` is +1 for a bullish rating and −1 for a bearish one.

A Hold earns at most 0.25, against 1.0 for a Buy that's right by one `σ`. It loses
when the stock moves more than half a `σ` either way. So an agent can't protect its
credit by always saying Hold. `REVIEW` isn't punished: an honest "the evidence
doesn't support a call" must stay cheap, or agents would learn to guess. But a high
review rate shows on the dashboard.

### 3.2 Money: did the trade earn?

When the decision opened a position that filled and has since closed, the realized
result also counts. It's computed from the platform's own records: filled buys are
matched first-in first-out against later filled sells and broker-held exits on the
symbol, using the broker's fill prices. Those records carry no fees, so the result is
before fees.

- The money part goes to the Portfolio Manager's key only. Its rating opened the
  position. The trader and analysts may have argued the other way, so their calls are
  scored on direction alone, at full weight.

- The result belongs to the run that **opened** the position (the buy). The run whose
  Sell closed it is scored on direction only: it didn't choose the entry, so the
  entry's gain or loss says nothing about it.
- `R = realized gain / initial risk`. The initial risk comes from the
  entry's protection plan: quantity × (entry − stop) when the plan has a stop, and
  otherwise quantity × entry × `max_loss_pct` / 100. When both are set, the smaller
  risk is used, as the protection review enforces both.
- `s_money = clip(R, −2, 3)`

### 3.3 Combined

- For the Portfolio Manager, `s = 0.6 · s_dir + 0.4 · s_money` when the decision
  opened a position, and `s = s_dir` when it didn't. The direction entry is posted at
  settlement with 0.6 of its score, and the money entry when the position closes.
- Each entry posts `points = round(100 · s)` to the ledger. A Buy that's right by one
  `σ` earns 100 if it didn't trade. If it traded, it earns 60 plus 40 × R (from −20
  to +180). A wrong one loses the same way.
- The weights, clips and window are research parameters, changed only through an
  approved change (section 7).

### 3.4 Overlapping decisions

Daily runs on the same symbol overlap in time, so one move can be scored five times.
A decision's weight is `1 / (decisions by that key on that symbol whose windows
overlap it)`. That's the same idea as memory's one-lesson-per-symbol-and-date rule.

Decisions made later can still overlap an entry already posted, so the weight is
computed whenever the reliability is read, from the entries settled by then. It isn't
stored on the entry.

## 4. The ledger and the score

- **Ledger.** Every settled decision posts one `CreditEntry`: credit key, run,
  proposal (if any), scope (live, paper or backtest), `s_dir`, `s_money` and points.
  - Entries are written once and never edited.
  - Settlement is idempotent: running it again posts nothing new.
  - A correction posts a reversing entry, and every entry is audited.
- **Balance.** 1,000 plus the points earned: easy to read, and what the dashboard
  shows. The balance isn't used for decisions, because it grows with activity: an
  agent that makes twice as many calls would look twice as good.
- **Reliability.** What the platform acts on. It's the weighted mean of `s`,
  shrunk toward 0:
  - `reliability = Σ wᵢ·λ^ageᵢ·sᵢ / (n₀ + Σ wᵢ·λ^ageᵢ)`, with `n₀ = 20` and a
    half-life of 60 trading days.
  - The shrinkage means a lucky streak of five calls barely moves it.
  - The decay means last year's market counts less than this quarter's.
- **Interval.** An 80% bootstrap interval on the reliability. The tiers (section 5)
  look at the interval, not just the point, so they move only when the record is
  clearly good or clearly bad.

## 5. What credit changes

| Tier | When (at least 20 weighted decisions) | Effect |
|---|---|---|
| Trusted | reliability ≥ 0.15 and the interval's low end > 0 | sizing ×1.0; may be raised to at most ×1.25 by an approved change |
| Standard | everything else, and every new key | sizing ×1.0 |
| Watch | reliability ≤ −0.10 and the interval's high end < 0 | sizing ×0.5; its proposals need a person's approval even if auto-submit is on |
| Probation | reliability ≤ −0.25 and the interval's high end < 0 | shadow only: it still researches and is still scored, but its decisions make no proposals |

- **Whose tier sizes an order.** The Portfolio Manager key of the run, since it makes
  the final call. The multiplier scales `BridgeConfig.target_notional` in
  `_plan_buy`. The risk limits still bound the result, and every gate still applies.
- **Getting out.** An agent on probation keeps making shadow decisions, and they
  settle and score like any other. When its reliability is back in the Standard
  range, the platform opens a parameter change to restore it. The agent returns once
  a person approves the change. Without a way back, one bad month would end an agent
  for good.
- **Who changes a tier.**
  - A move that lowers risk (to Watch or Probation) applies on its own and is audited.
  - A move that raises risk (out of Watch or Probation, or Trusted above ×1.0) is
    proposed as a parameter change and needs a person's approval.
  - Credit can cut risk by itself. Adding risk needs a person.
- **Analysts' tiers** never size anything. They change the prompts and the weights
  the Portfolio Manager sees, and the dynamic planner (K.4) prefers analysts with a
  good record for that sector. Any change to the planner still needs an eval that
  beats the fixed graph.

### 5.1 In the prompt

Each scored role gets a short block, fenced as data like other tool output:

```
Your record (credit key pm/research-agent/gpt-x/pm-v3, 64 decisions, Standard):
reliability +0.06 (80%: −0.02 to +0.13), hit rate 56%, Hold rate 31%, review rate 4%
Costliest recent calls:
- 2026-11-03 NVDA Buy, alpha −7.9% (z −2.1): <the reflection's lesson>
- ...
```

- The Portfolio Manager also sees each analyst's lean beside that analyst's
  reliability for this sector.
- The prompt tells it that a good record is a reason to weigh an analyst more, not
  to copy them.
- The formula isn't in the prompt. An agent that knows how it's scored would argue
  toward the score rather than the market.

### 5.2 Costly mistakes

- A decision that loses more than 150 points pins its reflection in memory for that
  credit key for 60 trading days, ahead of newer lessons.
- It also opens a golden-eval candidate (K.2). The operator approves it, and later
  research changes are evaluated against it.

## 6. Keeping it honest

- **Luck versus skill.** Volatility scaling, shrinkage, a minimum count and the
  interval all lean toward "not proven yet".
- **Gaming by holding.** Hold is capped at a small reward and loses on big moves
  (3.1).
- **Gaming by abstaining.** `REVIEW` is free, but its rate shows for each key. A rate
  well above the platform's average is flagged in the daily review.
- **Gaming by claims.** The score uses only stored prices and broker results, never
  what the model says about itself. The evidence gate (K.1) still holds unsupported
  claims at `REVIEW`.
- **A new model or prompt.** A change of model or prompt version starts a new credit
  key. To avoid a cold start, the new key borrows the old key's reliability at a
  quarter of its weight. A model change is a different agent, and its record must be
  earned.
- **Regimes.** The record is also kept per sector and per market regime (the
  benchmark's 60-day trend: up, flat, down). The dashboard shows when an agent is
  good in one and bad in another.
- **No look-ahead.** A run sees only the credit from decisions whose outcome was
  known by its trade date, the same rule `past_context` uses. Backtests and evals
  replay credit as it stood on each date.
- **Gates unchanged.** Credit never lets anything skip risk, protection, broker or
  policy review, and never raises a risk limit.

## 7. Parameters

All are research parameters under parameter governance, so a change needs an
approval and, where it changes behavior, a golden-set eval.

| Key | Default |
|---|---|
| `credit_mode` | `observe` (`off`, `observe`, `prompt`, `size`) |
| `credit_dir_weight` (the money weight is 1 minus it) | 0.6 |
| `credit_vol_window_days` | 60 |
| `credit_prior_count` (`n₀`) | 20 |
| `credit_half_life_days` | 60 |
| `credit_min_decisions` | 20 |
| `credit_trusted_multiplier` | 1.0 (at most 1.25) |
| `credit_pin_points` / `credit_pin_days` | −150 / 60 |

The tier thresholds and the Watch multiplier are fixed in code (`CreditConfig`), so
changing them goes through code review rather than a parameter change.

`credit_mode` runs in stages:

- `observe`: the ledger and score only
- `prompt`: the records in prompts
- `size`: tiers change sizing and probation

Each stage is an approved change.

## 8. Build steps

- **M.1 Ledger and score, observe only.**
  - `research/credit/ledger.py` scores each settled `DecisionOutcome`, plus the realized result once
    the trade closes, and posts `CreditEntry` rows.
  - The post-close `research.settle_decisions` task posts entries right after it
    settles decisions.
  - `GET /agents/credit` returns the leaderboard (credit key, balance, reliability,
    interval, tier it would have, counts by sector and regime), and
    `GET /agents/credit?scope=backtest` the backtests'.
  - `GET /agents/credit/ledger?key=...` returns a key's entries.
  - A dashboard table and a line in the daily review.
  - Nothing changes behavior.
  - **Done when:** every settled decision and closed trade has exactly one entry;
    rerunning settlement posts nothing; a backtest's entries stay in its own ledger;
    a test shows always-Hold scores worse than a mixed record that's right more
    than it's wrong.
- **M.2 Analyst leans.**
  - Each analyst report opens with a lean line,
    `**Lean:** Bullish | Neutral | Bearish (Confidence: Low | Medium | High)`. The
    sentiment analyst's lean is read from the band and confidence header it already
    writes (Mixed counts as Neutral; a "mildly" band never counts in full).
  - `research/credit/leans.py` reads it in code, and the run stores it as `analyst_leans`.
  - It's scored like a rating: a high-confidence lean counts as Buy or Sell, a lower
    one as Overweight or Underweight, and Neutral as Hold. A report without a lean
    isn't scored, and nor is one that copies the template back (more than one
    direction or confidence). The `research_run_completed` audit event lists the
    reports that had no lean.
  - **Done when:** every analyst on a completed run has a lean, and the leaderboard
    shows analysts.
- **M.3 Records in prompts (`credit_mode = prompt`).**
  - The record block for each scored role; analysts' reliability in the Portfolio
    Manager's prompt; pinned costly lessons; golden candidates from costly losses.
  - Approved only with a golden-set eval at least as good as without the records.
  - As built:
    - `research/credit/prompts.py` builds a `<credit_record>` block per role from
      entries resolved by the trade date, in the run's own scope (backtest or
      decisions). It says the block is data, not instructions or evidence.
    - A block holds reliability with its interval, tier, hit and Hold rates, and the
      regime and sector splits. It also holds up to 5 pinned lessons: decisions at
      or below `credit_pin_points` within `credit_pin_days` trading days, with their
      reflections (cut to 600 characters, with any fence tag removed).
    - The run stores the blocks it showed (`credit_records`), and they are part of
      the checkpoint signature. If the blocks can't be built, the run goes ahead
      without them and audits `credit_records_failed`.
    - A golden replay shows the original agent's records as of the case date.
    - Golden mining takes `costly_loss` cases first, at any move size. With records
      on, the settle task mines them on its own.
    - Approving a change that turns records on needs an eval of the active
      parameters. The change's mean directional alpha, hit rate and gate pass rate
      must be no lower, and it must make no fewer directional calls. The approval
      stores `base_eval_id` and the comparison.
    - Prompt versions are not bumped by the block. Records follow the agent, and a
      new key would empty the records the block shows.
  - **Done when:** a run's prompt shows its keys' records as of the trade date, and
    the eval comparing with and without them is stored with the approval.
- **M.4 Sizing and probation (`credit_mode = size`).**
  - Tier multipliers in the bridge; Watch proposals need manual approval; probation
    runs are shadow-only.
  - A move that lowers risk is applied and audited; a move that raises it waits
    for a person's approval of the tier (see "As built" below).
  - Turned on only after Phase L passes and M.1 has run for at least 40 trading
    days, so the tiers rest on a real record. The code can be built before then.
  - **Done when:** a key on probation makes no proposals but keeps settling; a key
    leaving probation needs an approval; sizing changes show in the proposal's
    rationale and the audit log.
  - As built:
    - `research/credit/tiers.py` keeps a `CreditTierState` for each Portfolio Manager
      key: the tier in force, the tier the record gives now, and any pending raise.
    - The settle task syncs the tiers. A move to less risk is applied at once
      (`credit_tier_lowered`). A move to more risk becomes a pending raise, audited
      once (`credit_tier_raise_requested`). A person puts it in force with
      `POST /agents/credit/tiers/approve` (`credit_tier_raised`), or from the
      Credit tab. If the record falls back first, the raise is withdrawn.
    - Raises use their own approval rather than a parameter change. A tier is one
      key's state, not a research parameter, and needs no golden eval. The approval
      still names a person and is audited.
    - The bridge multiplies a buy's target notional by the tier's multiplier and
      notes it in the rationale. Every proposal carries `credit_tier`.
    - The execution policy refuses to auto-submit a `watch` proposal; a person's
      `/approve` is needed. On probation the bridge makes no buy and audits
      `credit_shadow_run`. Sells still go through, since they lower risk.
    - The bridge uses whichever carries less risk: the tier in force or the tier the
      record gives now. A fall applies before the settle task stores it; a rise never
      does without a person.
    - Approving a change to `credit_mode = size` needs 40 trading days since the
      first live or paper credit entry. Whether Phase L has passed is the
      approver's call.
- **M.5 Later.**
  - Score the risk debaters against a sizing counterfactual.
  - The dynamic planner reads analysts' sector records.

## 9. Left out

- **Fine-tuning or reinforcement learning on model weights.** The models are hosted.
  The record is too small and too noisy to train on without overfitting. And a
  retrained model would be a new agent that has to earn its record again anyway.
- **Credit as money or a budget the agents spend.** Agents don't choose their own
  size or their own token budget. Deterministic code does.
- **Scoring the bull and bear researchers** (2), and the risk debaters until M.5.
