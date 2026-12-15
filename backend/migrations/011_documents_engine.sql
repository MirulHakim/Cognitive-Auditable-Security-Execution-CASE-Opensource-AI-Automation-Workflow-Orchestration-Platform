-- CASE — Multi-format document library
-- 011: uploaded templates + generated documents, scoped to workspace/person.
--
-- The existing identity table uses TEXT operator ids (`operators.operator_id`),
-- so these foreign keys follow the live schema rather than inventing UUID
-- operator ids. Template/generation ids themselves are UUIDs.
--
-- Run as case_owner (src/storage/migrate.py); case_app gets the grants below.

CREATE TABLE IF NOT EXISTS document_templates (
    template_id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id         UUID NOT NULL,
    scope                TEXT NOT NULL CHECK (scope IN ('WORKSPACE', 'PERSONAL')),
    operator_id          TEXT NULL REFERENCES operators(operator_id) ON DELETE CASCADE,
    name                 TEXT NOT NULL CHECK (btrim(name) <> ''),
    description          TEXT NULL,
    format               TEXT NOT NULL CHECK (format IN ('DOCX', 'XLSX', 'PDF', 'JSON')),
    storage_path         TEXT NOT NULL CHECK (btrim(storage_path) <> ''),
    original_filename    TEXT NOT NULL CHECK (btrim(original_filename) <> ''),
    size_bytes           BIGINT NOT NULL CHECK (size_bytes > 0),
    placeholders_json    JSONB NOT NULL DEFAULT '[]'::jsonb,
    layout_blueprint_html TEXT NULL,
    created_by           TEXT NOT NULL REFERENCES operators(operator_id),
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT document_templates_scope_owner_check CHECK (
        (scope = 'WORKSPACE' AND operator_id IS NULL)
        OR (scope = 'PERSONAL' AND operator_id IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_document_templates_workspace
    ON document_templates (workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_document_templates_owner
    ON document_templates (operator_id, created_at DESC)
    WHERE scope = 'PERSONAL';
CREATE INDEX IF NOT EXISTS idx_document_templates_scope_format
    ON document_templates (workspace_id, scope, format);

CREATE TABLE IF NOT EXISTS generated_documents (
    document_id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id         UUID NOT NULL,
    scope                TEXT NOT NULL CHECK (scope IN ('WORKSPACE', 'PERSONAL')),
    operator_id          TEXT NOT NULL REFERENCES operators(operator_id) ON DELETE CASCADE,
    template_id          UUID NULL REFERENCES document_templates(template_id) ON DELETE SET NULL,
    workflow_instance_id UUID NULL REFERENCES workflow_instances(instance_id) ON DELETE SET NULL,
    name                 TEXT NOT NULL CHECK (btrim(name) <> ''),
    format               TEXT NOT NULL CHECK (format IN ('DOCX', 'XLSX', 'PDF', 'JSON')),
    mime_type            TEXT NOT NULL CHECK (btrim(mime_type) <> ''),
    storage_path         TEXT NOT NULL CHECK (btrim(storage_path) <> ''),
    size_bytes           BIGINT NOT NULL CHECK (size_bytes > 0),
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_generated_documents_workspace
    ON generated_documents (workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_generated_documents_owner
    ON generated_documents (operator_id, created_at DESC)
    WHERE scope = 'PERSONAL';
CREATE INDEX IF NOT EXISTS idx_generated_documents_template
    ON generated_documents (template_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_generated_documents_instance
    ON generated_documents (workflow_instance_id, created_at DESC);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON document_templates, generated_documents TO case_app';
    END IF;
END $$;
