"""Screenplay knowledge, one row and one vector per assigned subcategory."""
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.knowledge.records import KnowledgePassage, digest, identity
from src.knowledge.database import vector_literal


class ScreenplayRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    knowledge_id: str
    passage_id: str
    document_id: str
    subcategory_id: str
    subcategory_rank: int = Field(ge=1, le=8)
    subcategory_explanation: str = Field(min_length=1)
    passage_explanation: str = Field(min_length=1)
    original_text: str = Field(min_length=1)
    start_line: int = Field(ge=1)
    end_exclusive: int
    text_sha256: str

    @model_validator(mode="after")
    def validate_row(self):
        if self.end_exclusive <= self.start_line or digest(self.original_text) != self.text_sha256:
            raise ValueError("Invalid original passage")
        if self.knowledge_id != identity([self.passage_id, self.subcategory_id]):
            raise ValueError("Invalid knowledge identity")
        if not self.subcategory_explanation.strip() or not self.passage_explanation.strip():
            raise ValueError("Missing explanation")
        return self

    @classmethod
    def from_passage(cls, passage: KnowledgePassage):
        if passage.collection != "screenplays":
            raise ValueError("Screenplay knowledge accepts screenplays only")
        return [cls(knowledge_id=identity([passage.passage_id, label.id]),
                    passage_id=passage.passage_id, document_id=passage.document_id,
                    subcategory_id=label.id, subcategory_rank=rank,
                    subcategory_explanation=label.reason, passage_explanation=passage.reason,
                    original_text=passage.text, start_line=passage.start,
                    end_exclusive=passage.end_exclusive, text_sha256=passage.text_sha256)
                for rank,label in enumerate(passage.labels,1)]


class ScreenplayDatabase:
    def __init__(self, dsn):
        self.dsn = dsn

    def connect(self):
        return psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=5)

    def initialize(self):
        with self.connect() as conn:
            conn.execute(Path(__file__).with_name("screenplay.sql").read_text(encoding="utf-8"))

    def ingest(self, document, taxonomy, rows):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.executemany("""INSERT INTO taxonomy VALUES (%s,%s,%s,%s)
                    ON CONFLICT(subcategory_id) DO UPDATE SET category_id=EXCLUDED.category_id,
                    category_name=EXCLUDED.category_name,subcategory_name=EXCLUDED.subcategory_name""", taxonomy)
                cur.execute("""INSERT INTO screenplay_documents (document_id,filename,title,genre,release_year,page_count,source_sha256) VALUES (%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT(document_id) DO UPDATE SET page_count=EXCLUDED.page_count,title=EXCLUDED.title,genre=EXCLUDED.genre,release_year=EXCLUDED.release_year""", document)
                for r in rows:
                    if r.document_id != document[0]:
                        raise ValueError("Document mismatch")
                    h=digest(r.subcategory_explanation)
                    cur.execute("""INSERT INTO screenplay_knowledge (
                        knowledge_id,passage_id,document_id,subcategory_id,subcategory_rank,
                        subcategory_explanation,passage_explanation,original_text,start_line,end_exclusive,text_sha256)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT(knowledge_id) DO UPDATE SET
                        subcategory_rank=EXCLUDED.subcategory_rank,
                        subcategory_explanation=EXCLUDED.subcategory_explanation,
                        passage_explanation=EXCLUDED.passage_explanation,
                        embedding=CASE WHEN screenplay_knowledge.embedding_input_sha256=%s THEN screenplay_knowledge.embedding ELSE NULL END,
                        embedding_model=CASE WHEN screenplay_knowledge.embedding_input_sha256=%s THEN screenplay_knowledge.embedding_model ELSE NULL END,
                        embedding_input_sha256=CASE WHEN screenplay_knowledge.embedding_input_sha256=%s THEN screenplay_knowledge.embedding_input_sha256 ELSE NULL END
                        """,(r.knowledge_id,r.passage_id,r.document_id,r.subcategory_id,r.subcategory_rank,
                             r.subcategory_explanation,r.passage_explanation,r.original_text.encode("utf-8"),
                             r.start_line,r.end_exclusive,r.text_sha256,h,h,h))

    def store_embeddings(self, rows, vectors, model):
        if len(rows)!=len(vectors):
            raise ValueError("Embedding count mismatch")
        with self.connect() as conn:
            for r,v in zip(rows,vectors):
                result=conn.execute("""UPDATE screenplay_knowledge SET embedding=%s::vector,
                    embedding_model=%s,embedding_input_sha256=%s WHERE knowledge_id=%s
                    AND subcategory_explanation=%s""",
                    (vector_literal(v),model,digest(r.subcategory_explanation),r.knowledge_id,r.subcategory_explanation))
                if result.rowcount!=1:
                    raise ValueError("Missing or changed knowledge row")

    def search(self, subcategory_ids, query_vector=None, model="qwen3-embedding:0.6b",
               limit=20, excluded_passage_ids=(), genres=(), year_min=None, year_max=None):
        if not subcategory_ids or not 1<=limit<=100:
            raise ValueError("Invalid search")
        params=[list(subcategory_ids),list(excluded_passage_ids)]
        where="WHERE k.subcategory_id=ANY(%s::text[]) AND NOT(k.passage_id=ANY(%s::text[]))"
        if year_min is not None and year_max is not None and year_min > year_max:
            raise ValueError("Invalid release year range")
        if genres:
            where+=" AND d.genre && %s::text[]"
            params.append(list(genres))
        if year_min is not None:
            where+=" AND d.release_year >= %s"
            params.append(year_min)
        if year_max is not None:
            where+=" AND d.release_year <= %s"
            params.append(year_max)
        score="NULL::double precision"
        order="knowledge_id"
        if query_vector is not None:
            score="1-(k.embedding <=> %s::vector)"
            params.insert(0,vector_literal(query_vector))
            where+=" AND k.embedding_model=%s AND k.embedding IS NOT NULL"
            params.append(model)
            order="similarity DESC,knowledge_id"
        with self.connect() as conn:
            return conn.execute(f"""SELECT k.knowledge_id,k.passage_id,d.filename,d.title,d.genre,d.release_year,
                t.category_id,t.category_name,k.subcategory_id,t.subcategory_name,
                k.subcategory_rank,k.subcategory_explanation,{score} AS similarity
                FROM screenplay_knowledge k JOIN taxonomy t USING(subcategory_id)
                JOIN screenplay_documents d USING(document_id)
                {where} ORDER BY {order} LIMIT %s""",(*params,limit)).fetchall()

    def get_passage(self, knowledge_id):
        with self.connect() as conn:
            row=conn.execute("SELECT * FROM screenplay_knowledge WHERE knowledge_id=%s",(knowledge_id,)).fetchone()
            if row is not None:
                row["original_text"]=bytes(row["original_text"]).decode("utf-8")
                row.pop("embedding")
            return row
