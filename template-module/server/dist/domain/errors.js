/** HTTP-safe application error: no stack traces or credentials ever reach the client. */
export class ApiError extends Error {
    status;
    code;
    details;
    constructor(status, code, message, details) {
        super(message);
        this.name = "ApiError";
        this.status = status;
        this.code = code;
        this.details = details;
    }
}
export const notFound = (message) => new ApiError(404, "NOT_FOUND", message);
export const conflict = (message, details) => new ApiError(409, "CONFLICT", message, details);
export const unprocessable = (message, details) => new ApiError(422, "VALIDATION_FAILED", message, details);
export const badRequest = (message, details) => new ApiError(400, "BAD_REQUEST", message, details);
export const upstream = (message, details) => new ApiError(502, "AI_GENERATION_FAILED", message, details);
//# sourceMappingURL=errors.js.map