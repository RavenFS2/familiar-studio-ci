import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { FamiliarStudioCrest } from "./FamiliarStudioCrest";

afterEach(cleanup);

describe("FamiliarStudioCrest", () => {
  it("renders the raven-crest illustration as a meaningful image", () => {
    render(<FamiliarStudioCrest className="h-24" />);

    const image = screen.getByTestId("familiar-studio-crest");
    expect(image).toHaveAttribute("alt", "Familiar Studio");
    expect(image.getAttribute("src")).toContain("familiar-studio-crest");
    expect(image).toHaveClass("h-24");
    expect(image).not.toHaveAttribute("aria-hidden", "true");
  });

  it("forwards a custom alt from operator branding", () => {
    render(<FamiliarStudioCrest alt="Acme Agent" />);
    expect(screen.getByRole("img", { name: "Acme Agent" })).toBeInTheDocument();
  });
});
