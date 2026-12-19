import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  FiAlertCircle,
  FiCheckCircle,
  FiCode,
  FiDownload,
  FiEye,
  FiFileText,
  FiFolder,
  FiPlay,
  FiRefreshCw,
  FiTrash2,
  FiUploadCloud,
  FiUser,
  FiUsers,
  FiX,
} from "react-icons/fi";
import ConfirmModal from "../../components/ConfirmModal";
import { useAutoRefresh } from "../../hooks/useAutoRefresh";
import { useSectionTour } from "../../components/tour/useTour";
import { DOCUMENTS_TOUR, TOUR_SECTIONS } from "../../components/tour/tourSteps";
import {
  deleteDocumentTemplate,
  deleteGeneratedDocument,
  downloadDocument,
  errorMessage,
  listDocuments,
  previewDocumentTemplate,
  previewGeneratedDocument,
  testGenerateDocument,
  uploadDocumentTemplate,
} from "../../api/client";
import type {
  DocumentFormat,
  DocumentScope,
  DocumentTemplate,
  DocumentTemplatePreview,
  DocumentsResponse,
  GeneratedDocument,
  GeneratedDocumentPreview,
} from "../../api/types";

type Tab = "personal" | "workspace";
type FormatFilter = "ALL" | DocumentFormat;

const FORMAT_STYLE: Record<DocumentFormat, string> = {
  DOCX: "border-info/30 bg-info/10 text-info",
  XLSX: "border-success/30 bg-success/10 text-success",
  PDF: "border-danger/30 bg-danger/10 text-danger",
  JSON: "border-warning/30 bg-warning/10 text-warning",
  HTML: "border-purple-400/30 bg-purple-400/10 text-purple-300",
  CSV: "border-emerald-400/30 bg-emerald-400/10 text-emerald-300",
  PPTX: "border-orange-400/30 bg-orange-400/10 text-orange-300",
};

const FORMATS: DocumentFormat[] = ["DOCX", "XLSX", "PDF", "JSON", "HTML", "CSV", "PPTX"];

function formatBytes(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

function formatDate(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleDateString();
}

function sampleValues(template: DocumentTemplate): Record<string, unknown> {
  const values: Record<string, unknown> = {};
  for (const field of template.placeholders) {
    if (field.key.includes("[]")) continue;
    values[field.key] = `Sample ${field.label}`;
  }
  for (const loop of template.loops) {
    values[loop.name] = [
      Object.fromEntries(
        (loop.fields.length ? loop.fields : [{ key: "value", label: "Value" }]).map(
          (field) => [field.key, `Sample ${field.label}`],
        ),
      ),
    ];
  }
  return values;
}

const DocumentsView: React.FC = () => {
  const [data, setData] = useState<DocumentsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  // A background poll reloads the lists without the loading state, so the page
  // does not flash every few seconds.
  const silentReload = useRef(false);
  const [tab, setTab] = useState<Tab>("personal");
  const [formatFilter, setFormatFilter] = useState<FormatFilter>("ALL");
  const [uploadOpen, setUploadOpen] = useState(false);
  const [testTemplate, setTestTemplate] = useState<DocumentTemplate | null>(null);
  const [templateToPreview, setTemplateToPreview] = useState<DocumentTemplate | null>(null);
  const [templatePreview, setTemplatePreview] = useState<DocumentTemplatePreview | null>(null);
  const [templatePreviewLoading, setTemplatePreviewLoading] = useState(false);
  const [templatePreviewError, setTemplatePreviewError] = useState<string | null>(null);
  const [templateToDelete, setTemplateToDelete] = useState<DocumentTemplate | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [downloading, setDownloading] = useState<string | null>(null);
  const [documentToPreview, setDocumentToPreview] = useState<GeneratedDocument | null>(null);
  const [preview, setPreview] = useState<GeneratedDocumentPreview | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [documentToDelete, setDocumentToDelete] = useState<GeneratedDocument | null>(null);
  const [deletingDocument, setDeletingDocument] = useState(false);

  // Wait for the first list: a tour on skeletons finds no target.
  useSectionTour(TOUR_SECTIONS.documents, DOCUMENTS_TOUR, { enabled: !loading });

  useEffect(() => {
    let cancelled = false;
    const silent = silentReload.current;
    silentReload.current = false;
    if (!silent) setLoading(true);
    listDocuments()
      .then((payload) => {
        if (cancelled) return;
        setData(payload);
        setLoadError(null);
      })
      .catch((error) => {
        if (!cancelled && !silent) setLoadError(errorMessage(error));
      })
      .finally(() => {
        if (!cancelled && !silent) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [reloadKey]);

  const workspaceTemplates = useMemo(() => data?.workspaceTemplates ?? [], [data]);
  const personalTemplates = useMemo(() => data?.personalTemplates ?? [], [data]);
  const workspaceGenerated = useMemo(() => data?.workspaceGenerated ?? [], [data]);
  const personalGenerated = useMemo(() => data?.personalGenerated ?? [], [data]);

  const templates = useMemo(() => {
    const source = tab === "personal" ? personalTemplates : workspaceTemplates;
    return formatFilter === "ALL"
      ? source
      : source.filter((item) => item.format === formatFilter);
  }, [tab, personalTemplates, workspaceTemplates, formatFilter]);

  const generated = useMemo(() => {
    const source = tab === "personal" ? personalGenerated : workspaceGenerated;
    return formatFilter === "ALL"
      ? source
      : source.filter((item) => item.format === formatFilter);
  }, [tab, personalGenerated, workspaceGenerated, formatFilter]);

  const refresh = (silent = false) => {
    if (!silent) setActionError(null);
    silentReload.current = silent;
    setReloadKey((key) => key + 1);
  };

  // Generated documents appear as runs finish, so the list keeps itself current.
  useAutoRefresh(() => refresh(true), 15_000);

  const download = async (
    kind: "templates" | "generated",
    item: DocumentTemplate | GeneratedDocument,
  ) => {
    setDownloading(item.id);
    setActionError(null);
    try {
      await downloadDocument(
        kind,
        item.id,
        "originalFilename" in item ? item.originalFilename || item.name : item.name,
      );
    } catch (error) {
      setActionError(errorMessage(error));
    } finally {
      setDownloading(null);
    }
  };

  const openPreview = async (document: GeneratedDocument) => {
    setDocumentToPreview(document);
    setPreview(null);
    setPreviewError(null);
    setPreviewLoading(true);
    try {
      setPreview(await previewGeneratedDocument(document.id));
    } catch (error) {
      setPreviewError(errorMessage(error));
    } finally {
      setPreviewLoading(false);
    }
  };

  const closePreview = () => {
    setDocumentToPreview(null);
    setPreview(null);
    setPreviewError(null);
  };

  const openTemplatePreview = async (template: DocumentTemplate) => {
    setTemplateToPreview(template);
    setTemplatePreview(null);
    setTemplatePreviewError(null);
    setTemplatePreviewLoading(true);
    try {
      setTemplatePreview(await previewDocumentTemplate(template.id));
    } catch (error) {
      setTemplatePreviewError(errorMessage(error));
    } finally {
      setTemplatePreviewLoading(false);
    }
  };

  const closeTemplatePreview = () => {
    setTemplateToPreview(null);
    setTemplatePreview(null);
    setTemplatePreviewError(null);
  };

  const confirmDeleteDocument = async () => {
    if (!documentToDelete || deletingDocument) return;
    setDeletingDocument(true);
    setActionError(null);
    try {
      await deleteGeneratedDocument(documentToDelete.id);
      setNotice(`Removed ${documentToDelete.name}.`);
      setDocumentToDelete(null);
      refresh();
    } catch (error) {
      setActionError(errorMessage(error));
      setDocumentToDelete(null);
    } finally {
      setDeletingDocument(false);
    }
  };

  const confirmDelete = async () => {
    if (!templateToDelete || deleting) return;
    setDeleting(true);
    setActionError(null);
    try {
      await deleteDocumentTemplate(templateToDelete.id);
      setNotice(`Removed ${templateToDelete.name}.`);
      setTemplateToDelete(null);
      refresh();
    } catch (error) {
      setActionError(errorMessage(error));
      setTemplateToDelete(null);
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className="mx-auto w-full max-w-6xl space-y-6 p-4 text-primary sm:p-6 lg:p-8">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-lg font-bold tracking-tight sm:text-xl">Documents</h1>
            <span className="inline-flex items-center gap-1 rounded-full border border-accent-primary/20 bg-accent-primary/10 px-2.5 py-0.5 text-[10px] font-mono font-medium text-accent-primary">
              <FiFileText className="h-3 w-3" />
              7 formats
            </span>
          </div>
          <p className="mt-1 max-w-2xl text-xs text-muted">
            Upload DOCX, XLSX, PDF, JSON or HTML templates. CASE extracts their
            placeholders, then workflows fill them with structured AI data.
          </p>
        </div>
        <button
          type="button"
          onClick={() => setUploadOpen(true)}
          data-tour="documents-upload"
          className="inline-flex min-h-11 w-full items-center justify-center gap-2 rounded-lg bg-accent-primary px-4 text-sm font-semibold text-accent-contrast transition-colors hover:bg-accent-primary-hover sm:w-auto"
        >
          <FiUploadCloud className="h-4 w-4" />
          Upload template
        </button>
      </div>

      {loadError && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-danger/20 bg-danger/10 px-4 py-3 text-xs"
        >
          <span className="flex items-center gap-2 text-danger">
            <FiAlertCircle className="h-4 w-4 shrink-0" />
            {loadError}
          </span>
          <button
            type="button"
            onClick={() => refresh()}
            className="inline-flex min-h-11 items-center gap-1.5 rounded-lg border border-danger/20 px-3 text-danger hover:bg-danger/10"
          >
            <FiRefreshCw className="h-3 w-3" />
            Retry
          </button>
        </div>
      )}
      {actionError && (
        <div
          role="alert"
          className="flex items-center gap-2 rounded-xl border border-danger/20 bg-danger/10 px-4 py-3 text-xs text-danger"
        >
          <FiAlertCircle className="h-4 w-4 shrink-0" />
          {actionError}
        </div>
      )}
      {notice && (
        <div
          role="status"
          className="flex items-center justify-between gap-2 rounded-xl border border-success/20 bg-success/10 px-4 py-3 text-xs text-success"
        >
          <span className="flex items-center gap-2">
            <FiCheckCircle className="h-4 w-4 shrink-0" />
            {notice}
          </span>
          <button
            type="button"
            onClick={() => setNotice(null)}
            className="min-h-11 min-w-11 rounded-lg hover:bg-success/10"
            aria-label="Dismiss"
          >
            <FiX className="mx-auto h-4 w-4" />
          </button>
        </div>
      )}

      <div
        role="tablist"
        aria-label="Document scope"
        data-tour="documents-scope"
        className="grid grid-cols-1 gap-2 sm:grid-cols-2"
      >
        <button
          type="button"
          role="tab"
          aria-selected={tab === "personal"}
          onClick={() => setTab("personal")}
          className={`flex min-h-11 items-center justify-center gap-2 rounded-lg border px-3 text-sm font-medium transition-colors ${
            tab === "personal"
              ? "border-accent-primary/30 bg-surface text-primary"
              : "border-transparent bg-surface/60 text-muted hover:text-secondary"
          }`}
        >
          <FiUser className="h-4 w-4" />
          Personal Documents
          <span className="rounded-full bg-surface-sunken px-2 py-0.5 text-[10px] font-mono">
            {personalTemplates.length + personalGenerated.length}
          </span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === "workspace"}
          onClick={() => setTab("workspace")}
          className={`flex min-h-11 items-center justify-center gap-2 rounded-lg border px-3 text-sm font-medium transition-colors ${
            tab === "workspace"
              ? "border-accent-primary/30 bg-surface text-primary"
              : "border-transparent bg-surface/60 text-muted hover:text-secondary"
          }`}
        >
          <FiUsers className="h-4 w-4" />
          Workspace Documents
          <span className="rounded-full bg-surface-sunken px-2 py-0.5 text-[10px] font-mono">
            {workspaceTemplates.length + workspaceGenerated.length}
          </span>
        </button>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        {(["ALL", ...FORMATS] as FormatFilter[]).map((format) => (
          <button
            key={format}
            type="button"
            aria-pressed={formatFilter === format}
            onClick={() => setFormatFilter(format)}
            className={`min-h-11 rounded-lg border px-3 text-[11px] font-mono font-semibold transition-colors ${
              formatFilter === format
                ? "border-accent-primary/30 bg-accent-primary/10 text-accent-primary"
                : "border-subtle bg-surface text-muted hover:text-secondary"
            }`}
          >
            {format === "ALL" ? "All" : format}
          </button>
        ))}
      </div>

      {tab === "workspace" && !data?.canManageWorkspace && (
        <div className="flex items-start gap-2.5 rounded-xl border border-subtle bg-surface px-4 py-3 text-xs">
          <FiUsers className="mt-0.5 h-4 w-4 shrink-0 text-accent-primary" />
          <div>
            <p className="font-semibold text-primary">Managed by workspace admins</p>
            <p className="mt-0.5 text-muted">
              You can use and download workspace templates. Only an admin can
              upload or delete them.
            </p>
          </div>
        </div>
      )}

      <section className="space-y-3" data-tour="documents-files">
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-sm font-semibold text-primary">
            Templates <span className="font-normal text-muted">({templates.length})</span>
          </h2>
          <button
            type="button"
            onClick={() => refresh()}
            disabled={loading}
            className="inline-flex min-h-11 items-center gap-1.5 rounded-lg px-2 text-[11px] text-muted hover:text-primary disabled:opacity-50"
          >
            <FiRefreshCw className={`h-3 w-3 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </button>
        </div>

        {loading && templates.length === 0 ? (
          <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
            {[0, 1, 2].map((index) => (
              <div
                key={index}
                className="h-44 animate-pulse rounded-xl border border-subtle bg-surface"
              />
            ))}
          </div>
        ) : templates.length === 0 ? (
          <div
            data-tour="documents-empty"
            className="rounded-xl border border-dashed border-subtle bg-surface/60 px-4 py-10 text-center"
          >
            <FiFolder className="mx-auto h-6 w-6 text-faint" />
            <p className="mt-2 text-sm font-medium text-primary">
              No {tab === "personal" ? "personal" : "workspace"} templates
              {formatFilter === "ALL" ? " yet" : ` in ${formatFilter}`}
            </p>
            <p className="mt-1 text-xs text-muted">
              Upload a template with {"{{placeholders}}"} and they will appear here.
            </p>
            <button
              type="button"
              onClick={() => setUploadOpen(true)}
              className="mt-3 inline-flex min-h-11 items-center justify-center rounded-lg bg-accent-primary px-3.5 text-xs font-semibold text-accent-contrast hover:bg-accent-primary-hover"
            >
              Upload your first template
            </button>
          </div>
        ) : (
          <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
            {templates.map((template) => (
              <article
                key={template.id}
                className="flex min-w-0 flex-col rounded-xl border border-subtle bg-surface p-4 shadow-sm"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="flex min-w-0 items-start gap-2.5">
                    <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-accent-primary/20 bg-accent-primary/10 text-accent-primary">
                      <FiFileText className="h-4 w-4" />
                    </div>
                    <div className="min-w-0">
                      <h3 className="truncate text-sm font-semibold text-primary">
                        {template.name}
                      </h3>
                      <p className="mt-0.5 truncate text-[10px] text-faint">
                        {template.originalFilename || "Template"} ·{" "}
                        {formatBytes(template.sizeBytes)}
                      </p>
                    </div>
                  </div>
                  <span
                    className={`shrink-0 rounded border px-1.5 py-0.5 font-mono text-[9px] font-semibold ${FORMAT_STYLE[template.format]}`}
                  >
                    {template.format}
                  </span>
                </div>

                {template.description && (
                  <p className="mt-2 line-clamp-2 text-[11px] text-muted">
                    {template.description}
                  </p>
                )}

                <div className="mt-3 flex-1">
                  <div className="flex flex-wrap gap-1">
                    {template.placeholders.slice(0, 5).map((field) => (
                      <span
                        key={field.key}
                        className="max-w-full truncate rounded border border-subtle bg-surface-sunken px-1.5 py-0.5 font-mono text-[9px] text-secondary"
                        title={`{{${field.key}}}`}
                      >
                        {`{{${field.key}}}`}
                      </span>
                    ))}
                    {template.placeholders.length > 5 && (
                      <span className="rounded border border-subtle px-1.5 py-0.5 text-[9px] text-faint">
                        +{template.placeholders.length - 5}
                      </span>
                    )}
                    {template.placeholders.length === 0 && (
                      <span className="text-[10px] text-faint">
                        No {"{{placeholders}}"} detected
                      </span>
                    )}
                  </div>
                  <p className="mt-2 text-[10px] text-faint">
                    Uploaded {formatDate(template.createdAt)}
                    {template.loops.length > 0
                      ? ` · ${template.loops.length} repeating block${template.loops.length === 1 ? "" : "s"}`
                      : ""}
                  </p>
                </div>

                <div className="mt-3 flex flex-wrap gap-2 border-t border-subtle pt-3">
                  <button
                    type="button"
                    onClick={() => setTestTemplate(template)}
                    className="inline-flex min-h-11 flex-1 items-center justify-center gap-1.5 rounded-lg border border-accent-primary/30 px-2 text-[11px] font-semibold text-accent-primary hover:bg-accent-primary/10"
                  >
                    <FiPlay className="h-3 w-3" />
                    Test Generate
                  </button>
                  <button
                    type="button"
                    onClick={() => void openTemplatePreview(template)}
                    title="Preview template"
                    aria-label={`Preview ${template.name}`}
                    className="inline-flex min-h-11 items-center justify-center gap-1.5 rounded-lg border border-subtle px-2 text-[11px] text-secondary hover:bg-surface-hover"
                  >
                    <FiEye className="h-3 w-3" />
                  </button>
                  <button
                    type="button"
                    onClick={() => void download("templates", template)}
                    disabled={downloading === template.id}
                    title="Download template"
                    aria-label={`Download ${template.name}`}
                    className="inline-flex min-h-11 items-center justify-center gap-1.5 rounded-lg border border-subtle px-2 text-[11px] text-secondary hover:bg-surface-hover disabled:opacity-50"
                  >
                    <FiDownload className="h-3 w-3" />
                  </button>
                  {(tab === "personal" || data?.canManageWorkspace) && (
                    <button
                      type="button"
                      onClick={() => setTemplateToDelete(template)}
                      className="inline-flex min-h-11 items-center justify-center gap-1.5 rounded-lg border border-danger/20 px-2 text-danger hover:bg-danger/10"
                      aria-label={`Delete ${template.name}`}
                    >
                      <FiTrash2 className="h-3 w-3" />
                    </button>
                  )}
                </div>
              </article>
            ))}
          </div>
        )}
      </section>

      <section className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold text-primary">
            Generated documents{" "}
            <span className="font-normal text-muted">({generated.length})</span>
          </h2>
        </div>
        {generated.length === 0 ? (
          <div className="rounded-xl border border-dashed border-subtle bg-surface/60 px-4 py-8 text-center">
            <FiCode className="mx-auto h-6 w-6 text-faint" />
            <p className="mt-2 text-sm font-medium text-primary">
              No generated documents yet
            </p>
            <p className="mt-1 text-xs text-muted">
              Test a template or run a workflow with a Document Generator node.
            </p>
          </div>
        ) : (
          <ul className="space-y-2">
            {generated.map((document) => (
              <li
                key={document.id}
                className="flex flex-col gap-3 rounded-xl border border-subtle bg-surface p-4 shadow-sm sm:flex-row sm:items-center sm:justify-between"
              >
                <div className="flex min-w-0 items-start gap-2.5">
                  <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-success/20 bg-success/10 text-success">
                    <FiFileText className="h-4 w-4" />
                  </div>
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <p className="truncate text-sm font-medium text-primary">
                        {document.name}
                      </p>
                      <span
                        className={`rounded border px-1.5 py-0.5 font-mono text-[9px] font-semibold ${FORMAT_STYLE[document.format]}`}
                      >
                        {document.format}
                      </span>
                      <span className="rounded border border-subtle bg-surface-hover px-1.5 py-0.5 text-[9px] font-medium text-muted">
                        {document.templateName || "Custom document"}
                      </span>
                    </div>
                    <p className="mt-0.5 truncate text-[10px] text-faint">
                      {formatBytes(document.sizeBytes)} ·{" "}
                      {formatDate(document.createdAt)}
                    </p>
                    {document.workflowInstanceId && (
                      <p className="mt-0.5 truncate font-mono text-[9px] text-muted">
                        Run {document.workflowInstanceId}
                      </p>
                    )}
                  </div>
                </div>
                <div className="flex shrink-0 flex-wrap gap-2">
                  <button
                    type="button"
                    onClick={() => void openPreview(document)}
                    className="inline-flex min-h-11 flex-1 items-center justify-center gap-1.5 rounded-lg border border-subtle px-3 text-xs font-semibold text-secondary hover:bg-surface-hover sm:flex-none"
                  >
                    <FiEye className="h-3.5 w-3.5" />
                    Preview
                  </button>
                  <button
                    type="button"
                    onClick={() => void download("generated", document)}
                    disabled={downloading === document.id}
                    className="inline-flex min-h-11 flex-1 items-center justify-center gap-1.5 rounded-lg border border-accent-primary/30 px-3 text-xs font-semibold text-accent-primary hover:bg-accent-primary/10 disabled:opacity-50 sm:flex-none"
                  >
                    <FiDownload className="h-3.5 w-3.5" />
                    {downloading === document.id ? "Preparing…" : "Download"}
                  </button>
                  <button
                    type="button"
                    onClick={() => setDocumentToDelete(document)}
                    aria-label={`Delete ${document.name}`}
                    className="inline-flex min-h-11 items-center justify-center rounded-lg border border-danger/20 px-3 text-danger hover:bg-danger/10"
                  >
                    <FiTrash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>

      {uploadOpen && (
        <UploadTemplateModal
          canManageWorkspace={Boolean(data?.canManageWorkspace)}
          onClose={() => setUploadOpen(false)}
          onUploaded={(template) => {
            setUploadOpen(false);
            setTab(template.scope === "WORKSPACE" ? "workspace" : "personal");
            setNotice(
              `Uploaded ${template.name}. Detected ${template.placeholderCount} placeholder${
                template.placeholderCount === 1 ? "" : "s"
              }.`,
            );
            refresh();
          }}
        />
      )}

      {testTemplate && (
        <TestGenerateModal
          template={testTemplate}
          onClose={() => setTestTemplate(null)}
          onGenerated={(document) => {
            setTestTemplate(null);
            setNotice(`Created ${document.name}.`);
            refresh();
          }}
        />
      )}

      <ConfirmModal
        isOpen={templateToDelete !== null}
        title="Delete template"
        message={
          templateToDelete
            ? `${templateToDelete.name} will be removed from the library. Documents already generated from it stay available.`
            : ""
        }
        confirmLabel={deleting ? "Deleting…" : "Delete template"}
        cancelLabel="Keep template"
        variant="danger"
        onConfirm={() => void confirmDelete()}
        onCancel={() => {
          if (!deleting) setTemplateToDelete(null);
        }}
      />

      {documentToPreview && (
        <PreviewModal
          title={documentToPreview.name}
          meta={`${documentToPreview.format} · ${formatBytes(documentToPreview.sizeBytes)} · ${
            documentToPreview.templateName || "Custom document"
          }`}
          testId="document-preview-overlay"
          preview={preview}
          loading={previewLoading}
          error={previewError}
          downloading={downloading === documentToPreview.id}
          onDownload={() => void download("generated", documentToPreview)}
          onClose={closePreview}
        />
      )}

      {templateToPreview && (
        <PreviewModal
          title={templateToPreview.name}
          meta={`${templateToPreview.format} · ${formatBytes(templateToPreview.sizeBytes)} · Template`}
          testId="template-preview-overlay"
          preview={templatePreview}
          loading={templatePreviewLoading}
          error={templatePreviewError}
          onClose={closeTemplatePreview}
        />
      )}

      <ConfirmModal
        isOpen={documentToDelete !== null}
        title="Delete document"
        message={
          documentToDelete
            ? `${documentToDelete.name} will be deleted with its stored file. This cannot be undone.`
            : ""
        }
        confirmLabel={deletingDocument ? "Deleting…" : "Delete document"}
        cancelLabel="Keep document"
        variant="danger"
        onConfirm={() => void confirmDeleteDocument()}
        onCancel={() => {
          if (!deletingDocument) setDocumentToDelete(null);
        }}
      />
    </div>
  );
};

/* ------------------------------------------------------------------ */
/* Preview                                                             */
/* ------------------------------------------------------------------ */

const PreviewModal: React.FC<{
  title: string;
  meta: string;
  testId: string;
  preview: Pick<GeneratedDocumentPreview, "text" | "truncated"> | null;
  loading: boolean;
  error: string | null;
  downloading?: boolean;
  onDownload?: () => void;
  onClose: () => void;
}> = ({ title, meta, testId, preview, loading, error, downloading = false, onDownload, onClose }) => {
  useEffect(() => {
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    document.addEventListener("keydown", handleKey);
    return () => document.removeEventListener("keydown", handleKey);
  }, [onClose]);

  return (
    <div
      data-testid={testId}
      onClick={onClose}
      className="fixed inset-0 z-50 flex items-end justify-center bg-background/80 p-0 backdrop-blur-sm sm:items-center sm:p-4"
    >
      <div
        role="dialog"
        aria-label={`Preview ${title}`}
        onClick={(event) => event.stopPropagation()}
        className="flex max-h-[92dvh] w-full flex-col overflow-hidden rounded-t-2xl border border-subtle bg-surface shadow-2xl sm:max-w-2xl sm:rounded-2xl"
      >
        <div className="flex shrink-0 items-start justify-between gap-3 border-b border-subtle p-4">
          <div className="min-w-0">
            <h2 className="truncate text-sm font-semibold text-primary">{title}</h2>
            <p className="mt-0.5 text-[11px] text-muted">{meta}</p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="min-h-11 min-w-11 rounded-lg text-muted hover:bg-surface-hover hover:text-primary"
            aria-label="Close preview"
          >
            <FiX className="mx-auto h-4 w-4" />
          </button>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto p-4">
          {loading && <p className="text-xs text-muted">Reading the document…</p>}
          {error && (
            <p className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">
              {error}
            </p>
          )}
          {preview && (
            <>
              <pre className="whitespace-pre-wrap break-words font-sans text-xs leading-relaxed text-secondary">
                {preview.text}
              </pre>
              {preview.truncated && (
                <p className="mt-3 text-[10px] text-faint">
                  The preview shows the first part only. Download the file to read
                  all of it.
                </p>
              )}
            </>
          )}
        </div>

        <div className="flex shrink-0 flex-wrap justify-end gap-2 border-t border-subtle p-4">
          <button
            type="button"
            onClick={onClose}
            className="inline-flex min-h-11 items-center justify-center rounded-lg border border-strong px-3 text-xs text-secondary hover:bg-surface-hover"
          >
            Close
          </button>
          {onDownload && (
            <button
              type="button"
              onClick={onDownload}
              disabled={downloading}
              className="inline-flex min-h-11 items-center justify-center gap-1.5 rounded-lg border border-accent-primary/30 px-3 text-xs font-semibold text-accent-primary hover:bg-accent-primary/10 disabled:opacity-50"
            >
              <FiDownload className="h-3.5 w-3.5" />
              {downloading ? "Preparing…" : "Download"}
            </button>
          )}
        </div>
      </div>
    </div>
  );
};

/* ------------------------------------------------------------------ */
/* Upload                                                              */
/* ------------------------------------------------------------------ */

const UploadTemplateModal: React.FC<{
  canManageWorkspace: boolean;
  onClose: () => void;
  onUploaded: (template: DocumentTemplate) => void;
}> = ({ canManageWorkspace, onClose, onUploaded }) => {
  const inputRef = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [scope, setScope] = useState<DocumentScope>("PERSONAL");
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) onClose();
    };
    document.addEventListener("keydown", handleKey);
    return () => document.removeEventListener("keydown", handleKey);
  }, [busy, onClose]);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!file || busy) return;
    setBusy(true);
    setError(null);
    try {
      const template = await uploadDocumentTemplate({
        file,
        scope,
        name: name.trim() || undefined,
        description: description.trim() || undefined,
      });
      onUploaded(template);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-end justify-center p-0 sm:items-center sm:p-4">
      <div
        className="fixed inset-0 bg-background/80 backdrop-blur-sm"
        onClick={() => {
          if (!busy) onClose();
        }}
      />
      <form
        onSubmit={submit}
        className="relative z-10 flex max-h-[92dvh] w-full flex-col overflow-hidden rounded-t-2xl border border-subtle bg-surface shadow-2xl sm:max-w-lg sm:rounded-2xl"
      >
        <div className="flex shrink-0 items-center justify-between border-b border-subtle p-4">
          <div>
            <h2 className="text-sm font-semibold text-primary">Upload template</h2>
            <p className="mt-0.5 text-[11px] text-muted">
              DOCX, XLSX, PDF, JSON or HTML · 15 MB max
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            disabled={busy}
            className="min-h-11 min-w-11 rounded-lg text-muted hover:bg-surface-hover hover:text-primary"
            aria-label="Close"
          >
            <FiX className="mx-auto h-4 w-4" />
          </button>
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto p-4">
          <input
            ref={inputRef}
            type="file"
            accept=".docx,.xlsx,.pdf,.json,.html"
            className="hidden"
            onChange={(event) => {
              const chosen = event.target.files?.[0] ?? null;
              setFile(chosen);
              if (chosen && !name) setName(chosen.name.replace(/\.[^.]+$/, ""));
              setError(null);
            }}
          />
          <button
            type="button"
            onClick={() => inputRef.current?.click()}
            className="flex min-h-32 w-full flex-col items-center justify-center gap-2 rounded-xl border border-dashed border-accent-primary/40 bg-accent-primary/[0.04] px-4 text-center hover:border-accent-primary hover:bg-accent-primary/10"
          >
            <FiUploadCloud className="h-6 w-6 text-accent-primary" />
            <span className="text-sm font-semibold text-primary">
              {file ? file.name : "Choose a template file"}
            </span>
            <span className="text-[11px] text-muted">
              {file
                ? formatBytes(file.size)
                : "Placeholders like {{customer_name}} are detected automatically."}
            </span>
          </button>

          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <button
              type="button"
              onClick={() => setScope("PERSONAL")}
              className={`min-h-11 rounded-lg border px-3 text-xs font-semibold ${
                scope === "PERSONAL"
                  ? "border-accent-primary/30 bg-accent-primary/10 text-accent-primary"
                  : "border-subtle bg-background text-muted"
              }`}
            >
              Personal
            </button>
            <button
              type="button"
              onClick={() => setScope("WORKSPACE")}
              disabled={!canManageWorkspace}
              title={
                canManageWorkspace
                  ? "Share with everyone in this workspace"
                  : "Only an admin can upload workspace templates"
              }
              className={`min-h-11 rounded-lg border px-3 text-xs font-semibold disabled:cursor-not-allowed disabled:opacity-50 ${
                scope === "WORKSPACE"
                  ? "border-accent-primary/30 bg-accent-primary/10 text-accent-primary"
                  : "border-subtle bg-background text-muted"
              }`}
            >
              Workspace {canManageWorkspace ? "" : "(admin)"}
            </button>
          </div>
          <p className="-mt-2 text-[10px] text-faint">
            Personal templates are only visible to you. Workspace templates are
            shared and admin-managed.
          </p>

          <div>
            <label htmlFor="document-template-name" className="mb-1 block text-[11px] font-medium text-muted">
              Template name
            </label>
            <input
              id="document-template-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              maxLength={200}
              placeholder="Invoice template"
              className="min-h-11 w-full rounded-lg border border-subtle bg-background px-3 text-sm text-primary placeholder:text-faint focus:border-accent-primary/40 focus:outline-none focus:ring-1 focus:ring-accent-primary/30"
            />
          </div>
          <div>
            <label htmlFor="document-template-description" className="mb-1 block text-[11px] font-medium text-muted">
              Description <span className="text-faint">(optional)</span>
            </label>
            <textarea
              id="document-template-description"
              value={description}
              onChange={(event) => setDescription(event.target.value)}
              rows={2}
              maxLength={2000}
              placeholder="Used for monthly client invoices."
              className="w-full rounded-lg border border-subtle bg-background px-3 py-2 text-sm text-primary placeholder:text-faint focus:border-accent-primary/40 focus:outline-none focus:ring-1 focus:ring-accent-primary/30"
            />
          </div>
          {error && (
            <p role="alert" className="text-xs text-danger">
              {error}
            </p>
          )}
        </div>

        <div className="flex shrink-0 flex-col-reverse gap-2 border-t border-subtle bg-surface-sunken/30 p-3 sm:flex-row sm:justify-end">
          <button
            type="button"
            onClick={onClose}
            disabled={busy}
            className="inline-flex min-h-11 items-center justify-center rounded-lg border border-subtle px-4 text-xs font-medium text-muted hover:text-secondary disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={!file || busy}
            className="inline-flex min-h-11 items-center justify-center gap-2 rounded-lg bg-accent-primary px-4 text-xs font-semibold text-accent-contrast hover:bg-accent-primary-hover disabled:cursor-not-allowed disabled:opacity-50"
          >
            <FiUploadCloud className="h-3.5 w-3.5" />
            {busy ? "Reading template…" : "Upload & detect fields"}
          </button>
        </div>
      </form>
    </div>
  );
};

/* ------------------------------------------------------------------ */
/* Test generate                                                       */
/* ------------------------------------------------------------------ */

const TestGenerateModal: React.FC<{
  template: DocumentTemplate;
  onClose: () => void;
  onGenerated: (document: GeneratedDocument) => void;
}> = ({ template, onClose, onGenerated }) => {
  const initial = useMemo(
    () => JSON.stringify(sampleValues(template), null, 2),
    [template],
  );
  const [values, setValues] = useState(initial);
  const [name, setName] = useState(`${template.name} preview`);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [generated, setGenerated] = useState<GeneratedDocument | null>(null);

  useEffect(() => {
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) onClose();
    };
    document.addEventListener("keydown", handleKey);
    return () => document.removeEventListener("keydown", handleKey);
  }, [busy, onClose]);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (busy) return;
    let parsed: unknown;
    try {
      parsed = JSON.parse(values);
    } catch {
      setError("Values must be a valid JSON object.");
      return;
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      setError("Values must be a JSON object.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const document = await testGenerateDocument(
        template.id,
        parsed as Record<string, unknown>,
        name.trim() || undefined,
      );
      setGenerated(document);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-end justify-center p-0 sm:items-center sm:p-4">
      <div
        className="fixed inset-0 bg-background/80 backdrop-blur-sm"
        onClick={() => {
          if (!busy) onClose();
        }}
      />
      <form
        onSubmit={submit}
        className="relative z-10 flex max-h-[92dvh] w-full flex-col overflow-hidden rounded-t-2xl border border-subtle bg-surface shadow-2xl sm:max-w-xl sm:rounded-2xl"
      >
        <div className="flex shrink-0 items-center justify-between border-b border-subtle p-4">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="truncate text-sm font-semibold text-primary">
                Test {template.name}
              </h2>
              <span
                className={`rounded border px-1.5 py-0.5 font-mono text-[9px] font-semibold ${FORMAT_STYLE[template.format]}`}
              >
                {template.format}
              </span>
            </div>
            <p className="mt-0.5 text-[11px] text-muted">
              Sample values never leave this workspace.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            disabled={busy}
            className="min-h-11 min-w-11 shrink-0 rounded-lg text-muted hover:bg-surface-hover hover:text-primary"
            aria-label="Close"
          >
            <FiX className="mx-auto h-4 w-4" />
          </button>
        </div>

        <div className="flex-1 space-y-3 overflow-y-auto p-4">
          <div>
            <label htmlFor="test-document-name" className="mb-1 block text-[11px] font-medium text-muted">
              Output name
            </label>
            <input
              id="test-document-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              maxLength={200}
              className="min-h-11 w-full rounded-lg border border-subtle bg-background px-3 text-sm text-primary focus:border-accent-primary/40 focus:outline-none focus:ring-1 focus:ring-accent-primary/30"
            />
          </div>
          {template.placeholders.length > 0 && (
            <div className="flex flex-wrap gap-1 rounded-lg border border-subtle bg-surface-sunken/50 p-2.5">
              {template.placeholders.map((field) => (
                <span
                  key={field.key}
                  className="rounded border border-subtle bg-surface px-1.5 py-0.5 font-mono text-[9px] text-secondary"
                >
                  {`{{${field.key}}}`}
                </span>
              ))}
            </div>
          )}
          <div>
            <label htmlFor="test-document-values" className="mb-1 block text-[11px] font-medium text-muted">
              JSON values
            </label>
            <textarea
              id="test-document-values"
              value={values}
              onChange={(event) => {
                setValues(event.target.value);
                setError(null);
                setGenerated(null);
              }}
              rows={12}
              spellCheck={false}
              className="w-full rounded-lg border border-subtle bg-background px-3 py-2 font-mono text-[11px] leading-relaxed text-primary focus:border-accent-primary/40 focus:outline-none focus:ring-1 focus:ring-accent-primary/30"
            />
          </div>
          {error && (
            <p role="alert" className="text-xs text-danger">
              {error}
            </p>
          )}
          {generated && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-success/25 bg-success/10 p-3 text-xs text-success">
              <span className="flex min-w-0 items-center gap-2">
                <FiCheckCircle className="h-4 w-4 shrink-0" />
                <span className="truncate">{generated.name}</span>
              </span>
              <button
                type="button"
                onClick={() => {
                  void downloadDocument("generated", generated.id, generated.name).catch(
                    (caught) => setError(errorMessage(caught)),
                  );
                }}
                className="inline-flex min-h-11 items-center gap-1.5 rounded-lg border border-success/30 px-3 font-semibold hover:bg-success/10"
              >
                <FiDownload className="h-3.5 w-3.5" />
                Download
              </button>
            </div>
          )}
        </div>

        <div className="flex shrink-0 flex-col-reverse gap-2 border-t border-subtle bg-surface-sunken/30 p-3 sm:flex-row sm:justify-end">
          <button
            type="button"
            onClick={() => {
              if (generated) onGenerated(generated);
              else onClose();
            }}
            className="inline-flex min-h-11 items-center justify-center rounded-lg border border-subtle px-4 text-xs font-medium text-muted hover:text-secondary"
          >
            {generated ? "Done" : "Close"}
          </button>
          <button
            type="submit"
            disabled={busy}
            className="inline-flex min-h-11 items-center justify-center gap-2 rounded-lg bg-accent-primary px-4 text-xs font-semibold text-accent-contrast hover:bg-accent-primary-hover disabled:opacity-50"
          >
            <FiPlay className="h-3.5 w-3.5" />
            {busy ? "Generating…" : generated ? "Generate again" : "Generate preview"}
          </button>
        </div>
      </form>
    </div>
  );
};

export default DocumentsView;
