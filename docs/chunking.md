# Semantic chunking

The model selects complete units, not fixed-size chunks. A character budget limits the visible input window, not the output passage size. If a unit extends beyond the current window, expand the window or stop for review. All text is copied directly from numbered source lines; non-content and uncertain material remain in the output.

The callable model interface supports different providers. The included Ollama adapter is optional and makes no requests at initialization. For a production frontier teacher, supply a separately approved frontier-model callable. Do not automatically reclassify processed documents.

Example (do not run alongside active classification):

```python
from src.chunking.semantic import SemanticChunker
from src.chunking.ollama import OllamaBoundaryModel

model = OllamaBoundaryModel(model="YOUR_INSTALLED_MODEL")
chunker = SemanticChunker(
    model,
    instructions="Identify complete instructional passages with supporting examples."
)
chunker.chunk_document("path/to/cleaned/document", "data/chunks/document.jsonl")
```

For screenplays specify complete scenes including action, character cues and dialogue, including scenes spanning pages. Preserve verbatim extracted text. For craft books specify complete instructional passages; summaries belong to a subsequent separate stage. No screenplay summarization.

Limitations: model judgments require actual review; character budgets are not token counts; JSONL is written only after the entire document has been segmented, so chunking does not yet have resumable checkpoints. Tests simulate model output; no live model is called by CI.

API reference: https://docs.ollama.com/api/chat
