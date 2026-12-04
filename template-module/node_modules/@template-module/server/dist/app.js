import cors from "cors";
import express from "express";
import { silentAudit } from "./audit/auditLog.js";
import { ApiError } from "./domain/errors.js";
import { createAuditRouter } from "./routes/audit.js";
import { createInstanceRouter } from "./routes/instances.js";
import { createOperatorRouter } from "./routes/operators.js";
import { createTemplateRouter } from "./routes/templates.js";
import { InstanceService } from "./services/instanceService.js";
import { TemplateService } from "./services/templateService.js";
export function createApp(deps) {
    const app = express();
    app.disable("x-powered-by");
    app.use(cors({
        origin: deps.corsOrigins,
        methods: ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    }));
    app.use(express.json({ limit: "128kb" }));
    app.get("/api/health", (_req, res) => {
        res.json({ status: "ok" });
    });
    const audit = deps.audit ?? silentAudit;
    const service = new TemplateService(deps.repo, deps.generator, deps.rules);
    app.use("/api/templates", createTemplateRouter({ service, operators: deps.operators, audit }));
    app.use("/api/operators", createOperatorRouter({ store: deps.operators, audit }));
    if (deps.audit) {
        app.use("/api/audit", createAuditRouter({ store: deps.audit, operators: deps.operators }));
    }
    const instances = new InstanceService({
        templates: deps.repo,
        instances: deps.executions,
        checkpointer: deps.checkpointer,
        notifier: deps.notifier,
        documents: deps.documents,
        documentOutputDir: deps.documentOutputDir,
    });
    app.use("/api/instances", createInstanceRouter({
        service: instances,
        operators: deps.operators,
        audit,
        files: deps.files,
    }));
    app.use((_req, _res, next) => next(new ApiError(404, "NOT_FOUND", "Route not found.")));
    app.use(errorHandler);
    return app;
}
/**
 * Central error handler. Clients get a stable { error: { code, message, details } }
 * envelope; stack traces, SQL and credentials are logged server-side only.
 */
export function errorHandler(err, _req, res, _next) {
    if (err instanceof ApiError) {
        res.status(err.status).json({
            error: { code: err.code, message: err.message, details: err.details ?? null },
        });
        return;
    }
    const body = err;
    if (body?.type === "entity.parse.failed") {
        res.status(400).json({
            error: { code: "BAD_REQUEST", message: "Request body is not valid JSON.", details: null },
        });
        return;
    }
    if (body?.type === "entity.too.large") {
        res.status(413).json({
            error: { code: "PAYLOAD_TOO_LARGE", message: "Request body is too large.", details: null },
        });
        return;
    }
    console.error("[unhandled]", err instanceof Error ? err.stack ?? err.message : err);
    res.status(500).json({
        error: { code: "INTERNAL_ERROR", message: "Unexpected server error.", details: null },
    });
}
//# sourceMappingURL=app.js.map