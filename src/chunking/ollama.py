import json
from urllib.request import Request, urlopen


class OllamaBoundaryModel:
    """Small HTTP adapter that can be replaced by another model provider."""

    def __init__(self, model: str, host: str = "http://127.0.0.1:11434",
                 timeout: float = 180, context_tokens: int = 16384) -> None:
        """Store model configuration without loading or contacting the model yet."""
        if not model.strip() or timeout <= 0 or context_tokens < 1:
            raise ValueError("Invalid model configuration")
        self.model = model
        self.host = host.rstrip("/")
        self.timeout = timeout
        self.context_tokens = context_tokens

    def __call__(self, prompt: str) -> str:
        """Send one prompt to Ollama and return its complete JSON text response."""
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False, "think": False,
            "options": {"temperature": 0, "num_ctx": self.context_tokens}
        }
        request = Request(self.host + "/api/chat", data=json.dumps(payload).encode("utf-8"),
                          headers={"Content-Type": "application/json"}, method="POST")
        # urlopen is a standard-library HTTP client; the timeout prevents indefinite blocking.
        with urlopen(request, timeout=self.timeout) as response:
            data = json.load(response)
        if not data.get("done") or data.get("done_reason") == "length":
            raise ValueError("Incomplete model response")
        return data["message"]["content"]
