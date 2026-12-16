"""One original-text vector per unique passage, separate from explanation vectors."""
from psycopg import sql
from src.knowledge.database import vector_literal
from src.knowledge.records import digest


class PassageVectors:
    def __init__(self, database, collection):
        if collection not in ("craft", "screenplays"):
            raise ValueError("Unknown collection")
        self.database = database
        self.prefix = "craft" if collection == "craft" else "screenplay"
        self.knowledge = sql.Identifier(self.prefix + "_knowledge")
        self.documents = sql.Identifier(self.prefix + "_documents")
        self.table = sql.Identifier(self.prefix + "_passage_vectors")

    def initialize(self):
        with self.database.connect() as conn:
            conn.execute(sql.SQL("""CREATE TABLE IF NOT EXISTS {} (
                passage_id text PRIMARY KEY,
                document_id text NOT NULL REFERENCES {}(document_id),
                text_sha256 text NOT NULL,
                embedding_model text NOT NULL,
                embedding vector(1024) NOT NULL
            )""").format(self.table, self.documents))

    def sources(self, document_id=None):
        """Validate unique original bytes and provenance before making any calls."""
        where = sql.SQL("") if document_id is None else sql.SQL("WHERE document_id=%s")
        params = () if document_id is None else (document_id,)
        with self.database.connect() as conn:
            rows = conn.execute(sql.SQL("""SELECT DISTINCT passage_id,document_id,
                original_text,text_sha256 FROM {} {} ORDER BY passage_id""").format(
                self.knowledge, where), params).fetchall()
        seen = set()
        for row in rows:
            if row["passage_id"] in seen:
                raise ValueError("Inconsistent original passage across taxonomy labels")
            seen.add(row["passage_id"])
            row["text"] = bytes(row.pop("original_text")).decode("utf-8")
            if digest(row["text"]) != row["text_sha256"] or not row["text"].strip():
                raise ValueError("Original passage integrity check failed")
        return rows

    def backfill(self, embedder, document_id=None, progress=None, *, lock_held=False):
        """Checkpoint each batch; reuse matching vectors on restart.

        The document ingestion caller already owns the same advisory lock.
        """
        if not lock_held:
            with self.database.connect() as lock:
                lock.execute("SELECT pg_advisory_lock(hashtext(%s))", (self.prefix+"_incremental",))
                return self.backfill(embedder, document_id, progress, lock_held=True)
        self.initialize()
        rows = self.sources(document_id)
        model = embedder.config.model
        with self.database.connect() as conn:
            existing = {r["passage_id"]: r for r in conn.execute(sql.SQL(
                "SELECT passage_id,document_id,text_sha256,embedding_model FROM {}"
            ).format(self.table))}
        pending = [r for r in rows if not self.matches(existing.get(r["passage_id"]), r, model)]
        reused = len(rows)-len(pending)
        if progress:
            progress(reused, len(rows))
        size = embedder.config.batch_size
        for offset in range(0,len(pending),size):
            batch = pending[offset:offset+size]
            vectors = embedder.embed_documents([r["text"] for r in batch])
            if len(vectors) != len(batch):
                raise ValueError("Passage embedding count mismatch")
            with self.database.connect() as conn:
                for row, vector in zip(batch, vectors):
                    conn.execute(sql.SQL("""INSERT INTO {} (passage_id,document_id,text_sha256,
                        embedding_model,embedding) VALUES (%s,%s,%s,%s,%s::vector)
                        ON CONFLICT(passage_id) DO UPDATE SET document_id=EXCLUDED.document_id,
                        text_sha256=EXCLUDED.text_sha256, embedding_model=EXCLUDED.embedding_model,
                        embedding=EXCLUDED.embedding""").format(self.table),
                        (row["passage_id"],row["document_id"],row["text_sha256"],model,vector_literal(vector)))
            if progress:
                progress(reused+min(offset+len(batch),len(pending)),len(rows))
        self.verify(rows,model,document_id)
        return len(pending),reused

    @staticmethod
    def matches(saved, source, model):
        return saved is not None and saved["document_id"] == source["document_id"] and \
            saved["text_sha256"] == source["text_sha256"] and saved["embedding_model"] == model

    def verify(self, rows, model, document_id=None):
        where = sql.SQL("") if document_id is None else sql.SQL("WHERE document_id=%s")
        params = () if document_id is None else (document_id,)
        with self.database.connect() as conn:
            saved = {r["passage_id"]:r for r in conn.execute(sql.SQL(
                "SELECT passage_id,document_id,text_sha256,embedding_model,vector_dims(embedding) AS dims FROM {} {}"
            ).format(self.table,where),params)}
        if len(saved)!=len(rows) or any(not self.matches(saved.get(r["passage_id"]),r,model)
             or saved[r["passage_id"]]["dims"] != 1024 for r in rows):
            raise ValueError("Passage vector verification failed")
