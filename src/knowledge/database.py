"""Local PostgreSQL connection, transactional ingestion and exact vector search."""
import math
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from src.knowledge.records import KnowledgePassage, digest


def vector_literal(vector):
    if len(vector) != 1024 or any(type(x) not in (int, float) or not math.isfinite(x) for x in vector) or not any(vector):
        raise ValueError("Expected a finite nonzero 1024-dimensional vector")
    return "[" + ",".join(str(float(x)) for x in vector) + "]"


class KnowledgeDatabase:
    def __init__(self, dsn="dbname=ai_writing_engine"):
        self.dsn = dsn

    def connect(self):
        return psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=5)

    def initialize(self):
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        with self.connect() as conn:
            conn.execute(schema)

    def ingest(self, taxonomy: dict[str, str], passages: list[KnowledgePassage]):
        """One atomic transaction. Preserve vectors only if their input is unchanged."""
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO knowledge_taxonomy VALUES (%s,%s) ON CONFLICT(label_id) DO UPDATE SET description=EXCLUDED.description",
                    list(taxonomy.items()))
                for p in passages:
                    if any(label.id not in taxonomy for label in p.labels):
                        raise ValueError("Unknown taxonomy ID")
                    cur.execute("INSERT INTO knowledge_documents VALUES (%s,%s,%s,%s) ON CONFLICT(document_id) DO NOTHING",
                                (p.document_id, p.collection, p.source, p.source_sha256))
                    end = p.end_exclusive_page_line or (None, None)
                    cur.execute("""
                        INSERT INTO knowledge_passages (
                            passage_id, document_id, start_line, end_exclusive,
                            start_page, start_page_line, end_page, end_page_line,
                            original_text, text_sha256, reason)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT(passage_id) DO UPDATE SET
                            reason=EXCLUDED.reason,
                            embedding=CASE WHEN knowledge_passages.embedding_input_sha256=%s THEN knowledge_passages.embedding ELSE NULL END,
                            embedding_model=CASE WHEN knowledge_passages.embedding_input_sha256=%s THEN knowledge_passages.embedding_model ELSE NULL END,
                            embedding_input_sha256=CASE WHEN knowledge_passages.embedding_input_sha256=%s THEN knowledge_passages.embedding_input_sha256 ELSE NULL END
                        """, (p.passage_id,p.document_id,p.start,p.end_exclusive,*p.start_page_line,*end,p.text.encode('utf-8'),p.text_sha256,p.reason,
                              *([digest(p.embedding_text)]*3)))
                    cur.execute("DELETE FROM knowledge_passage_labels WHERE passage_id=%s", (p.passage_id,))
                    cur.executemany("INSERT INTO knowledge_passage_labels VALUES (%s,%s,%s,%s)",
                                    [(p.passage_id,label.id,label.reason,i) for i,label in enumerate(p.labels,1)])

    def store_embedding(self, passage: KnowledgePassage, vector, model: str):
        with self.connect() as conn:
            cur = conn.execute("""UPDATE knowledge_passages SET embedding=%s::vector,
                embedding_model=%s, embedding_input_sha256=%s WHERE passage_id=%s""",
                (vector_literal(vector),model,digest(passage.embedding_text),passage.passage_id))
            if cur.rowcount != 1:
                raise ValueError("Unknown passage ID")

    def search(self, collection, label_ids, query_vector=None, model="qwen3-embedding:0.6b",
               limit=20, offset=0, excluded_ids=()):
        """Filter first by taxonomy; optionally rank by cosine distance."""
        if collection not in ("craft","screenplays") or not label_ids or not 1<=limit<=100 or offset<0:
            raise ValueError("Invalid retrieval parameters")
        params = [collection, list(label_ids), list(excluded_ids)]
        where = """WHERE d.collection=%s AND EXISTS (
            SELECT 1 FROM knowledge_passage_labels l
            WHERE l.passage_id=p.passage_id AND l.label_id=ANY(%s::text[]))
            AND NOT (p.passage_id=ANY(%s::text[]))"""
        if query_vector is None:
            score = "NULL::double precision"
            order = "p.passage_id"
        else:
            score = "1-(p.embedding <=> %s::vector)"
            params.insert(0,vector_literal(query_vector))
            where += " AND p.embedding_model=%s AND p.embedding IS NOT NULL"
            params.append(model)
            order = "similarity DESC,p.passage_id"
        with self.connect() as conn:
            return conn.execute(f"""SELECT p.passage_id,d.source,p.start_line,p.end_exclusive,
                p.reason,{score} AS similarity,
                (SELECT jsonb_agg(jsonb_build_object('id',l.label_id,'reason',l.reason) ORDER BY l.ordinal)
                 FROM knowledge_passage_labels l WHERE l.passage_id=p.passage_id) AS labels
                FROM knowledge_passages p JOIN knowledge_documents d USING(document_id)
                {where} ORDER BY {order} LIMIT %s OFFSET %s""",
                (*params,limit,offset)).fetchall()

    def get_passage(self, passage_id):
        with self.connect() as conn:
            row = conn.execute("""SELECT p.passage_id,d.source,d.collection,p.original_text,
                p.start_line,p.end_exclusive,p.reason,
                (SELECT jsonb_agg(jsonb_build_object('id',l.label_id,'reason',l.reason) ORDER BY l.ordinal)
                 FROM knowledge_passage_labels l WHERE l.passage_id=p.passage_id) AS labels
                FROM knowledge_passages p JOIN knowledge_documents d USING(document_id)
                WHERE p.passage_id=%s""",(passage_id,)).fetchone()
            if row is not None:
                row["original_text"] = bytes(row["original_text"]).decode("utf-8")
            return row
