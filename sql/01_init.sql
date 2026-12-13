-- OpsPilotAI — PostgreSQL initialisation script
-- Runs automatically when the Docker container first boots (docker-entrypoint-initdb.d).
--
-- Only enables pgvector. The schema_embeddings table is owned and created on demand by
-- opspilot-ai-engine (POST /v1/schema/index), so its shape and vector dimensions are
-- defined in one place: the engine's EMBEDDING_DIMENSIONS setting.

CREATE EXTENSION IF NOT EXISTS vector;
