import { useEffect, useState } from "react";
import { getAiGateway } from "../api";

// Processor details per gateway the backend recognises (Settings.llm_gateway_vendor).
// Each claim here is legal text shown to users, so it must hold for that vendor.
const KNOWN_GATEWAYS = {
  requesty: {
    name: "Requesty.ai",
    summary:
      "Routes AI requests to underlying models (e.g. Google Gemini). Prompts are not stored by Requesty.ai. EU-hosted (Frankfurt). GDPR DPA available on request.",
    retention:
      "AI requests processed via Requesty.ai are not stored by Requesty.ai; prompt content is discarded after delivery.",
  },
  openrouter: {
    name: "OpenRouter",
    summary:
      "Routes AI requests to underlying models (e.g. Google Gemini). Based in the United States, so AI requests are processed outside the EU.",
    retention:
      "OpenRouter does not store prompt content unless prompt logging is enabled for FilmDuel's account, which it is not.",
  },
};

/**
 * Maps the backend's `{vendor, host}` to the processor text the policy and
 * consent modal show. A host the backend does not recognise is named as is,
 * with no claim about where it is hosted or what it keeps.
 */
export function describeAiGateway(info) {
  if (!info) return null;
  return (
    KNOWN_GATEWAYS[info.vendor] ?? {
      name: info.host,
      summary:
        "The AI gateway this FilmDuel deployment is configured to use; it routes AI requests to underlying models. FilmDuel makes no claim here about where it is hosted or whether it stores prompts.",
      retention: null,
    }
  );
}

/** `gateway` is null until the configured gateway is known; `error` is set if that failed. */
export function useAiGateway() {
  const [gateway, setGateway] = useState(null);
  const [error, setError] = useState(false);

  useEffect(() => {
    let active = true;
    getAiGateway()
      .then((info) => {
        if (active) setGateway(describeAiGateway(info));
      })
      .catch(() => {
        if (active) setError(true);
      });
    return () => {
      active = false;
    };
  }, []);

  return { gateway, error };
}
