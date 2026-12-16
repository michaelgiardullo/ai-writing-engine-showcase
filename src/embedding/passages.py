"""Shared embedding input for craft and screenplay records."""
def explanation_text(record: dict) -> str:
    """Use existing explanations only, never summaries or raw passage text."""
    if record["kind"] != "passage":
        raise ValueError("Only retained passages can be embedded")
    reasons = [record["reason"], *(label["reason"] for label in record["labels"])]
    if any(not isinstance(reason, str) or not reason.strip() for reason in reasons):
        raise ValueError("Missing classification explanation")
    return "\n".join(reasons)
