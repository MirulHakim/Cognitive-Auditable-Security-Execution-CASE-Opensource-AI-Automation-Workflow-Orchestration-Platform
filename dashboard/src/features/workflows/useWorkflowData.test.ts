import { describe, expect, it } from "vitest";
import type { Template } from "../../api/types";
import { groupTemplatesByLineage, newestVersionOf } from "./useWorkflowData";

function template(overrides: Partial<Template> = {}): Template {
  return {
    templateId: "t-1",
    lineageId: "l-1",
    name: "Refund request",
    version: 1,
    steps: [],
    origin: "MANUAL",
    isActive: true,
    createdBy: "u-operator",
    createdAt: "2026-12-04T10:00:00Z",
    updatedAt: "2026-12-04T10:00:00Z",
    reviewStatus: "APPROVED",
    reviewedBy: null,
    reviewComments: null,
    reviewedAt: null,
    ...overrides,
  };
}

describe("groupTemplatesByLineage", () => {
  it("keeps a new version of the same workflow in one entry", () => {
    const v1 = template({ templateId: "t-1", lineageId: "l-1", version: 1 });
    const v2 = template({
      templateId: "t-2",
      lineageId: "l-1",
      version: 2,
      reviewStatus: "PENDING",
      isActive: false,
      basedOnVersion: 1,
    });

    const groups = groupTemplatesByLineage([v1, v2]);

    expect(groups).toHaveLength(1);
    expect(groups[0].map((item) => item.templateId)).toEqual(["t-1", "t-2"]);
  });

  it("keeps two unrelated workflows with the same name apart", () => {
    const first = template({ templateId: "t-1", lineageId: "l-1" });
    const second = template({ templateId: "t-2", lineageId: "l-2" });

    const groups = groupTemplatesByLineage([first, second]);

    expect(groups).toHaveLength(2);
    expect(groups.map((group) => group[0].templateId).sort()).toEqual(["t-1", "t-2"]);
  });

  it("never merges two different workflow names", () => {
    const groups = groupTemplatesByLineage([
      template({ templateId: "t-1", lineageId: "l-1", name: "Refund request" }),
      template({ templateId: "t-2", lineageId: "l-2", name: "Leave request" }),
    ]);

    expect(groups).toHaveLength(2);
  });

  it("keeps a renamed version under its original lineage", () => {
    const v1 = template({ templateId: "t-1", lineageId: "l-1", name: "Old name" });
    const v2 = template({
      templateId: "t-2",
      lineageId: "l-1",
      version: 2,
      name: "New name",
      reviewStatus: "PENDING",
      isActive: false,
    });

    const groups = groupTemplatesByLineage([v1, v2]);

    expect(groups).toHaveLength(1);
    expect(newestVersionOf(groups[0]).name).toBe("New name");
  });

  it("picks the highest version as the row the list opens", () => {
    const newest = newestVersionOf([
      template({ templateId: "t-1", lineageId: "l-1", version: 1 }),
      template({ templateId: "t-3", lineageId: "l-1", version: 3 }),
      template({ templateId: "t-2", lineageId: "l-1", version: 2 }),
    ]);

    expect(newest.templateId).toBe("t-3");
  });
});
