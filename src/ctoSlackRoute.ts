import { CTO_SLACK_USER_ID } from "./ctoPane.js";

/** The legacy router remains responsible for every event not explicitly addressed to CTO. */
export function ctoSlackRoute(text: string, user: unknown): "legacy" | "cto" | "ignore_self" {
  const prose = text.replace(/```[\s\S]*?(?:```|$)/g, "").split(/\r?\n/)
    .filter((line) => !/^\s*(?:>|&gt;)/.test(line)).join("\n").replace(/`[^`\r\n]*`/g, "");
  const addressed = [...prose.matchAll(/<@(U[A-Z0-9]+)(?:\|[^>\r\n]*)?>/g)]
    .some((m) => m[1] === CTO_SLACK_USER_ID);
  return addressed ? user === CTO_SLACK_USER_ID ? "ignore_self" : "cto" : "legacy";
}

export function dispatchCtoSlackRoute(
  body: { text: unknown; formatted: unknown; user?: unknown; channel?: unknown; ts?: unknown },
  target: string,
  send: (key: string, text: unknown) => Promise<Response>,
): Response | Promise<Response> | null {
  const { text, user, channel, ts, formatted } = body;
  const cto = typeof text === "string" ? ctoSlackRoute(text, user) : "legacy";
  if (cto === "legacy") return null;
  if (cto === "ignore_self") return Response.json({ success: true, routed: [], targets: [] });
  if (typeof channel !== "string" || !/^[CDG][A-Z0-9]+$/.test(channel)
    || typeof ts !== "string" || !/^\d+\.\d+$/.test(ts)) {
    return Response.json({ success: false, reason: "slack_source_required", targets: [target] }, { status: 400 });
  }
  return send(`slack-event:${channel}/${ts}`, formatted);
}
