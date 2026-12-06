"""LLM research and decision layer, adapted from TradingAgents.

Agents here research, debate and rate. They never place orders: a decision is
turned into an order proposal by deterministic code and then goes through the
same risk, protection, broker and policy gates as every other proposal.
"""
