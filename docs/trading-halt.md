# Emergency trading halt

For an immediate stop, create an empty `HALT` file **beside the running SQLite database**.
All API and worker instances must see the same directory. For one broker use
`HALT.robinhood_mcp`, `HALT.paper` or `HALT.mock`. The file survives restarts.
If the database is unavailable, use the file directly and record the incident separately.
Only the CLI and API can record the operator and reason automatically.

With the same database path and broker configuration as the worker, run
`python -m trading_platform_api.cli halt --reason "unexpected position"`.
Add `--broker-only` to limit its scope. The CLI records the OS username.

`GET /live/halt` reports the current broker and active flags. To halt or resume,
send a POST to `/live/halt` or `/live/resume` with the configured API bearer
token, even in simulation. The audit identifies the API client by host.
Use a nonblank reason and the same scope for both calls. For resume only,
include the current version from the selected flag in the GET response
(e.g. `versions.HALT`). A stale version returns HTTP 409. Example resume body

```json
{"reason": "Reconciled broker positions and verified all protective stops", "broker_only": false, "version": "<current version>"}
```

Check the returned flags. Clearing one scope leaves the other in force.
Position differences (including orphan positions), unknown agent orders and
order reconciliation conflicts can trigger a global halt again.

A halt blocks new ordinary buys and sells. It cannot recall requests already sent,
cancel resting orders, or flatten positions. Reads, reconciliation, cancellations
and protective placements continue. If a halt interrupts a sell after confirmed
exit cancellation, the workflow attempts to replace those exits. Check the audit
for `protection_recovery_required` and verify coverage at the broker before resuming.
Broker review, approval or an unavailable quote can prevent immediate replacement.
