import { ApiError } from "../domain/errors.js";
/** Used when no reader is configured (tests): uploading is refused clearly. */
export class UnavailableFileReader {
    async read() {
        throw new ApiError(503, "FILE_READER_UNAVAILABLE", "Document reading is not configured on this server.");
    }
}
//# sourceMappingURL=intake.js.map