"""Small local film catalog. Genres are curated retrieval tags, not an external rating service."""
import json
from pathlib import Path
from pydantic import BaseModel, ConfigDict, Field, field_validator

GENRES={"Action","Adventure","Biography","Comedy","Crime","Drama","Family","Fantasy","History","Horror","Musical","Mystery","Romance","Science Fiction","Sport","Thriller","War","Western"}

class FilmMetadata(BaseModel):
    model_config=ConfigDict(extra="forbid",frozen=True)
    title: str=Field(min_length=1)
    release_year: int=Field(ge=1888,le=2100)
    genre: list[str]=Field(min_length=1)
    @field_validator("genre")
    @classmethod
    def validate_genre(cls, values):
        if len(set(values))!=len(values) or not set(values)<=GENRES:
            raise ValueError("Unknown or duplicate genre")
        return values

def load_metadata():
    raw=json.loads(Path(__file__).with_name("screenplay_metadata.json").read_text(encoding="utf-8"))
    return {name:FilmMetadata.model_validate(record) for name,record in raw.items()}
