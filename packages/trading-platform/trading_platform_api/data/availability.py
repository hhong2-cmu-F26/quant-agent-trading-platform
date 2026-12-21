"""Knowledge-time contracts for the stored market inputs, including legacy data."""

from ..core.market_data import PriceBar
from ..core.models import ResearchDocument


def declaration(status, rule):
    return {"status": status, "rule": rule}


def bar_fields(bars):
    sourced = bool(bars) and all(b.price_basis == "as_traded" for b in bars)
    rule = (
        declaration("assumed", "daily bar available after the session close")
        if sourced
        else declaration("unknown", "no consistent source time or price basis")
    )
    result = {"bar." + key: rule for key in PriceBar.model_fields.keys()}
    if not bars or any(b.split_ratio is None for b in bars):
        result["bar.split_ratio"] = declaration(
            "unknown", "corporate action coverage incomplete"
        )
    return result


def document_fields(doc):
    rule = declaration(
        doc.availability_status,
        {
            "verified": "source publication at published_at",
            "assumed": "first observed at fetched_at or disclosure date convention",
            "unknown": "no publication provenance",
        }[doc.availability_status],
    )
    fields = {"document." + key: rule for key in ResearchDocument.model_fields.keys()}
    for key in ("id", "fetched_at", "availability_status"):
        fields["document." + key] = declaration(
            "assumed", "local metadata at fetched_at"
        )
    return fields


def research_fields(runs):
    # Tool output can combine multiple vendor fields. Never infer source time
    # from the model's decision date or the evidence ledger insertion time.
    result = {
        "outcome.alpha_return": declaration("assumed", "after holding window closes")
    }
    for run in runs:
        for item in run.evidence:
            key = "evidence." + str(item.get("tool", "unknown")) + ".text"
            result[key] = declaration(
                "unknown", "tool output lacks per-value publication times"
            )
    if len(result) == 1:
        result["evidence"] = declaration("unknown", "no source ledger")
    return result
