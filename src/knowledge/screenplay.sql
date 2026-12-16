CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS screenplay_documents (
 document_id text PRIMARY KEY,
 filename text NOT NULL,
 title text NOT NULL CHECK (length(btrim(title))>0),
 genre text[] NOT NULL CHECK (cardinality(genre)>0),
 release_year integer NOT NULL CHECK (release_year BETWEEN 1888 AND 2100),
 page_count integer NOT NULL CHECK (page_count > 0),
 source_sha256 text NOT NULL
);
CREATE TABLE IF NOT EXISTS taxonomy (
 category_id text NOT NULL,
 category_name text NOT NULL,
 subcategory_id text PRIMARY KEY,
 subcategory_name text NOT NULL
);
CREATE TABLE IF NOT EXISTS screenplay_knowledge (
 knowledge_id text PRIMARY KEY,
 passage_id text NOT NULL,
 document_id text NOT NULL REFERENCES screenplay_documents(document_id),
 subcategory_id text NOT NULL REFERENCES taxonomy(subcategory_id),
 subcategory_rank integer NOT NULL CHECK (subcategory_rank BETWEEN 1 AND 8),
 subcategory_explanation text NOT NULL CHECK (length(btrim(subcategory_explanation)) > 0),
 passage_explanation text NOT NULL,
 original_text bytea NOT NULL CHECK (octet_length(original_text)>0),
 start_line integer NOT NULL CHECK (start_line>=1),
 end_exclusive integer NOT NULL CHECK (end_exclusive>start_line),
 text_sha256 text NOT NULL,
 embedding vector(1024),
 embedding_model text,
 embedding_input_sha256 text,
 UNIQUE(passage_id,subcategory_id),
 UNIQUE(passage_id,subcategory_rank),
 CHECK ((embedding IS NULL AND embedding_model IS NULL AND embedding_input_sha256 IS NULL)
 OR (embedding IS NOT NULL AND embedding_model IS NOT NULL AND embedding_input_sha256 IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS screenplay_subcategory_lookup ON screenplay_knowledge(subcategory_id);
CREATE INDEX IF NOT EXISTS screenplay_passage_lookup ON screenplay_knowledge(passage_id);
