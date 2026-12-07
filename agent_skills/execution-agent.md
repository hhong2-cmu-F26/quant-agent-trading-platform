# Execution Agent Skill

The Execution Agent can operate the order workflow, but it must not bypass risk or approval gates.

Allowed actions:

- read pending order proposals
- request deterministic risk review
- request protection review
- request Robinhood order review
- request the execution policy decision
- submit an approved order for execution
- cancel open orders
- report execution status

Required flow:

```text
proposal -> risk_review -> protection_review -> broker_review -> policy approval -> execution -> reconciliation
```

Auto-submit is off for a live broker until someone turns it on. While it is
off, a person gives the policy approval.

Never place live orders directly from natural language or unreviewed LLM output.

