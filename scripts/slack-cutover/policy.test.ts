import { strict as assert } from "node:assert";
import { test } from "node:test";
import { accepts, CTO_USER, wake } from "./policy.ts";

const pushya = "UTESTPUSHYA";
const growth = { channel: "C0C7U35LBKR", ts: "1796131217.402359", user: "UTESTAUTHOR" };
const dev = { ...growth, channel: "C0ALZJHGE49" };

test("CTO gets explicit mentions in any visible channel, not ordinary growth or quoted examples", () => {
  for (const channel of [growth.channel, dev.channel, "CUNLISTED"]) {
    const event = { ...dev, channel, text: `Please review <@${CTO_USER}|Abhijit>.` };
    assert.equal(accepts(event, "cto", CTO_USER), true);
    assert.equal(accepts(event, "browser-owner", pushya), false);
  }
  assert.equal(accepts(growth, "cto", CTO_USER), false);
  assert.equal(accepts({ ...growth, text: `> <@${CTO_USER}>\n\`<@${CTO_USER}>\`` }, "cto", CTO_USER), false);
  assert.equal(accepts({ ...dev, blocks: [{ type: "rich_text_section", elements: [{ type: "user", user_id: CTO_USER }] }] }, "cto", CTO_USER), true);
});

test("browser owner gets growth, explicit asks and its own DMs but not unrelated traffic, echoes or edits", () => {
  assert.equal(accepts(growth, "browser-owner", pushya), true);
  assert.equal(accepts(dev, "browser-owner", pushya), false);
  assert.equal(accepts({ ...dev, text: `<@${pushya}> take a look` }, "browser-owner", pushya), true);
  assert.equal(accepts({ ...dev, channel: "DTEST" }, "browser-owner", pushya), true);
  assert.equal(accepts({ ...growth, user: pushya }, "browser-owner", pushya), false);
  assert.equal(accepts({ ...growth, subtype: "message_changed" }, "browser-owner", pushya), false);
});

test("wake preserves source and thread while encoding terminal control bytes as data", () => {
  const thread_ts = "1796131216.123456";
  const text = "one\ntwo\u001b[201~";
  const body = wake({ ...growth, thread_ts, text, files: [{ id: "FTEST" }] }, "browser-owner");
  assert.equal(body.includes("\u001b"), false);
  assert.deepEqual(JSON.parse(body.split("\n")[1]), { channel: growth.channel, ts: growth.ts, thread_ts, author: growth.user, text, file_ids: ["FTEST"] });
});
