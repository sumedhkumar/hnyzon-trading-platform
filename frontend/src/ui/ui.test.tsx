import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ConfirmDialog } from "./ConfirmDialog";
import { ExecuteButton } from "./ExecuteButton";
import { calibrationTone, num, signed, statusTone } from "./format";

describe("ConfirmDialog", () => {
  function setup() {
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    render(
      <ConfirmDialog open title="Engage?" phrase="ENGAGE" confirmLabel="Engage now" onConfirm={onConfirm} onCancel={onCancel}>
        <p>Details</p>
      </ConfirmDialog>,
    );
    return { onConfirm, onCancel };
  }

  it("keeps the dangerous button locked until the word is typed exactly", async () => {
    const user = userEvent.setup();
    const { onConfirm } = setup();
    const button = screen.getByRole("button", { name: "Engage now" });
    expect(button).toBeDisabled();
    await user.type(screen.getByLabelText("Type ENGAGE to confirm"), "engage");
    expect(button).toBeDisabled(); // case matters
    await user.clear(screen.getByLabelText("Type ENGAGE to confirm"));
    await user.type(screen.getByLabelText("Type ENGAGE to confirm"), "ENGAGE");
    expect(button).toBeEnabled();
    await user.click(button);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("tells the user why the button is locked and lets them cancel", async () => {
    const user = userEvent.setup();
    const { onCancel, onConfirm } = setup();
    expect(screen.getByText(/unlocks when the word matches/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalled();
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("shows an error from the server without closing", () => {
    render(<ConfirmDialog open title="t" phrase="X" confirmLabel="Go" error="The kill switch refused" onConfirm={() => undefined} onCancel={() => undefined} />);
    expect(screen.getByRole("alert")).toHaveTextContent("The kill switch refused");
  });
});

describe("ExecuteButton (FR-M10-02)", () => {
  it("is disabled and names every reason", () => {
    render(<ExecuteButton decision={{ status_label: "x", execute: { can_execute: false, reasons: ["the kill switch is engaged (drill)", "the venue is not ready (maintenance)"] } }} onExecute={() => undefined} />);
    expect(screen.getByRole("button", { name: /execute/i })).toBeDisabled();
    expect(screen.getByText(/the kill switch is engaged/)).toBeInTheDocument();
    expect(screen.getByText(/the venue is not ready/)).toBeInTheDocument();
  });

  it("is enabled only when the server says so, and says what it will do", async () => {
    const user = userEvent.setup();
    const onExecute = vi.fn();
    render(<ExecuteButton decision={{ status_label: "x", execute: { can_execute: true, reasons: [] } }} onExecute={onExecute} />);
    const button = screen.getByRole("button", { name: /execute/i });
    expect(button).toBeEnabled();
    expect(screen.getByText(/confirming one order/i)).toBeInTheDocument();
    await user.click(button);
    expect(onExecute).toHaveBeenCalledOnce();
  });

  it("is disabled while an order is being sent", () => {
    render(<ExecuteButton busy decision={{ status_label: "x", execute: { can_execute: true, reasons: [] } }} onExecute={() => undefined} />);
    expect(screen.getByRole("button")).toBeDisabled();
  });
});

describe("format helpers", () => {
  it("formats numbers without inventing precision", () => {
    expect(num("1234.5")).toBe((1234.5).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
    expect(num(null)).toBe("—");
    expect(num("not a number")).toBe("not a number");
    expect(signed("1.5")).toBe("+1.50");
    expect(signed("-0.25")).toBe("-0.25");
    expect(signed(undefined)).toBe("—");
  });

  it("never paints an unknown status green", () => {
    expect(statusTone("executed")).toBe("ok");
    expect(statusTone("vetoed")).toBe("bad");
    expect(statusTone("awaiting_confirmation")).toBe("warn");
    expect(statusTone("something_new")).toBe("neutral");
    expect(calibrationTone("calibrated")).toBe("ok");
    expect(calibrationTone("not_calibrated")).toBe("warn");
  });
});
