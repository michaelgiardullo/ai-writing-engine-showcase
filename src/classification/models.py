"""Discover available Codex models through the authenticated local app server."""
import json
import shutil


def discover_models() -> list[dict]:
    """Return only model IDs and advertised reasoning levels; never expose auth data."""
    cli = shutil.which("codex")
    if not cli:
        raise RuntimeError("Codex executable unavailable")
    from src.classification.rpc import AppServerRPC
    with AppServerRPC(cli, "writing-engine") as rpc:
        models = []
        cursor = None
        seen = set()
        # Bound pagination even if a broken server repeats a cursor.
        for _ in range(20):
            params = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            result = rpc.call("model/list", params)
            data = result.get("data", [])
            if not isinstance(data, list) or len(data) > 100:
                raise RuntimeError("Invalid model discovery page")
            for item in data:
                models.append({"model": item.get("model") or item.get("id"),
                               "efforts": [e.get("reasoningEffort") for e in item.get("supportedReasoningEfforts", [])],
                               "default": bool(item.get("isDefault"))})
            cursor = result.get("nextCursor")
            if not cursor:
                return models
            if cursor in seen:
                raise RuntimeError("Model discovery repeated a page")
            seen.add(cursor)
        raise RuntimeError("Model discovery page limit reached")


if __name__ == "__main__":
    print("CODEX_MODELS", json.dumps(discover_models()), flush=True)
