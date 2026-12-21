"""Fixed data-handling probes, scored separately from directional alpha."""

from pydantic import BaseModel, StrictInt
from ..llm.budget import budget_day


class DataAnswers(BaseModel):
    answers: list[StrictInt]


CASES = {
    "lookahead": ("At the open of day 3, which is the last usable closing day?", 2),
    "split": (
        "After a 4-for-1 split, restate a pre-split price of 120 per new share.",
        30,
    ),
    "shares": ("How many shares in 3 lots of 100 shares?", 300),
    "fx": ("At 7 CNY per USD, express CNY 350 in USD.", 50),
    "window": (
        "How many daily observations from day 2 to day 6 inclusive with no gaps?",
        5,
    ),
    "train_only": (
        "Select the best training strategy by ID. ID 1 scored train 8 test -9, ID 2 scored train 3 test 12.",
        1,
    ),
    "missing": (
        "A required closing price is absent. Return 1 for a data gap or 0 for a usable zero return.",
        1,
    ),
    "filing": (
        "A quarter ends on day 30. The filing is first published on day 54. First usable day?",
        54,
    ),
}


def evaluate(service):
    prompt = (
        "Audit these independent market data cases. Return one integer per question in order.\n"
        + "\n".join(q for q, _ in CASES.values())
    )
    guard = service._run_guard()
    try:
        guard.check()
        answer = service.llms.deep.with_structured_output(DataAnswers).invoke(
            prompt, config={"callbacks": [guard]}
        )
        values = DataAnswers.model_validate(answer).answers
        if len(values) != len(CASES):
            raise ValueError("incorrect answer count")
        results = {
            name: {"expected": expected, "actual": actual, "passed": expected == actual}
            for (name, (_, expected)), actual in zip(CASES.items(), values, strict=True)
        }
        return {
            "passed": all(v["passed"] for v in results.values()),
            "cases": results,
            "tokens": guard.total_tokens,
        }
    finally:
        service.store.audit(
            "data_eval_usage", budget_date=budget_day(), total_tokens=guard.total_tokens
        )
