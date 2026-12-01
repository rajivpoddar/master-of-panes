import { CTO_SLACK_USER_ID } from "./ctoPane.js";

/** The legacy router remains responsible for every event not explicitly addressed to CTO. */
export function ctoSlackRoute(text: string, user: unknown): "legacy" | "cto" | "ignore_self" {
  const prose = text.replace(/```[\s\S]*?(?:```|$)/g, "").split(/\r?\n/)
    .filter((line) => !/^\s*(?:>|&gt;)/.test(line)).join("\n").replace(/`[^`\r\n]*`/g, "");
  const addressed = [...prose.matchAll(/<@(U[A-Z0-9]+)(?:\|[^>\r\n]*)?>/g)]
    .some((m) => m[1] === CTO_SLACK_USER_ID);
  return addressed ? user === CTO_SLACK_USER_ID ? "ignore_self" : "cto" : "legacy";
}
