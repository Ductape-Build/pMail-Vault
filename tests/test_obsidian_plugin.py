from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "template" / ".obsidian" / "plugins" / "pmail-inbox"
MANIFEST_PATH = PLUGIN_DIR / "manifest.json"
MAIN_JS_PATH = PLUGIN_DIR / "main.js"
STYLES_CSS_PATH = PLUGIN_DIR / "styles.css"
MAIL_RULES_TEMPLATE = REPO_ROOT / "template" / "_shared" / "mail-rules.md"


class TestObsidianPlugin(unittest.TestCase):
    def test_manifest_json_valid(self) -> None:
        self.assertTrue(MANIFEST_PATH.is_file(), f"Missing {MANIFEST_PATH}")
        data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        self.assertEqual(data.get("id"), "pmail-inbox")
        self.assertEqual(data.get("name"), "pMail Inbox")
        self.assertTrue(isinstance(data.get("version"), str) and data["version"])
        self.assertTrue(isinstance(data.get("minAppVersion"), str) and data["minAppVersion"])
        self.assertTrue(data.get("isDesktopOnly"))

    def test_styles_css_uses_obsidian_vars(self) -> None:
        self.assertTrue(STYLES_CSS_PATH.is_file(), f"Missing {STYLES_CSS_PATH}")
        css = STYLES_CSS_PATH.read_text(encoding="utf-8")
        self.assertIn("var(--background-primary)", css)
        self.assertIn("var(--interactive-accent)", css)
        self.assertIn("grid-template-columns", css)
        self.assertIsNone(
            re.search(r"#[0-9a-fA-F]{3,8}\b", css),
            "styles.css should use Obsidian CSS variables instead of hardcoded hex colors",
        )

    def test_main_js_syntax_check(self) -> None:
        self.assertTrue(MAIN_JS_PATH.is_file(), f"Missing {MAIN_JS_PATH}")
        proc = subprocess.run(
            ["node", "--check", str(MAIN_JS_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"node --check failed:\nstdout: {proc.stdout}\nstderr: {proc.stderr}",
        )

    def test_no_unsafe_html_sinks_in_main_js(self) -> None:
        source = MAIN_JS_PATH.read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", source)
        self.assertNotIn("outerHTML", source)
        self.assertNotIn("insertAdjacentHTML", source)

    def test_pure_helpers_via_node(self) -> None:
        mail_rules_sample = MAIL_RULES_TEMPLATE.read_text(encoding="utf-8")
        node_script = r"""
const assert = require("assert");
const Module = require("module");
const path = require("path");

const stubId = "\0obsidian-stub";
const origResolve = Module._resolveFilename;
Module._resolveFilename = function (request, parent, isMain, options) {
  if (request === "obsidian") return stubId;
  return origResolve.call(this, request, parent, isMain, options);
};
require.cache[stubId] = {
  id: stubId,
  filename: stubId,
  loaded: true,
  exports: {
    Plugin: class Plugin {},
    ItemView: class ItemView {},
    Notice: class Notice {},
    TFile: class TFile {},
    setIcon: () => {},
  },
};

const pluginPath = process.argv[1];
const templateRules = process.argv[2];
const PluginExport = require(path.resolve(pluginPath));
assert.strictEqual(typeof PluginExport, "function");
const h = PluginExport._helpers;
assert.ok(h, "_helpers must be exported");

// 1. parseFrontmatterFallback
const sampleNote = [
  "---",
  "type: mail-thread",
  'subject: "Cabinet Delivery: Phase 2"',
  "from_email: jane@cabinets.example.com",
  "from_name: Jane Doe",
  "status: review",
  "bucket: decision",
  'project: "[[Kitchen Remodel]]"',
  'people: ["[[Jane Doe]]", "[[Bob Smith]]"]',
  "message_count: 2",
  "---",
  "",
  "# Cabinet Delivery: Phase 2",
  "",
  "> [!important] Agent Proposal",
  "> Summary line inside callout",
  "> - [x] log_note | [[Kitchen Remodel]] | 2026-12-06: Cabinets ready Dec 12.",
  "> - [ ] create_task | [[Kitchen Remodel]] | Confirm delivery access.",
  "",
  "## Thread",
  "",
  "<!-- msg:aaa111 -->",
  "### 2026-12-06T15:23:00Z — Jane Doe <jane@cabinets.example.com>",
  "",
  "Hi team, cabinets are ready for delivery on Dec 12.",
  "Track here: https://tracking.example.com/very/long/tracking/path/with/many/query/params?token=abcdefghijklmnopqrstuvwxyz0123456789",
  "",
  "On Fri, Dec 5, 2026 at 9:15 AM David <david@example.com> wrote:",
  "> Can we confirm the delivery date?",
  "> Thanks!",
  "",
  "<!-- msg:bbb222 -->",
  "### 2026-12-05T17:15:00Z — David <david@example.com>",
  "",
  "Can we confirm the delivery date?",
].join("\n");

const fm = h.parseFrontmatterFallback(sampleNote);
assert.strictEqual(fm.subject, "Cabinet Delivery: Phase 2");
assert.strictEqual(fm.status, "review");
assert.strictEqual(fm.bucket, "decision");
assert.strictEqual(fm.project, "[[Kitchen Remodel]]");
assert.deepStrictEqual(fm.people, ["[[Jane Doe]]", "[[Bob Smith]]"]);
assert.strictEqual(fm.message_count, 2);

// 2. parseProposals & toggleProposalLine
const proposals = h.parseProposals(sampleNote);
assert.strictEqual(proposals.length, 2);
assert.strictEqual(proposals[0].checked, true);
assert.strictEqual(proposals[0].kind, "log_note");
assert.strictEqual(proposals[0].target, "[[Kitchen Remodel]]");
assert.strictEqual(proposals[0].text, "2026-12-06: Cabinets ready Dec 12.");
assert.strictEqual(proposals[1].checked, false);
assert.strictEqual(proposals[1].kind, "create_task");

const toggledOnce = h.toggleProposalLine(sampleNote, proposals[0].lineIndex);
const afterToggle1 = h.parseProposals(toggledOnce);
assert.strictEqual(afterToggle1[0].checked, false);
assert.strictEqual(afterToggle1[1].checked, false);

const toggledSecond = h.toggleProposalLine(toggledOnce, proposals[1].lineIndex, true);
const afterToggle2 = h.parseProposals(toggledSecond);
assert.strictEqual(afterToggle2[0].checked, false);
assert.strictEqual(afterToggle2[1].checked, true);

// 3. parseThreadMessages
const messages = h.parseThreadMessages(sampleNote);
assert.strictEqual(messages.length, 2);
assert.strictEqual(messages[0].id, "msg:aaa111");
assert.strictEqual(messages[0].date, "2026-12-06T15:23:00Z");
assert.strictEqual(messages[0].senderName, "Jane Doe");
assert.strictEqual(messages[0].senderEmail, "jane@cabinets.example.com");
assert.strictEqual(messages[1].id, "msg:bbb222");
assert.strictEqual(messages[1].senderEmail, "david@example.com");

// 4. splitQuotedReply
const split1 = h.splitQuotedReply(messages[0].body);
assert.ok(split1.fresh.includes("cabinets are ready"));
assert.ok(!split1.fresh.includes("On Fri, Dec 5"));
assert.ok(split1.quoted.startsWith("On Fri, Dec 5, 2026"));

const wrappedReply = [
  "Sounds good, approved.",
  "",
  "On Fri, Dec 5, 2026 at 4:00 PM Jane Doe",
  "<jane@cabinets.example.com> wrote:",
  "> Please approve the quote.",
].join("\n");
const splitWrapped = h.splitQuotedReply(wrappedReply);
assert.strictEqual(splitWrapped.fresh, "Sounds good, approved.");
assert.ok(splitWrapped.quoted.includes("<jane@cabinets.example.com> wrote:"));

const gtOnlyReply = [
  "Got it, thanks!",
  "",
  "> Previous line 1",
  "> Previous line 2",
].join("\n");
const splitGt = h.splitQuotedReply(gtOnlyReply);
assert.strictEqual(splitGt.fresh, "Got it, thanks!");
assert.strictEqual(splitGt.quoted, "> Previous line 1\n> Previous line 2");

const cleanMsg = h.splitQuotedReply("Just a fresh message with no quotes.");
assert.strictEqual(cleanMsg.fresh, "Just a fresh message with no quotes.");
assert.strictEqual(cleanMsg.quoted, "");

// 5. parseRulesTable & formatRulesTable
const initialRules = h.parseRulesTable(templateRules);
assert.deepStrictEqual(initialRules, []);

const nextRules = [
  { field: "from", pattern: "noreply@alerts.example.com", effect: "mute", value: "" },
  { field: "domain", pattern: "promo.example.com", effect: "mute", value: "" },
  { field: "from", pattern: "vip@client.example.com", effect: "keep", value: "" },
  { field: "subject", pattern: "*Kitchen*", effect: "project", value: "[[Kitchen Remodel]]" },
];
const updatedMd = h.formatRulesTable(templateRules, nextRules);
assert.ok(updatedMd.includes("# Mail Rules"));
assert.ok(updatedMd.includes("<!-- Example:"));
const parsedBack = h.parseRulesTable(updatedMd);
assert.deepStrictEqual(parsedBack, nextRules);

// 6. tokenizeUrls & shortenUrl
const longUrl = "https://tracking.example.com/very/long/tracking/path/with/many/query/params?token=abcdefghijklmnopqrstuvwxyz0123456789";
const shortLabel = h.shortenUrl(longUrl);
assert.ok(shortLabel.startsWith("[tracking.example.com/"));
assert.ok(shortLabel.endsWith("]"));
assert.ok(shortLabel.length < 60);

const toks = h.tokenizeUrls(`See ${longUrl} and javascript:alert(1) now.`);
const urlToks = toks.filter((t) => t.type === "url");
assert.strictEqual(urlToks.length, 1);
assert.strictEqual(urlToks[0].href, longUrl);
assert.strictEqual(urlToks[0].label, shortLabel);

console.log("ALL_NODE_HELPER_ASSERTIONS_PASSED");
"""
        proc = subprocess.run(
            ["node", "-e", node_script, str(MAIN_JS_PATH), mail_rules_sample],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node helper test failed:\nstdout: {proc.stdout}\nstderr: {proc.stderr}",
        )
        self.assertIn("ALL_NODE_HELPER_ASSERTIONS_PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main()
