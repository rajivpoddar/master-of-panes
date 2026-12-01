import assert from "node:assert/strict";
import test from "node:test";
import { ctoSlackRoute } from "../src/ctoSlackRoute.js";
import { CTO_SLACK_USER_ID } from "../src/ctoPane.js";

const cto = `<@${CTO_SLACK_USER_ID}>`;
test("only explicit CTO mentions take the dedicated route; broadcasts and quoted mentions never do", () => {
  assert.equal(ctoSlackRoute(`${cto} <!channel> <!here> <@U0ALEAYCAUT>`, "UHUMAN"), "cto");
  assert.equal(ctoSlackRoute(`<@${CTO_SLACK_USER_ID}|CTO>`, "U0ALEAYCAUT"), "cto");
  assert.equal(ctoSlackRoute(`${cto} <!channel>`, CTO_SLACK_USER_ID), "ignore_self");
  for (const text of ["<!channel> <!here> <@U0ALEAYCAUT>", `> ${cto}`, `&gt; ${cto}`, `\`${cto}\``, `\`\`\`\n${cto}\n\`\`\``]) {
    assert.equal(ctoSlackRoute(text, "UHUMAN"), "legacy");
  }
});
