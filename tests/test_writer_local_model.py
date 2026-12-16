import json
from io import BytesIO
from urllib.error import HTTPError
import pytest
from src.writer.local_model import LocalModelConfig,LocalStructuredModel,decode_object

def test_mlx_fallback_only_for_verified_unsupported_response(monkeypatch):
    model=LocalStructuredModel(LocalModelConfig(model="gemma4:12b"))
    calls=[]
    def chat(payload):
        calls.append(payload)
        if "format" in payload:
            raise HTTPError("http://localhost",501,"Not implemented",{},BytesIO(b'{"error":"structured output is unavailable"}'))
        assert "OUTPUT JSON SCHEMA" in payload["messages"][0]["content"]
        return {"answer":"ok"}
    monkeypatch.setattr(model,"_chat",chat)
    assert model("Prompt",{"type":"object"})=={"answer":"ok"}
    assert model("Again",{"type":"object"})=={"answer":"ok"}
    assert len(calls)==3
    assert sum("format" in p for p in calls)==1

def test_decode():
    assert decode_object('```json\n{"x":1}\n```')=={"x":1}
    with pytest.raises(ValueError): decode_object("[]")
    with pytest.raises(ValueError): decode_object('prose {"x":1}')


def test_local_catalog_excludes_embedding_and_noncompletion_models(monkeypatch):
    from src.writer import local_model
    tags={"models":[{"name":"qwen3-embedding:0.6b","size":639000000},
                    {"name":"nomic-embed-text:latest","size":274000000},
                    {"name":"gemma4:12b","size":7700000000},
                    {"name":"qwen3:14b","size":9300000000},
                    {"name":"other:latest","size":1}]}
    def fetch(request,timeout):
        if isinstance(request,str):
            return BytesIO(json.dumps(tags).encode())
        name=json.loads(request.data)["model"]
        return BytesIO(json.dumps({"capabilities":["embedding" if name=="other:latest" else "completion"]}).encode())
    monkeypatch.setattr(local_model,"urlopen",fetch)
    assert local_model.local_model_catalog()==[{"model":"gemma4:12b","size_bytes":7700000000},{"model":"qwen3:14b","size_bytes":9300000000}]
    assert local_model.require_local_model("qwen3:14b")=="qwen3:14b"
    with pytest.raises(ValueError):
        local_model.require_local_model("nomic-embed-text:latest")


@pytest.mark.parametrize("temperature",[0.5,0.75,1.0,1.25])
def test_writer_temperature_changes_only_writer_sampler(temperature):
    from src.writer.scene_writing import LocalScreenplayWriter,WritingOptions
    writer=LocalScreenplayWriter(model="qwen3:14b",temperature=temperature)
    options=WritingOptions(local_model=writer.model,writing_temperature=temperature,revisions=[])
    assert options.writing_temperature==writer.generation_settings(500)["options"]["temperature"]
    assert options.local_model=="qwen3:14b"
