import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import ConsentModal from "../components/ConsentModal";
import PrivacyPolicy from "../pages/PrivacyPolicy";

vi.mock("../api", () => ({
  acceptConsent: vi.fn(),
  deleteAccount: vi.fn(),
  getAiGateway: vi.fn(),
  withdrawConsent: vi.fn(),
}));

import { acceptConsent, deleteAccount, getAiGateway } from "../api";

async function renderLoaded(ui) {
  const result = render(ui);
  await waitFor(() =>
    expect(screen.queryByText(/the AI gateway|our AI gateway/)).not.toBeInTheDocument()
  );
  return result;
}

describe("ConsentModal", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getAiGateway.mockResolvedValue({ vendor: "requesty", host: "router.requesty.ai" });
  });

  it("renders consent content and accept button", async () => {
    await renderLoaded(<ConsentModal onAccepted={vi.fn()} />);
    expect(screen.getByText(/before you continue/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /i accept/i })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /privacy policy/i })).toBeInTheDocument();
  });

  // Counterpart of backend/tests/test_llm_disclosure.py: both sides pin the same
  // fields, so widening either one without the other fails a test.
  it("itemizes every category of data sent to the AI gateway", async () => {
    await renderLoaded(<ConsentModal onAccepted={vi.fn()} />);

    const suggestions = screen.getByText(/AI Watch Suggestions/i).closest("li");
    expect(suggestions).toHaveTextContent(/top 10 and bottom 5 ranked films/i);
    expect(suggestions).toHaveTextContent(/title, year, genres, preference tier/i);
    expect(suggestions).toHaveTextContent(/per-genre affinities/i);
    expect(suggestions).toHaveTextContent(/total ranked count/i);
    expect(suggestions).toHaveTextContent(/up to 50 films/i);
    expect(suggestions).toHaveTextContent(/title, year, genres, community rating/i);
    expect(suggestions).toHaveTextContent(/Requesty\.ai/i);

    const tournaments = screen.getByText(/AI-Curated Tournaments/i).closest("li");
    expect(tournaments).toHaveTextContent(
      /title, year, genres, preference tier, duel count/i
    );
    expect(tournaments).toHaveTextContent(/theme or filter you enter/i);
    expect(tournaments).toHaveTextContent(/Requesty\.ai/i);

    expect(
      screen.getByText(/Raw ELO scores and account identifiers are never transmitted/i)
    ).toBeInTheDocument();
  });

  // The summary must name every processor the full policy does, for either sign-in provider (#980).
  it("discloses both sign-in providers and feedback screenshots", async () => {
    await renderLoaded(<ConsentModal onAccepted={vi.fn()} />);

    expect(screen.getByText(/OAuth tokens/i)).toHaveTextContent(/Trakt or SIMKL/i);
    expect(screen.getByText(/watch history/i)).toHaveTextContent(/Trakt or SIMKL/i);
    expect(screen.getByText(/Feedback reports/i)).toHaveTextContent(/screenshot/i);
  });

  it("discloses how rate-limit counters are keyed before and after sign-in", async () => {
    await renderLoaded(<ConsentModal onAccepted={vi.fn()} />);

    const hosting = screen.getByText(/Hosting and storage/i).closest("li");
    expect(hosting).toHaveTextContent(/IP address before sign-in/i);
    expect(hosting).toHaveTextContent(/account ID after sign-in/i);
    expect(hosting).toHaveTextContent(/at most one day/i);
  });

  // Read the processors from the policy itself so a service added there fails here
  // until the summary names it too.
  it("names every processor in the privacy policy's Third-Party Services list", async () => {
    const { unmount } = await renderLoaded(<PrivacyPolicy />);
    const services = screen.getByRole("heading", { name: /third-party services/i }).closest("section");
    const processors = [...services.querySelectorAll("li > strong")].map((el) =>
      el.textContent.replace(/\s*\(.*\)$/, "")
    );
    expect(processors.length).toBeGreaterThan(0);
    unmount();

    await renderLoaded(<ConsentModal onAccepted={vi.fn()} />);
    const summary = screen.getByText(/collects the following data/i).parentElement.textContent;
    for (const processor of processors) {
      expect(summary).toContain(processor);
    }
  });

  // The disclosed processor is the one LLM_BASE_URL points at (#984).
  it("names the configured gateway instead of Requesty", async () => {
    getAiGateway.mockResolvedValue({ vendor: "openrouter", host: "openrouter.ai" });
    await renderLoaded(<ConsentModal onAccepted={vi.fn()} />);

    for (const label of [/AI Watch Suggestions/i, /AI-Curated Tournaments/i]) {
      const item = screen.getByText(label).closest("li");
      expect(item).toHaveTextContent(/sent to OpenRouter/);
      expect(item).not.toHaveTextContent(/Requesty/);
    }
  });

  it("does not accept consent before the AI processor is known", () => {
    getAiGateway.mockReturnValue(new Promise(() => {}));
    render(<ConsentModal onAccepted={vi.fn()} />);

    expect(screen.getByRole("button", { name: /i accept/i })).toBeDisabled();
    expect(screen.getByText(/AI Watch Suggestions/i).closest("li")).not.toHaveTextContent(
      /Requesty/
    );
  });

  it("keeps accept disabled and says so when the AI processor cannot be loaded", async () => {
    getAiGateway.mockRejectedValue(new Error("Request failed"));
    render(<ConsentModal onAccepted={vi.fn()} />);

    expect(await screen.findByText(/couldn't load the ai processor/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /i accept/i })).toBeDisabled();
  });

  it("calls acceptConsent('2.2') and passes the updated user to onAccepted", async () => {
    const user = { pool_import_status: "importing" };
    acceptConsent.mockResolvedValueOnce(user);
    const onAccepted = vi.fn();
    await renderLoaded(<ConsentModal onAccepted={onAccepted} />);
    fireEvent.click(screen.getByRole("button", { name: /i accept/i }));
    await waitFor(() => {
      expect(acceptConsent).toHaveBeenCalledWith("2.2");
      expect(onAccepted).toHaveBeenCalledOnce();
      expect(onAccepted).toHaveBeenCalledWith(user);
    });
  });

  it("shows Saving... and disables button while loading", async () => {
    let resolve;
    acceptConsent.mockReturnValueOnce(new Promise((r) => { resolve = r; }));
    await renderLoaded(<ConsentModal onAccepted={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: /i accept/i }));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /saving/i })).toBeDisabled();
    });
    resolve({});
  });

  it("re-enables button and shows error message when acceptConsent throws", async () => {
    acceptConsent.mockRejectedValueOnce(new Error("Network error"));
    await renderLoaded(<ConsentModal onAccepted={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: /i accept/i }));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /i accept/i })).not.toBeDisabled();
      expect(screen.getByText("Network error")).toBeInTheDocument();
    });
  });

  it("clears error on retry", async () => {
    acceptConsent
      .mockRejectedValueOnce(new Error("Network error"))
      .mockResolvedValueOnce({});
    const onAccepted = vi.fn();
    await renderLoaded(<ConsentModal onAccepted={onAccepted} />);
    fireEvent.click(screen.getByRole("button", { name: /i accept/i }));
    await waitFor(() => {
      expect(screen.getByText("Network error")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: /i accept/i }));
    await waitFor(() => {
      expect(screen.queryByText("Network error")).not.toBeInTheDocument();
      expect(onAccepted).toHaveBeenCalledOnce();
    });
  });

  // Withdrawn consent re-shows this screen; access and erasure must stay reachable (#778).
  it("offers the data export and account deletion without accepting", async () => {
    vi.stubGlobal("location", { href: "" });
    deleteAccount.mockResolvedValueOnce(null);
    await renderLoaded(<ConsentModal onAccepted={vi.fn()} />);

    expect(screen.getByRole("link", { name: /download my data/i })).toHaveAttribute(
      "href",
      "/api/me/export"
    );
    fireEvent.click(screen.getByRole("button", { name: /delete my account/i }));
    fireEvent.click(screen.getByRole("button", { name: /yes, delete everything/i }));
    await waitFor(() => expect(window.location.href).toBe("/login"));
    expect(deleteAccount).toHaveBeenCalledOnce();
    expect(acceptConsent).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });
});
