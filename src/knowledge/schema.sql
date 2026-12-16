CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS knowledge_documents (
    document_id text PRIMARY KEY,
    collection text NOT NULL CHECK (collection IN ('craft', 'screenplays')),
    source text NOT NULL,
    source_sha256 text NOT NULL,
    UNIQUE (collection, source, source_sha256)
);

CREATE TABLE IF NOT EXISTS knowledge_taxonomy (
    label_id text PRIMARY KEY,
    description text NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_passages (
    passage_id text PRIMARY KEY,
    document_id text NOT NULL REFERENCES knowledge_documents(document_id),
    start_line integer NOT NULL CHECK (start_line >= 1),
    end_exclusive integer NOT NULL CHECK (end_exclusive > start_line),
    start_page integer NOT NULL CHECK (start_page >= 1),
    start_page_line integer NOT NULL CHECK (start_page_line >= 1),
    end_page integer,
    end_page_line integer,
    original_text bytea NOT NULL CHECK (octet_length(original_text) > 0),
    text_sha256 text NOT NULL,
    reason text NOT NULL CHECK (length(btrim(reason)) > 0),
    embedding vector(1024),
    embedding_model text,
    embedding_input_sha256 text,
    UNIQUE (document_id, start_line, end_exclusive),
    CHECK ((embedding IS NULL AND embedding_model IS NULL AND embedding_input_sha256 IS NULL)
        OR (embedding IS NOT NULL AND embedding_model IS NOT NULL AND embedding_input_sha256 IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS knowledge_passage_labels (
    passage_id text NOT NULL REFERENCES knowledge_passages(passage_id) ON DELETE CASCADE,
    label_id text NOT NULL REFERENCES knowledge_taxonomy(label_id),
    reason text NOT NULL CHECK (length(btrim(reason)) > 0),
    ordinal integer NOT NULL CHECK (ordinal BETWEEN 1 AND 8),
    PRIMARY KEY (passage_id, label_id),
    UNIQUE (passage_id, ordinal)
);

CREATE INDEX IF NOT EXISTS knowledge_labels_lookup
    ON knowledge_passage_labels (label_id, passage_id);
CREATE INDEX IF NOT EXISTS knowledge_documents_collection
    ON knowledge_documents (collection, document_id);

-- Upgrade the existing partial import without changing a single UTF-8 byte.
DO $$
DECLARE constraint_name text;
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name='knowledge_passages'
        AND column_name='original_text' AND data_type='text') THEN
        FOR constraint_name IN SELECT conname FROM pg_constraint
            WHERE conrelid='knowledge_passages'::regclass AND contype='c'
            AND pg_get_constraintdef(oid) LIKE '%original_text%'
        LOOP
            EXECUTE format('ALTER TABLE knowledge_passages DROP CONSTRAINT %I', constraint_name);
        END LOOP;
        ALTER TABLE knowledge_passages ALTER COLUMN original_text TYPE bytea
            USING convert_to(original_text, 'UTF8');
        ALTER TABLE knowledge_passages ADD CONSTRAINT knowledge_original_nonempty
            CHECK (octet_length(original_text)>0);
    END IF;
END $$;
