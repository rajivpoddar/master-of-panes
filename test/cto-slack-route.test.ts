import assert from "node:assert/strict";
import test from "node:test";
import { ctoSlackRoute, dispatchCtoSlackRoute } from "../src/ctoSlackRoute.js";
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


test("dispatcher binds CTO sends to the original Slack tuple and never gives self, invalid or broadcast events to the CTO writer", async () => {
  const sent: Array<[string, unknown]> = [];
  const send = async (key: string, text: unknown) => { sent.push([key, text]); return Response.json({ accepted: true }); };
  const base = { user: "U0ALEAYCAUT", channel: "CFIXTURE", ts: "10.001", text: `hi ${cto} <!channel>`, formatted: "prompt" };
  assert.equal((await dispatchCtoSlackRoute(base, "cto", send))?.status, 200);
  assert.equal((await dispatchCtoSlackRoute({ ...base, ts: undefined }, "cto", send))?.status, 400);
  assert.deepEqual(await (await dispatchCtoSlackRoute({ ...base, user: CTO_SLACK_USER_ID }, "cto", send))?.json(), { success: true, routed: [], targets: [] });
  assert.equal(await dispatchCtoSlackRoute({ ...base, text: "<!channel> <!here>" }, "cto", send), null);
  assert.deepEqual(sent, [["slack-event:CFIXTURE/10.001", "prompt"]]);
});
