#!/usr/bin/env node
// Smoke test for issue #4208 — verify the jq filter that pulls QA-report
// comments from a PR returns ALL matching comments concatenated in
// chronological order (not just the first one).
//
// Run: node --test ~/.claude/skills/codex-review-companion/codex-review-companion.test.mjs

import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  appendTransitionMarkerContract,
  composeReviewPrompt,
  DEFAULT_MODEL,
  DEFAULT_REVIEW_EFFORT,
  exactHeadOverrideReviewAdmission,
  isIssueOnlyArchReview,
  issueFromBranchName,
  parseVerdict,
  requiredCallerTimeoutMs,
  resolveIssueFromPrContext,
  sourceRequirementError,
  terminationDiagnostic,
  writeMarker,
  parseArgs,
} from "./codex-review-companion.mjs";

test("companion defaults to gpt-6.1-terra/low while preserving explicit overrides", () => {
  assert.equal(DEFAULT_MODEL, "gpt-6.1-terra");
  assert.equal(DEFAULT_REVIEW_EFFORT, "low");

  for (const reviewType of ["arch", "plan", "code", "qa"]) {
    const defaults = parseArgs(["--review-type", reviewType, "--pr", "123"]);
    assert.equal(defaults.model, "gpt-6.1-terra");
    assert.equal(defaults.effort, null);
  }

  const override = parseArgs([
    "--review-type",
    "code",
    "--pr",
    "123",
    "--model",
    "gpt-custom",
    "--effort",
    "low",
  ]);
  assert.equal(override.model, "gpt-custom");
  assert.equal(override.effort, "low");
});

function withPmStateDir(run) {
  const previous = process.env.HEYDONNA_PM_STATE_DIR;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "codex-review-override-"));
  process.env.HEYDONNA_PM_STATE_DIR = dir;
  try {
    return run(dir);
  } finally {
    if (previous === undefined) delete process.env.HEYDONNA_PM_STATE_DIR;
    else process.env.HEYDONNA_PM_STATE_DIR = previous;
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

function writeJson(file, value) {
  fs.writeFileSync(file, `${JSON.stringify(value)}\n`);
}

// The jq filter copied verbatim from codex-review-companion.mjs (qa-report
// fetch path added for #4208). If the script's filter changes, update here
// AND in the script.
const QA_REPORT_FILTER =
  '.comments | map(select(.body | test("QA Report|QA report|qa-report|Health Score|Verdict:|VERDICT:|## QA|Browser QA|Manual QA|Supplement"; "i"))) | map(.body) | join("\\n\\n---\\n\\n")';

function runJq(filter, input) {
  const jqBin = fs.existsSync("/opt/homebrew/bin/jq") ? "/opt/homebrew/bin/jq" : "jq";
  const r = spawnSync(jqBin, ["-r", filter], {
    input: JSON.stringify(input),
    encoding: "utf8",
  });
  if (r.status !== 0) {
    throw new Error(`jq failed: ${r.stderr}`);
  }
  return r.stdout.trim();
}

test("returns ALL QA-report comments concatenated, in chronological order", () => {
  const input = {
    comments: [
      { body: "## QA Report\n\nVerdict: PASS\n- T1 done" },
      { body: "Random PM directive comment, please rebase" },
      {
        body: "## QA Report Supplement\n\nT2 added: dark mode verified\nHealth Score: 0.5",
      },
    ],
  };
  const out = runJq(QA_REPORT_FILTER, input);
  assert.match(out, /T1 done/, "first QA report content present");
  assert.match(out, /T2 added/, "supplemental QA report content present");
  assert.doesNotMatch(out, /please rebase/, "non-QA comment excluded");
  // Order check: first report appears before supplement.
  assert.ok(
    out.indexOf("T1 done") < out.indexOf("T2 added"),
    "chronological order preserved",
  );
  // Separator present between concatenated comments.
  assert.match(out, /---/, "separator inserted between reports");
});

test("returns empty string when no QA-report-class comments", () => {
  const input = {
    comments: [
      { body: "Just a regular PM ack" },
      { body: "Codex P1 inline thread" },
    ],
  };
  const out = runJq(QA_REPORT_FILTER, input);
  assert.equal(out, "", "no QA reports → empty string");
});

test("matches a variety of QA-report markers (case-insensitive)", () => {
  const input = {
    comments: [
      { body: "Browser QA results: 3 screenshots attached" },
      { body: "VERDICT: CONDITIONAL PASS" },
      { body: "Manual QA — toolbar interactions OK" },
    ],
  };
  const out = runJq(QA_REPORT_FILTER, input);
  assert.match(out, /Browser QA results/);
  assert.match(out, /CONDITIONAL PASS/);
  assert.match(out, /Manual QA/);
  // All 3 separated.
  const sepCount = (out.match(/\n\n---\n\n/g) || []).length;
  assert.equal(sepCount, 2, "2 separators between 3 comments");
});

test("does not collapse to first comment only (regression for #4208)", () => {
  // The pre-fix bug used `first | .body` which would have returned only the
  // first matching comment. Confirm the new filter returns BOTH.
  const input = {
    comments: [
      { body: "## QA Report\n\nInitial: Verdict: FAIL — issue X" },
      {
        body: "## QA Report (rework)\n\nVerdict: PASS — X fixed in commit abc123",
      },
    ],
  };
  const out = runJq(QA_REPORT_FILTER, input);
  assert.match(out, /Initial: Verdict: FAIL/);
  assert.match(out, /X fixed in commit abc123/);
});

test("issue inference prefers current branch issue over unrelated body references", () => {
  const pr = {
    number: 5703,
    headRefName: "fix/5698-proofread-filler-word-under-removal",
    title: "fix(proofread): strengthen filler-removal prompt",
    body: "Refs #3568 and CP #11. This PR documents why those constraints matter.",
  };
  assert.equal(
    resolveIssueFromPrContext(pr, "fix/5698-proofread-filler-word-under-removal"),
    "5698",
  );
});

test("issue inference does not use first arbitrary body reference", () => {
  const pr = {
    number: 5703,
    headRefName: "feature/no-issue-token",
    title: "filler-word prompt update",
    body: "Refs #3568 and CP #11. No closing keyword here.",
  };
  assert.equal(resolveIssueFromPrContext(pr, "feature/no-issue-token"), "5703");
});

test("issue inference still honors closing keyword when branch has no issue", () => {
  const pr = {
    number: 5703,
    headRefName: "feature/filler-word-prompt",
    title: "filler-word prompt update",
    body: "Refs #3568. Fixes #5698.",
  };
  assert.equal(resolveIssueFromPrContext(pr, "feature/filler-word-prompt"), "5698");
});

test("branch issue parser handles HeyDonna slot branch shapes", () => {
  assert.equal(issueFromBranchName("fix/5698-proofread-filler-word-under-removal"), "5698");
  assert.equal(issueFromBranchName("feature/no-number"), null);
});

test("issue-only architecture review does not require a fake branch", () => {
  const args = { reviewType: "arch", issue: "6361", pr: null, branch: null };
  assert.equal(isIssueOnlyArchReview(args), true);
  assert.equal(sourceRequirementError(args), null);
});

test("non-architecture reviews still require a PR or branch", () => {
  for (const reviewType of ["plan", "code", "qa"]) {
    const args = { reviewType, issue: "6361", pr: null, branch: null };
    assert.equal(isIssueOnlyArchReview(args), false);
    assert.equal(sourceRequirementError(args), "--pr <N> or --branch <name> required");
  }
});

test("architecture review without any target remains invalid", () => {
  const args = { reviewType: "arch", issue: null, pr: null, branch: null };
  assert.match(sourceRequirementError(args), /requires --issue/);
});

test("issue-only architecture prompt names the baseline and does not synthesize an empty diff", () => {
  const prompt = composeReviewPrompt("ISSUE BODY AND FOCUS", {
    mode: "issue-only",
    baselineRef: "origin/main",
    baselineSha: "abc123",
  });
  assert.match(prompt, /ISSUE-ONLY ARCHITECTURE REVIEW/);
  assert.match(prompt, /no implementation diff is expected/i);
  assert.match(prompt, /BASELINE_REF: origin\/main/);
  assert.match(prompt, /BASELINE_SHA: abc123/);
  assert.doesNotMatch(prompt, /== DIFF/);
});

test("code review prompt requires PM transition marker fields", () => {
  const prompt = appendTransitionMarkerContract("REVIEW", {
    reviewType: "code",
    pr: "6502",
  });
  assert.match(prompt, /RUNTIME_CONTROL_POINT:/);
  assert.match(prompt, /PASS_SCOPE: phase-a/);
  assert.match(prompt, /READINESS_CEILING: qa-passed-awaiting-ci/);
});

test("code review parses PM transition marker fields", () => {
  const parsed = parseVerdict(
    "code",
    [
      "VERDICT: APPROVE",
      "RUNTIME_CONTROL_POINT: lib/utils/auto-apply-scheduler.ts scheduleDeferredLayout",
      "PASS_SCOPE: phase-a",
      "READINESS_CEILING: qa-passed-awaiting-ci",
    ].join("\n"),
  );
  assert.equal(parsed.runtimeControlPoint, "lib/utils/auto-apply-scheduler.ts scheduleDeferredLayout");
  assert.equal(parsed.passScope, "phase-a");
  assert.equal(parsed.readinessCeiling, "qa-passed-awaiting-ci");
});

test("generated PM marker carries legacy and structured transition fields", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "codex-review-marker-"));
  const marker = path.join(dir, "marker.md");
  // Do not publish a synthetic review into the real canonical history.
  const write = fs.writeFileSync;
  t.mock.method(fs, "writeFileSync", (file, ...args) => {
    if (String(file).startsWith("/tmp/codex-review-companion/")) return;
    return write.call(fs, file, ...args);
  });
  try {
    writeMarker(
      {
        pr: "6502",
        issue: "6499",
        reviewType: "code",
        markerFile: marker,
        repoRoot: dir,
        _currentHead: "341b9e66dc0cfde5c4e4646619a02c899b2828aa",
      },
      {
        verdict: "APPROVE",
        effort: null,
        findings: [],
        blockers: [],
        runtimeControlPoint: "auto-apply scheduler",
        passScope: "phase-a",
        readinessCeiling: "qa-passed-awaiting-ci",
      },
      "VERDICT: APPROVE",
    );
    const text = fs.readFileSync(marker, "utf8");
    assert.match(text, /^HEAD_SHA: 341b9e66/m);
    assert.match(text, /^headRefOid: 341b9e66/m);
    assert.match(text, /^runtime_control_point: auto-apply scheduler$/m);
    assert.match(text, /^pass_scope: phase-a$/m);
    assert.match(text, /^readiness_ceiling: qa-passed-awaiting-ci$/m);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("caller timeout contract leaves one minute for cleanup", () => {
  assert.equal(requiredCallerTimeoutMs(9 * 60 * 1000), 10 * 60 * 1000);
});

test("SIGTERM diagnostic is classified as caller termination, not Codex down", () => {
  const diagnostic = terminationDiagnostic({
    signal: "SIGTERM",
    phase: "reviewing",
    elapsedMs: 180000,
    internalTimeoutMs: 9 * 60 * 1000,
  });
  assert.match(diagnostic, /classification=CALLER_TIMEOUT_OR_TERMINATION/);
  assert.match(diagnostic, /signal=SIGTERM/);
  assert.match(diagnostic, /phase=reviewing/);
  assert.match(diagnostic, /required_outer_timeout_ms=600000/);
  assert.doesNotMatch(diagnostic, /CODEX_DOWN/);
});

test("admits one exact-head Phase A review after a resolved CTO override", () => {
  withPmStateDir((dir) => {
    const pr = "6502";
    const head = "3e46a0507b730e5dc44ca974d5b92f35eed2e34a";
    const marker = path.join(dir, `pm-claude-code-review-${pr}-${head}.md`);
    const proof = path.join(dir, "cto-proof.md");
    fs.writeFileSync(proof, "verified\n");
    writeJson(path.join(dir, `pm-rescope-pr-${pr}.json`), {
      pr: Number(pr),
      headRefOid: head,
      status: "resolved",
      terminal_decision: "override_with_evidence",
      terminal_decision_proof: proof,
    });
    writeJson(path.join(dir, `pm-review-pending-${pr}.json`), {
      pr: Number(pr),
      headRefOid: head,
      status: "pending",
      scope: "phase-a",
      expected_marker: marker,
    });

    const result = exactHeadOverrideReviewAdmission(
      { pr, markerFile: marker, repoRoot: "/repo" },
      () => ({ code: 0, stdout: `${head}\n`, stderr: "" }),
    );
    assert.equal(result.allowed, true);
    assert.equal(result.head, head);
  });
});

test("rejects override review admission on head drift or an existing marker", () => {
  withPmStateDir((dir) => {
    const pr = "6502";
    const head = "3e46a0507b730e5dc44ca974d5b92f35eed2e34a";
    const marker = path.join(dir, `pm-claude-code-review-${pr}-${head}.md`);
    const proof = path.join(dir, "cto-proof.md");
    fs.writeFileSync(proof, "verified\n");
    writeJson(path.join(dir, `pm-rescope-pr-${pr}.json`), {
      pr: Number(pr),
      headRefOid: head,
      status: "resolved",
      terminal_decision: "override_with_evidence",
      terminal_decision_proof: proof,
    });
    writeJson(path.join(dir, `pm-review-pending-${pr}.json`), {
      pr: Number(pr),
      headRefOid: head,
      status: "pending",
      scope: "phase-a",
      expected_marker: marker,
    });

    const args = { pr, markerFile: marker, repoRoot: "/repo" };
    const drifted = exactHeadOverrideReviewAdmission(
      args,
      () => ({ code: 0, stdout: "different-head\n", stderr: "" }),
    );
    assert.equal(drifted.allowed, false);

    fs.writeFileSync(marker, "existing review\n");
    const duplicate = exactHeadOverrideReviewAdmission(
      args,
      () => ({ code: 0, stdout: `${head}\n`, stderr: "" }),
    );
    assert.equal(duplicate.allowed, false);
  });
});

// --- plan-review cap counting (2026-10-09): head-scoped, real rounds only ---
import crypto from "node:crypto";
import { runReviewBudget } from "./codex-review-companion.mjs";

function planMarker(issue, head, ts, blockerClass) {
  return [
    "VERDICT: REVISE",
    "MARKER_PROVENANCE: codex-review-companion",
    "TYPE: plan-review",
    `TIMESTAMP: ${ts}`,
    `ISSUE: #${issue}`,
    `HEAD_SHA: ${head}`,
    "BLOCKER_ID: B-1",
    `BLOCKER_CLASS: ${blockerClass}`,
    "BLOCKER_STATUS: OPEN",
    "",
  ].join("\n");
}

function withPlanHistory(markers, fn) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "plan-hist-"));
  const legacy = fs.mkdtempSync(path.join(os.tmpdir(), "plan-legacy-"));
  const prev = [process.env.CODEX_REVIEW_HISTORY_DIR, process.env.CODEX_REVIEW_LEGACY_DIR];
  process.env.CODEX_REVIEW_HISTORY_DIR = root;
  process.env.CODEX_REVIEW_LEGACY_DIR = legacy;
  markers.forEach((text, i) => fs.writeFileSync(path.join(legacy, `plan-issue-777-${i}.md`), text));
  const runner = (cmd, a) =>
    a[0] === "rev-parse" ? { code: 0, stdout: "/repo\n" } : { code: 1, stdout: "" };
  try {
    return fn(runner);
  } finally {
    process.env.CODEX_REVIEW_HISTORY_DIR = prev[0];
    process.env.CODEX_REVIEW_LEGACY_DIR = prev[1];
    if (prev[0] === undefined) delete process.env.CODEX_REVIEW_HISTORY_DIR;
    if (prev[1] === undefined) delete process.env.CODEX_REVIEW_LEGACY_DIR;
  }
}

const HEAD_A = "a".repeat(40);
const HEAD_B = "b".repeat(40);

test("plan cap: rounds on a different head do not carry over", () => {
  const markers = [1, 2, 3].map((i) => planMarker(777, HEAD_A, i, `C${i}`));
  withPlanHistory(markers, (runner) => {
    const r = runReviewBudget({ issue: "777", reviewType: "plan", repoRoot: "/repo", _currentHead: HEAD_B }, runner);
    assert.equal(r.ok, true);
    assert.equal(r.budget.decision, "allowed");
    assert.equal(r.budget.blocking_round_counts_48h.plan, 0);
    const same = runReviewBudget({ issue: "777", reviewType: "plan", repoRoot: "/repo", _currentHead: HEAD_A }, runner);
    assert.equal(same.budget.blocking_round_counts_48h.plan, 3);
  });
});

test("plan cap: same blocker class caps at 2 real rounds on the head", () => {
  const markers = [1, 2].map((i) => planMarker(777, HEAD_A, i, "PROOF"));
  withPlanHistory(markers.slice(0, 1), (runner) => {
    const r = runReviewBudget({ issue: "777", reviewType: "plan", repoRoot: "/repo", _currentHead: HEAD_A }, runner);
    assert.equal(r.budget.decision, "allowed");
    assert.deepEqual(r.budget.cap_reasons, []);
  });
  withPlanHistory(markers, (runner) => {
    const r = runReviewBudget({ issue: "777", reviewType: "plan", repoRoot: "/repo", _currentHead: HEAD_A }, runner);
    assert.equal(r.budget.decision, "rescue_required");
  });
});
