"""Explicit, bounded context planning without pretending estimates are token counts.

The installed Ollama-compatible service exposes usage after a completion, but this
project has no verified tokenizer endpoint. English screenplay text is budgeted at
three UTF-8 bytes per token plus template headroom. This is deliberately labeled an
estimate, not a guarantee for every tokenizer or language. Never trim story input
to make a request pass this check.
"""
import json
import math
import os


class ContextBudgetExceeded(ValueError):
    """Safe, actionable diagnostic containing sizes, never the author's text."""


def _configured_limit(name, default):
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError as exc:
        raise ContextBudgetExceeded(f"{name} must be a whole number of tokens") from exc
    if not 4096 <= value <= 1048576:
        raise ContextBudgetExceeded(f"{name} must be between 4,096 and 1,048,576 tokens")
    return value


def local_context_tokens():
    return _configured_limit("WRITER_LOCAL_CONTEXT_TOKENS", 32768)


def frontier_context_tokens():
    # An application ceiling; not a claim about a discovered model's capacity.
    return _configured_limit("WRITER_FRONTIER_CONTEXT_TOKENS", 65536)


def screenplay_output_tokens(target_words):
    requested = max(2048, int(target_words) * 4 + 512)
    if requested > 16384:
        raise ContextBudgetExceeded(
            f"The {target_words:,}-word scene exceeds the current 16,384-token "
            "single-scene output budget. Reduce the scene target or split the scene "
            "before starting; no draft or instructions have been truncated."
        )
    return requested


def context_plan(prompt, *, schema=None, context_tokens, output_tokens,
                 reasoning_reserve_tokens=0):
    """Account for prompt, schema, output and overhead before making a model call."""
    if not isinstance(prompt, str):
        raise TypeError("Model prompt must be text")
    if context_tokens <= 0 or output_tokens <= 0 or reasoning_reserve_tokens < 0:
        raise ValueError("Invalid context budget")
    schema_text = "" if schema is None else json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    encoded_bytes = len(prompt.encode("utf-8")) + len(schema_text.encode("utf-8"))
    input_tokens = math.ceil(encoded_bytes / 3)
    overhead = 1024
    total = input_tokens + overhead + output_tokens + reasoning_reserve_tokens
    plan = {
        "method": "estimate_utf8_bytes_div3",
        "is_estimate": True,
        "input_bytes": encoded_bytes,
        "estimated_input_tokens": input_tokens,
        "overhead_reserve_tokens": overhead,
        "output_reserve_tokens": output_tokens,
        "reasoning_reserve_tokens": reasoning_reserve_tokens,
        "estimated_total_tokens": total,
        "context_limit_tokens": context_tokens,
    }
    if total > context_tokens:
        raise ContextBudgetExceeded(
            f"Estimated input ({input_tokens:,}) plus output ({output_tokens:,}), "
            f"reasoning ({reasoning_reserve_tokens:,}) and template reserves ({overhead:,}) "
            f"needs {total:,} tokens; the configured context budget is {context_tokens:,}. "
            "The run is paused before inference. Shorten the scene/context or configure "
            "a verified larger context; existing drafts and notes are retained."
        )
    return plan


def observed_usage(plan, data):
    """Attach service-reported usage when available; never relabel an estimate."""
    result = dict(plan)
    data = data if isinstance(data, dict) else {}
    usage = data.get("usage", {})
    if not isinstance(usage, dict):
        usage = {}
    for target, values in (
        ("actual_input_tokens", (data.get("prompt_eval_count"), usage.get("input_tokens"))),
        ("actual_output_tokens", (data.get("eval_count"), usage.get("output_tokens"))),
        ("actual_cached_input_tokens", (data.get("prompt_eval_cached_count"), usage.get("cached_input_tokens"))),
    ):
        value = next((v for v in values if type(v) is int and v >= 0), None)
        if value is not None:
            result[target] = value
    return result
