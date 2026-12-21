-- CASE — Document Generator formats
-- 023: allow HTML managed templates and HTML, CSV and PPTX generated documents.
-- Existing DOCX, XLSX, PDF and JSON rows are unchanged.

ALTER TABLE document_templates
    DROP CONSTRAINT IF EXISTS document_templates_format_check;
ALTER TABLE document_templates
    ADD CONSTRAINT document_templates_format_check
    CHECK (format IN ('DOCX', 'XLSX', 'PDF', 'JSON', 'HTML'));

ALTER TABLE generated_documents
    DROP CONSTRAINT IF EXISTS generated_documents_format_check;
ALTER TABLE generated_documents
    ADD CONSTRAINT generated_documents_format_check
    CHECK (format IN ('DOCX', 'XLSX', 'PDF', 'JSON', 'HTML', 'CSV', 'PPTX'));
