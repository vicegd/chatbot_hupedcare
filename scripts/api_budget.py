#!/usr/bin/env python3
"""
Hard spending limit for the evaluation scripts.

Counts the chat tokens recorded by eval_holdout_provenance.chat and refuses new calls once
the limit is reached. Calls already in flight finish, so a run can overshoot by at most one
call per worker. Embeddings are not counted; a full corpus index costs about 0.04 USD.
"""

import eval_holdout_provenance as holdout

PRICES = {  # USD per million tokens (input, cached input, output)
    "gpt-4.1-2025-04-14": (2.00, 0.50, 8.00),
    "gpt-4.1-mini-2025-04-14": (0.40, 0.10, 1.60),
    "gpt-4o-mini-2024-07-18": (0.15, 0.075, 0.60),
    # OpenRouter list prices on 2026-11-09; cached input is charged in full to stay conservative.
    "anthropic/claude-haiku-5.5": (0.10, 0.10, 0.50),
    "google/gemma-4-31b-it": (0.20, 0.20, 0.40),
    "google/gemma-4-26b-a4b-it": (0.09, 0.09, 0.30),
    # OpenRouter list prices on 2026-11-10, for the second judge.
    "mistralai/mistral-large-2512": (0.50, 0.50, 1.50),
    "mistralai/mistral-large-4-0": (0.70, 0.70, 2.10),
    "mistralai/mistral-small-2603": (0.15, 0.15, 0.60),
    "deepseek/deepseek-v4-flash": (0.09, 0.09, 0.18),  # DeepInfra, pinned in eval_second_judge
    "anthropic/claude-sonnet-5.5": (2.00, 2.00, 10.00),  # for the translation check
}


class BudgetExceeded(RuntimeError):
    pass


def cost(model, counts):
    full, cached, output = PRICES[model]
    uncached = counts["input"] - counts["cached"]
    return (uncached * full + counts["cached"] * cached + counts["output"] * output) / 1e6


def spent():
    return sum(cost(model, counts) for model, counts in holdout.usage.items())


def install(limit):
    """Make every chat call fail once the recorded spending reaches the limit."""
    original = holdout.chat

    def guarded(client, model, *args, **kwargs):
        if model not in PRICES:
            raise BudgetExceeded(f"No price recorded for {model}")
        if spent() >= limit:
            raise BudgetExceeded(f"Spending limit of {limit} USD reached")
        return original(client, model, *args, **kwargs)

    holdout.chat = guarded
