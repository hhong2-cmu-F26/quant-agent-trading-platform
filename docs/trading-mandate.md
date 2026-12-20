# Account trading mandate

P.2 covers ordinary US equity orders in one account per database. It adds
limits to the existing per-order risk, approval and halt checks. A live
Robinhood workflow refuses ordinary orders without an approved file. Mock
and paper workflows enforce the file when configured.

## Configuration

An operator sets `TRADING_PLATFORM_MANDATE_PATH` in the API and worker
environments to the same read-only JSON file. Use a dedicated account database
and a shared directory for its lock files. In containers, mount the file
read-only at that path. Keep real consent and account identifiers out of Git.
The following example is intentionally expired and uses illustrative limits.

```json
{
  "max_trades_per_day": 3,
  "max_total_exposure": 5000,
  "allowed_instruments": ["equity"],
  "universe": {
    "min_price": 5,
    "min_average_daily_dollar_volume": 1000000,
    "lookback_days": 20,
    "excluded_symbols": ["EXAMPLE"]
  },
  "consent": {
    "approved_by": "example-operator",
    "broker": "robinhood_mcp",
    "account": "example-account",
    "expires_at": "2000-01-01T00:00:00Z"
  }
}
```

For simulation omit `consent`. For live use, the account must match the
broker's resolved account number and expiry must include a time zone.
Approval of an order cannot override the mandate. No agent, strategy parameter
or API route can write it. After operator approval, replace the file and
restart both processes. A missing, invalid or changed configured policy blocks
ordinary submission until corrected. Expiry is checked on each dispatch,
including HTTP retries. No restart is needed for expiry to take effect.

## What counts

- An opening order is a buy. Each platform submission counts once on its New
  York calendar date, even if later cancelled. A partial fill adds no trade.
  Pre-upgrade orders use the last proposal update as a fallback. Orders placed
  outside this platform do not contribute to the daily count.
- Gross USD exposure includes absolute holdings, outstanding buy quantities
  at their limits and the proposed buy at its limit. Risk review uses stored
  positions at cost. Submission also reads broker positions and last trades,
  taking the larger gross total. Outstanding broker buys that are not already
  reserved locally count at their remaining limit notional. Unknown prices,
  missing marks or a local account change during broker reads block entry.
  Broker reads are separate snapshots. Outside orders can still change the
  account after those checks.
- Buys require an eligible symbol, a limit and a current quote at or above
  the minimum. Liquidity uses close times volume for each prior completed
  trading session. Missing history blocks entry. A zero volume floor disables
  that filter.
- Ordinary sells require permission and valid live consent, and cannot exceed
  available holdings. Opening caps and universe filters do not prevent exits.
  Cancellation, reads, reconciliation and protective orders remain available.
- Refusals name the rule in risk decisions or `mandate_refused` audit events.
  A pre-dispatch refusal releases its reservation. An ambiguous broker timeout
  retains capacity and prevents duplicate submission. Halt trading, reconcile
  against broker records and verify protective coverage before resuming.
  Do not assume the order failed or retry it as a new proposal.
