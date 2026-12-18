import { describe, it, expect } from "vitest";
import { describeAiGateway } from "../lib/aiGateway";

describe("describeAiGateway", () => {
  it("states Requesty's EU hosting and DPA", () => {
    const gateway = describeAiGateway({ vendor: "requesty", host: "router.requesty.ai" });
    expect(gateway.name).toBe("Requesty.ai");
    expect(gateway.summary).toMatch(/EU-hosted \(Frankfurt\)/);
    expect(gateway.summary).toMatch(/GDPR DPA/);
  });

  it("does not give OpenRouter Requesty's EU claims", () => {
    const gateway = describeAiGateway({ vendor: "openrouter", host: "openrouter.ai" });
    expect(gateway.name).toBe("OpenRouter");
    expect(gateway.summary).not.toMatch(/Frankfurt|EU-hosted|DPA/);
  });

  it("names an unrecognised gateway by host and claims nothing about it", () => {
    const gateway = describeAiGateway({ vendor: null, host: "api.example.com" });
    expect(gateway.name).toBe("api.example.com");
    expect(gateway.summary).not.toMatch(/Frankfurt|EU-hosted|DPA|not stored/);
    expect(gateway.retention).toBeNull();
  });
});
