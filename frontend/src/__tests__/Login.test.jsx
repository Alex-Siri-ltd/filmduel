import { act, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, it, expect, beforeEach, vi } from "vitest";

vi.mock("../api", () => ({ getAuthProviders: vi.fn() }));

import { getAuthProviders } from "../api";
import Login from "../pages/Login";

describe("Login", () => {
  beforeEach(() => {
    getAuthProviders.mockReturnValue(new Promise(() => {}));
  });

  const renderLogin = () =>
    render(
      <MemoryRouter>
        <Login />
      </MemoryRouter>
    );

  it("renders 'Sign in with Trakt' buttons", () => {
    renderLogin();
    const buttons = screen.getAllByText("Sign in with Trakt");
    expect(buttons.length).toBeGreaterThanOrEqual(1);
  });

  it("sign in button links to /auth/login", () => {
    renderLogin();
    const buttons = screen.getAllByText("Sign in with Trakt");
    const link = buttons[0].closest("a");
    expect(link).toHaveAttribute("href", "/auth/login");
  });

  it("offers SIMKL sign-in when SIMKL is configured", async () => {
    getAuthProviders.mockResolvedValue({ simkl: true });
    renderLogin();
    const links = await screen.findAllByRole("link", { name: "Sign in with SIMKL" });
    expect(links).toHaveLength(2);
    links.forEach((link) => expect(link).toHaveAttribute("href", "/auth/simkl/login"));
  });

  it.each([
    ["SIMKL is not configured", () => Promise.resolve({ simkl: false })],
    ["the provider lookup fails", () => Promise.reject(new Error("Request failed"))],
  ])("does not mention SIMKL when %s", async (_case, lookup) => {
    getAuthProviders.mockImplementation(lookup);
    renderLogin();
    await act(async () => {});
    expect(screen.queryByText(/SIMKL/)).not.toBeInTheDocument();
    expect(screen.getAllByText("Sign in with Trakt")).toHaveLength(2);
  });

  it("renders FILMDUEL branding", () => {
    renderLogin();
    expect(screen.getByText("FILMDUEL")).toBeInTheDocument();
  });

  it("renders tagline text", () => {
    renderLogin();
    expect(screen.getByText("Rate films. Rank everything.")).toBeInTheDocument();
  });

  it("renders the logo image", () => {
    renderLogin();
    const logo = screen.getByAltText("FilmDuel");
    expect(logo).toBeInTheDocument();
    expect(logo.tagName).toBe("IMG");
  });

  it("renders Privacy Policy footer link pointing to /privacy", () => {
    renderLogin();
    const link = screen.getByRole("link", { name: /privacy policy/i });
    expect(link).toBeInTheDocument();
    expect(link).toHaveAttribute("href", "/privacy");
  });
});
