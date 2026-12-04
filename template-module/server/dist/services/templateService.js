import { validateBusinessRules } from "../domain/businessRules.js";
import { conflict, notFound, unprocessable, upstream } from "../domain/errors.js";
import { ClarificationSchema, CreateTemplateSchema, GeneratedTemplateSchema, formatIssues, } from "../domain/schemas.js";
/**
 * Raised when drafting fails: the model is unreachable, times out, or answers
 * with something the schema rejects. Routes map it to a 502, not a 500.
 */
export class AiGenerationError extends Error {
    constructor(message, options) {
        super(message, options);
        this.name = "AiGenerationError";
    }
}
const DRAFT_REVIEW_COMMENT = "Awaiting operator review.";
const CLARIFY_QUESTION = "Could you describe the case this workflow handles, what must be checked or approved (and by whom), and what document or message should come out of it? If a person must upload a PDF or image for the AI to read, say so too.";
/**
 * Business logic for the template lifecycle:
 *
 *   create/generate -> PENDING + inactive -> approve -> APPROVED + active
 *                                      \----> reject -> REJECTED (inactive)
 *
 * `origin` (MANUAL | AI_DRAFTED) records how a template was made and is never
 * interchangeable with the review status, which only humans can set.
 */
export class TemplateService {
    repo;
    generator;
    rules;
    constructor(repo, generator, rules) {
        this.repo = repo;
        this.generator = generator;
        this.rules = rules;
    }
    /** Structural validation (Zod) followed by business-rule validation. */
    assertValid(template) {
        const structural = CreateTemplateSchema.safeParse(template);
        if (!structural.success) {
            throw unprocessable("Template failed structural validation.", {
                structural: formatIssues(structural.error),
                businessRules: [],
            });
        }
        const businessRules = validateBusinessRules(structural.data, this.rules);
        if (businessRules.length > 0) {
            throw unprocessable("Template failed business-rule validation.", {
                structural: [],
                businessRules,
            });
        }
    }
    parseBody(result) {
        if (result.success)
            return result.data;
        throw unprocessable("Request body failed validation.", {
            structural: formatIssues(result.error),
            businessRules: [],
        });
    }
    /** POST /api/templates */
    async createManual(input, actorId) {
        this.assertValid(input);
        return this.repo.create({
            name: input.name,
            version: 1,
            steps: input.steps,
            origin: "MANUAL",
            isActive: false,
            createdBy: actorId,
        }, { status: "PENDING", reviewedBy: null, comments: DRAFT_REVIEW_COMMENT });
    }
    /** POST /api/templates/generate — AI drafts are saved inactive, always PENDING. */
    async generate(request, actorId) {
        // Too little to design from: ask the operator instead of inventing details.
        if (request.trim().length < 20) {
            return { kind: "clarification", question: CLARIFY_QUESTION };
        }
        let raw;
        try {
            raw = await this.generator.generate(request);
        }
        catch (error) {
            if (error instanceof AiGenerationError) {
                throw upstream("AI template generation failed.", { reason: error.message });
            }
            throw error;
        }
        // The model may ask a question instead of proposing a template. Only an
        // explicit { needsClarification: true, question } is accepted as such; the
        // flat envelope is stripped before the template itself is validated.
        let candidate = raw;
        if (raw !== null && typeof raw === "object" && "needsClarification" in raw) {
            const envelope = raw;
            if (envelope.needsClarification === true) {
                const clarification = ClarificationSchema.safeParse(raw);
                if (!clarification.success) {
                    throw unprocessable("The AI response did not match the required template structure.", {
                        structural: formatIssues(clarification.error),
                        businessRules: [],
                    });
                }
                return { kind: "clarification", question: clarification.data.question };
            }
            candidate = { name: envelope.name, steps: envelope.steps };
        }
        // Untrusted model output: validate structure, then business rules.
        const parsed = GeneratedTemplateSchema.safeParse(candidate);
        if (!parsed.success) {
            throw unprocessable("The AI response did not match the required template structure.", {
                structural: formatIssues(parsed.error),
                businessRules: [],
            });
        }
        this.assertValid(parsed.data);
        const template = await this.repo.create({
            name: parsed.data.name,
            version: 1,
            steps: parsed.data.steps,
            origin: "AI_DRAFTED",
            isActive: false,
            createdBy: actorId,
        }, { status: "PENDING", reviewedBy: null, comments: "AI draft awaiting operator review." });
        return { kind: "template", template };
    }
    /** GET /api/templates */
    async list(filters) {
        return this.repo.list(filters);
    }
    /** GET /api/templates/:id */
    async get(id) {
        const template = await this.repo.getById(id);
        if (!template)
            throw notFound(`Template ${id} not found.`);
        const reviews = await this.repo.getReviews(id);
        return { ...template, reviews };
    }
    /**
     * PUT /api/templates/:id
     * Editable only while PENDING or REJECTED; approved templates must go
     * through a new version instead. Editing a REJECTED template re-submits it
     * as PENDING. Protected fields cannot be sent at all (strict schema).
     */
    async update(id, patch) {
        await this.repo.withLockedTemplate(id, async (locked) => {
            const existing = locked.current;
            if (!existing)
                throw notFound(`Template ${id} not found.`);
            if (existing.reviewStatus === "APPROVED") {
                throw conflict("Approved templates cannot be edited directly. Create a new version instead.", { reviewStatus: existing.reviewStatus, templateId: id });
            }
            const merged = {
                name: patch.name ?? existing.name,
                steps: patch.steps ?? existing.steps,
            };
            this.assertValid(merged);
            await locked.update({ name: merged.name, steps: merged.steps });
            // Editing a rejected template re-submits it for review.
            if (existing.reviewStatus === "REJECTED") {
                await locked.insertReview({
                    status: "PENDING",
                    reviewedBy: null,
                    comments: "Re-submitted for review after edits.",
                });
            }
        });
        const updated = await this.repo.getById(id);
        if (!updated)
            throw notFound(`Template ${id} not found.`);
        return updated;
    }
    /**
     * POST /api/templates/:id/activate — brings a previously deactivated, still
     * APPROVED template back into service. A PENDING/REJECTED draft must go
     * through review instead; activation never implies approval.
     */
    async activate(id) {
        const template = await this.repo.getById(id);
        if (!template)
            throw notFound(`Template ${id} not found.`);
        if (template.reviewStatus !== "APPROVED") {
            throw conflict("Only approved templates can be activated. Approve this template first.", { reviewStatus: template.reviewStatus, templateId: id });
        }
        await this.repo.setActive(id, true);
        const updated = await this.repo.getById(id);
        if (!updated)
            throw notFound(`Template ${id} not found.`);
        return updated;
    }
    /** DELETE /api/templates/:id — soft deactivation, never a physical delete. */
    async deactivate(id) {
        const updated = await this.repo.setActive(id, false);
        if (!updated)
            throw notFound(`Template ${id} not found.`);
        const template = await this.repo.getById(id);
        if (!template)
            throw notFound(`Template ${id} not found.`);
        return template;
    }
    /** POST /api/templates/:id/approve — status check, re-validation, decision, activation in one transaction. */
    async approve(id, actorId, comments) {
        await this.repo.withLockedTemplate(id, async (locked) => {
            const template = locked.current;
            if (!template)
                throw notFound(`Template ${id} not found.`);
            this.assertPending(template.reviewStatus, "approve");
            // Re-validate the stored template: validity is a precondition of approval.
            this.assertValid({ name: template.name, steps: template.steps });
            await locked.insertReview({
                status: "APPROVED",
                reviewedBy: actorId,
                comments: comments ?? null,
            });
            await locked.setActive(true);
        });
        return this.get(id);
    }
    /** POST /api/templates/:id/reject — requires a reason; template stays inactive. */
    async reject(id, actorId, comments) {
        await this.repo.withLockedTemplate(id, async (locked) => {
            const template = locked.current;
            if (!template)
                throw notFound(`Template ${id} not found.`);
            this.assertPending(template.reviewStatus, "reject");
            this.assertValid({ name: template.name, steps: template.steps });
            await locked.insertReview({ status: "REJECTED", reviewedBy: actorId, comments });
            await locked.setActive(false);
        });
        return this.get(id);
    }
    assertPending(status, action) {
        if (status !== "PENDING") {
            throw conflict(`Only PENDING templates can be ${action === "approve" ? "approved" : "rejected"}; this template is ${status}.`, { reviewStatus: status });
        }
    }
}
//# sourceMappingURL=templateService.js.map