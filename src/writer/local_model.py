"""Bounded local Ollama JSON adapter with validated schema-guided MLX fallback."""
import json
import os
from urllib.request import Request,urlopen
from urllib.error import HTTPError
from typing import Annotated
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

LocalModelName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")]
from src.writer.context_budget import context_plan, local_context_tokens, observed_usage


class LocalModelConfig(BaseModel):
    model_config=ConfigDict(extra="forbid",frozen=True)
    model: str=Field(min_length=1)
    host: str="http://127.0.0.1:11434"
    context_tokens: int=Field(default_factory=local_context_tokens,ge=4096)
    timeout: int=Field(default=900,ge=30)
    max_output_tokens: int=Field(default=4096,ge=256)
    keep_alive_seconds: int=Field(default=60,ge=0,le=300)


def read_json_bounded(response, max_bytes=2*1024*1024):
    """Reject an unexpectedly large response without allocating an unbounded body."""
    body=response.read(max_bytes+1)
    if len(body)>max_bytes:
        raise ValueError("Local model response exceeds the configured byte limit")
    result=json.loads(body)
    if not isinstance(result,dict):
        raise ValueError("Local service returned an invalid JSON object")
    return result


def local_model_catalog(host="http://127.0.0.1:11434"):
    """Discover installed generation models without loading them."""
    with urlopen(host.rstrip("/")+"/api/tags", timeout=15) as response:
        tags=read_json_bounded(response,max_bytes=1024*1024)["models"]
    result=[]
    for item in tags[:100]:
        name=item.get("name")
        if not isinstance(name,str) or not name:
            continue
        details=item.get("details") or {}
        family=str(details.get("family") or "").lower()
        families=" ".join(str(x).lower() for x in (details.get("families") or []))
        identity=name.lower()+" "+family+" "+families
        if any(word in identity for word in ("embed","nomic","bert","bge","rerank")):
            continue
        # Native Ollama advertises completion capability. Compatible proxies
        # may lack show/capabilities; allow only known generation families then.
        caps=None
        request=Request(host.rstrip("/")+"/api/show",data=json.dumps({"model":name}).encode(),
                        headers={"Content-Type":"application/json"},method="POST")
        try:
            with urlopen(request,timeout=10) as response:
                caps=read_json_bounded(response,max_bytes=2*1024*1024).get("capabilities")
        except HTTPError as error:
            status=error.code
            error.close()
            if status not in (400,404,405,501):
                raise
        if isinstance(caps,list) and caps:
            if "completion" not in caps:
                continue
        elif not any(word in identity for word in ("gemma","qwen","llama","mistral","mixtral","deepseek","phi","gpt-oss","command-r")):
            continue
        size=item.get("size")
        result.append({"model":name,"size_bytes":size if type(size) is int and size>=0 else None})
    return result


def require_local_model(model,host="http://127.0.0.1:11434"):
    if model not in {item["model"] for item in local_model_catalog(host)}:
        raise ValueError("Selected local generation model is unavailable")
    return model


def installed_gemma(host="http://127.0.0.1:11434"):
    try:
        with urlopen(host.rstrip("/")+"/api/tags",timeout=15) as response:
            models=[m["name"] for m in read_json_bounded(response,max_bytes=1024*1024)["models"]]
    except HTTPError as error:
        error.close()
        raise
    override=os.environ.get("WRITER_LOCAL_MODEL")
    if override:
        if override not in models or "gemma" not in override.lower():
            raise ValueError("Configured Gemma model is not installed")
        return override
    preferred=[m for m in models if "gemma4" in m.lower() and "12b" in m.lower()]
    if len(preferred)==1:
        return preferred[0]
    if len(preferred)>1:
        raise ValueError("Multiple installed Gemma 4 12B variants; configure WRITER_LOCAL_MODEL")
    raise ValueError("Preferred Gemma 4 12B is not installed; configure an installed Gemma model")


def decode_object(content):
    """Allow an enclosing Markdown JSON fence, never arbitrary prose or repaired JSON."""
    if not isinstance(content,str):
        raise ValueError("Missing local JSON response")
    content=content.strip()
    if content.startswith("```json") and content.endswith("```"):
        content=content[7:-3].strip()
    elif content.startswith("```") and content.endswith("```"):
        content=content[3:-3].strip()
    result=json.loads(content)
    if not isinstance(result,dict):
        raise ValueError("Expected a JSON object")
    return result


class LocalStructuredModel:
    def __init__(self,config):
        self.config=config
        self.native_schema=True
        self.last_context_usage=None
        # Opt-in local-only diagnostics, used by the preparation worker.
        self.request_capture=None
        self.response_capture=None

    def _chat(self,payload):
        c=self.config
        from src.writer.resources import require_local_headroom
        require_local_headroom(c.host)
        request=Request(c.host.rstrip("/")+"/api/chat",data=json.dumps(payload).encode(),
            headers={"Content-Type":"application/json"},method="POST")
        if self.request_capture is not None:
            self.request_capture(payload)
        with urlopen(request,timeout=c.timeout) as response:
            data=read_json_bounded(response)
        self.last_context_usage=observed_usage(self.last_context_usage or {},data)
        if self.response_capture is not None:
            self.response_capture(data)
        if not data.get("done") or data.get("done_reason")=="length":
            raise ValueError("Incomplete local structured response")
        return decode_object(data["message"]["content"])

    def __call__(self,prompt,schema):
        c=self.config
        payload={"model":c.model,"messages":[{"role":"user","content":prompt}],
            "stream":False,"think":False,"keep_alive":c.keep_alive_seconds,"options":{
                "temperature":0,"num_ctx":c.context_tokens,"num_predict":c.max_output_tokens}}
        if self.native_schema:
            self.last_context_usage=context_plan(prompt,schema=schema,
                context_tokens=c.context_tokens,output_tokens=c.max_output_tokens)
            try:
                return self._chat(payload|{"format":schema})
            except HTTPError as e:
                try:
                    detail=e.read(1024).decode(errors="replace")
                finally:
                    e.close()
                if e.code!=501 or "structured output is unavailable" not in detail.lower():
                    raise
                self.native_schema=False
                print("LOCAL_SCHEMA_FALLBACK MLX native structured output unavailable; strict JSON prompting",flush=True)
        # MLX accepts ordinary completion. Pydantic still validates each result.
        payload["messages"]=[{"role":"user","content":prompt+
            "\nOUTPUT JSON SCHEMA:\n"+json.dumps(schema,separators=(",",":"))+
            "\nReturn a single valid JSON object conforming to this schema. No prose or code fences."}]
        self.last_context_usage=context_plan(payload["messages"][0]["content"],
            context_tokens=c.context_tokens,output_tokens=c.max_output_tokens)
        try:
            return self._chat(payload)
        except HTTPError as error:
            error.close()
            raise
