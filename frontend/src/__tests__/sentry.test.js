import { describe, it, expect, vi, afterEach } from "vitest";
import * as Sentry from "@sentry/react";
import { initSentry, redactText, scrubBreadcrumb, scrubEvent } from "../lib/sentry";

function parseEnvelopeEvents(bodies) {
  const events = [];
  for (const body of bodies) {
    for (const line of String(body).split("\n")) {
      if (!line.trim()) continue;
      try {
        const parsed = JSON.parse(line);
        if (parsed.exception || parsed.message) events.push(parsed);
      } catch {
        // Skip non-JSON envelope lines.
      }
    }
  }
  return events;
}

describe("initSentry", () => {
  afterEach(async () => {
    await Sentry.close();
    Sentry.getCurrentScope().clearBreadcrumbs();
    Sentry.getIsolationScope().clearBreadcrumbs();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("does nothing without a DSN", () => {
    expect(initSentry("")).toBe(false);
    expect(Sentry.getClient()).toBeUndefined();
  });

  it("initialises with PII off, scrubbing, and no DOM or console breadcrumbs", async () => {
    const sent = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url, opts) => {
        sent.push(opts.body);
        return { status: 200, headers: new Headers() };
      }),
    );
    vi.spyOn(console, "error").mockImplementation(() => {});
    vi.spyOn(console, "log").mockImplementation(() => {});

    expect(initSentry("https://k@o1.ingest.sentry.io/1")).toBe(true);
    const options = Sentry.getClient().getOptions();
    expect(options.sendDefaultPii).toBe(false);
    expect(options.beforeSend).toBe(scrubEvent);
    expect(options.beforeBreadcrumb).toBe(scrubBreadcrumb);

    console.error("failed", new Error(`boom ${USER_ID}`));
    console.log("secret", USER_ID);

    const button = document.createElement("button");
    button.setAttribute("aria-label", "The Godfather");
    document.body.appendChild(button);
    button.click();
    button.remove();

    Sentry.captureException(new Error("top-level boom"));
    await Sentry.flush(2000);

    const raw = sent.join("\n");
    const events = parseEnvelopeEvents(sent);
    expect(events).toHaveLength(1);
    expect(events[0].exception.values[0].value).toBe("top-level boom");
    const disallowed = (events[0].breadcrumbs ?? []).filter(
      (b) => b.category === "console" || b.category?.startsWith("ui."),
    );
    expect(disallowed).toEqual([]);
    expect(raw).not.toContain(USER_ID);
    expect(raw).not.toContain("The Godfather");
  });
});

const USER_ID = "3f2b8c1e-9d4a-4b7e-8c21-5a6f0e9d1b23";
const OTHER_ID = "9c1a2b3d-4e5f-6071-8293-a4b5c6d7e8f9";

describe("redactText", () => {
  it("cuts embedded URLs at the query, masks /users/<id> and filters UUIDs", () => {
    expect(
      redactText(
        `GET https://api.trakt.tv/users/alice/history?code=x failed for ${USER_ID.toUpperCase()}`,
      ),
    ).toBe("GET https://api.trakt.tv/users/[Filtered]/history failed for [Filtered]");
  });

  it("redacts every URL, user path and UUID in the text, not just the first", () => {
    const otherId = "9c1a2b3d-4e5f-6071-8293-a4b5c6d7e8f9";
    expect(redactText(`${USER_ID} then ${otherId}`)).toBe("[Filtered] then [Filtered]");
    expect(
      redactText("GET https://a.example/users/alice/users/bob?k=1 then https://b.example/y#k=2"),
    ).toBe("GET https://a.example/users/[Filtered]/users/[Filtered] then https://b.example/y");
  });

  it("leaves text without URLs or UUIDs alone", () => {
    expect(redactText("Network error")).toBe("Network error");
  });
});

describe("scrubEvent", () => {
  it("strips the query string, query data and Referer from the request and redacts path IDs", () => {
    const event = scrubEvent({
      request: {
        url: `https://filmduel.example/api/tournaments/${USER_ID}/matches/${OTHER_ID}?x=1`,
        query_string: "x=1",
        headers: { Referer: "https://filmduel.example/?code=x", "User-Agent": "ua" },
      },
    });
    expect(event.request.url).toBe(
      "https://filmduel.example/api/tournaments/[Filtered]/matches/[Filtered]",
    );
    expect(event.request).not.toHaveProperty("query_string");
    expect(event.request.headers).toEqual({ "User-Agent": "ua" });

    const lowercase = scrubEvent({
      request: {
        url: "https://filmduel.example/users/alice/profile#frag",
        headers: { referer: "https://filmduel.example/?code=x", "User-Agent": "ua" },
      },
    });
    expect(lowercase.request.url).toBe("https://filmduel.example/users/[Filtered]/profile");
    expect(lowercase.request.headers).toEqual({ "User-Agent": "ua" });
  });

  it("redacts URLs and UUIDs in the message and exception values", () => {
    const event = scrubEvent({
      message: `no pair for ${USER_ID}`,
      exception: {
        values: [
          { type: "TypeError", value: "Failed to fetch https://filmduel.example/duel?last_pair_token=s" },
          { type: "Error", value: `user ${USER_ID} not found` },
          { type: "Error" },
        ],
      },
    });
    expect(event.message).toBe("no pair for [Filtered]");
    expect(event.exception.values).toEqual([
      { type: "TypeError", value: "Failed to fetch https://filmduel.example/duel" },
      { type: "Error", value: "user [Filtered] not found" },
      { type: "Error" },
    ]);
  });

  it("leaves events without a request alone", () => {
    expect(scrubEvent({ message: "boom" })).toEqual({ message: "boom" });
  });
});

describe("scrubBreadcrumb", () => {
  it("strips query strings and redacts path IDs from request and navigation URLs", () => {
    const fetchCrumb = scrubBreadcrumb({
      category: "fetch",
      data: { url: `/api/tournaments/${USER_ID}/matches/${OTHER_ID}?x=1`, method: "GET" },
    });
    expect(fetchCrumb.data).toEqual({
      url: "/api/tournaments/[Filtered]/matches/[Filtered]",
      method: "GET",
    });

    const navCrumb = scrubBreadcrumb({
      category: "navigation",
      data: {
        from: `/tournaments/${USER_ID}#frag`,
        to: `/users/alice/matches/${OTHER_ID}?code=x`,
      },
    });
    expect(navCrumb.data).toEqual({
      from: "/tournaments/[Filtered]",
      to: "/users/[Filtered]/matches/[Filtered]",
    });
  });

  it("redacts URLs and UUIDs in the message", () => {
    const crumb = scrubBreadcrumb({
      category: "ui",
      message: `opened https://filmduel.example/auth/callback?code=x as ${USER_ID}`,
    });
    expect(crumb.message).toBe("opened https://filmduel.example/auth/callback as [Filtered]");
  });
});
