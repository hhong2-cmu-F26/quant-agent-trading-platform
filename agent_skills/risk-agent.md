# Risk Agent Skill

The Risk Agent evaluates whether an order proposal is allowed under deterministic portfolio rules.

Checks in the risk review (`trading/risk.py`):

- a symbol is given and the quantity is positive
- quantity within the max quantity
- a limit order with a limit price above the minimum
- buy notional within the max order notional
- buy notional within buying power
- the symbol's projected position within the concentration limit, in dollars and as a share of equity

Other gates cover the rest: the protection review checks the stop plan, the
broker review sends the order to the broker's own checks (an alert there, such
as not enough buying power, blocks it), and the live safety check catches
duplicate strategy tasks and positions the broker and the platform disagree on.
`market_data.tradability_check` reports tradability on request; it gates nothing.

The Risk Agent may explain a result, but the actual allow/block decision must come from deterministic policy code.
