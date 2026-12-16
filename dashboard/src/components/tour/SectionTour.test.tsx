import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { RUN_DETAIL_TOUR } from "./tourSteps";
import { useSectionTour } from "./useTour";
import { TourProvider } from "./TourContext";

const api = vi.hoisted(() => ({
  completeTutorial: vi.fn(),
}));

vi.mock("../../api/client", () => api);

vi.mock("../../context/SessionContext", () => ({
  useSession: () => ({
    member: { id: "u-1", displayName: "Ada", email: "ada@example.com", role: "admin" },
    permissions: [],
    can: () => true,
  }),
}));

/** The tour only frames elements that report a real size in jsdom. */
function sizeTargets(): void {
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    width: 200,
    height: 40,
    top: 100,
    left: 100,
    bottom: 140,
    right: 300,
    x: 100,
    y: 100,
    toJSON: () => ({}),
  } as DOMRect);
}

const BarePage: React.FC = () => {
  useSectionTour("run-detail", RUN_DETAIL_TOUR);
  return <div />;
};

const Page: React.FC = () => {
  useSectionTour("run-detail", RUN_DETAIL_TOUR);
  return (
    <div>
      {RUN_DETAIL_TOUR.map((step) => (
        <div key={step.id} data-tour={step.id}>
          {step.id}
        </div>
      ))}
    </div>
  );
};

beforeEach(() => {
  api.completeTutorial.mockResolvedValue({ completedTutorials: [] });
  vi.useFakeTimers();
  sizeTargets();
  // jsdom does not implement scrolling.
  Element.prototype.scrollIntoView = vi.fn();
});

describe("section walkthrough", () => {
  it("closes on Skip and remembers the section", async () => {
    render(
      <TourProvider>
        <Page />
      </TourProvider>,
    );

    act(() => vi.advanceTimersByTime(500));
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Skip" }));

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(api.completeTutorial).toHaveBeenCalledWith("run-detail");

    // The card must not reopen on the next timer tick.
    act(() => vi.advanceTimersByTime(2000));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("does not mark a section seen when no target is on screen", async () => {
    // A slow paint used to close the card and save the section, so the person
    // never saw the walkthrough and never got it again.
    render(
      <TourProvider>
        <BarePage />
      </TourProvider>,
    );

    act(() => vi.advanceTimersByTime(1000));

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(api.completeTutorial).not.toHaveBeenCalled();
  });
});
