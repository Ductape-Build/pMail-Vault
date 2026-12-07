"use strict";

const { execFile } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");
const { Plugin, ItemView, Notice, TFile, setIcon } = require("obsidian");

const VIEW_TYPE = "pmail-inbox-view";
const MAIL_RULES_PATH = "_shared/mail-rules.md";
const BUCKET_ORDER = ["decision", "action", "fyi", "unmatched", ""];
const BUCKET_LABELS = {
  decision: "Decision",
  action: "Action",
  fyi: "FYI",
  unmatched: "Unmatched",
  "": "Untriaged",
};
const VALID_RULE_FIELDS = new Set(["from", "domain", "subject"]);
const VALID_RULE_EFFECTS = new Set(["mute", "keep", "project"]);
const VALID_ACTION_KINDS = new Set([
  "log_note",
  "create_task",
  "update_waiting_on",
  "flag_change_order",
  "link_thread",
]);
const TABS = [
  { id: "queue", label: "Queue" },
  { id: "review", label: "Review" },
  { id: "new", label: "New" },
  { id: "waiting", label: "Waiting" },
  { id: "all", label: "All" },
  { id: "muted", label: "Muted" },
  { id: "rules", label: "Rules" },
];

function stripWikilink(val) {
  const s = String(val || "").trim();
  const m = s.match(/^\[\[([^\]|]+)(?:\|[^\]]+)?\]\]$/);
  return m ? m[1].trim() : s;
}

function toWikilink(val) {
  const clean = stripWikilink(val);
  return clean ? `[[${clean}]]` : "";
}

function extractDomain(email) {
  const s = String(email || "").trim().toLowerCase();
  const at = s.lastIndexOf("@");
  if (at === -1 || at === s.length - 1) return "";
  return s.slice(at + 1).replace(/[>\s]+$/, "");
}

function parseScalarYaml(raw) {
  let s = String(raw || "").trim();
  if (!s) return "";
  if (s[0] !== '"' && s[0] !== "'") {
    s = s.replace(/\s+#.*$/, "").trim();
  }
  if (!s) return "";
  if (s.length >= 2 && s[0] === '"' && s[s.length - 1] === '"') {
    try {
      return JSON.parse(s);
    } catch (_) {
      return s.slice(1, -1);
    }
  }
  if (s.length >= 2 && s[0] === "'" && s[s.length - 1] === "'") {
    return s.slice(1, -1).replace(/''/g, "'");
  }
  const low = s.toLowerCase();
  if (low === "null" || low === "~") return "";
  if (low === "true") return true;
  if (low === "false") return false;
  if (/^[+-]?\d+$/.test(s)) return parseInt(s, 10);
  return s;
}

function parseFlowListYaml(raw) {
  const inner = raw.trim().slice(1, -1).trim();
  if (!inner) return [];
  const items = [];
  let buf = "";
  let quote = null;
  for (let i = 0; i < inner.length; i++) {
    const ch = inner[i];
    if (quote === '"') {
      buf += ch;
      if (ch === "\\" && i + 1 < inner.length) {
        buf += inner[++i];
      } else if (ch === '"') {
        quote = null;
      }
    } else if (quote === "'") {
      buf += ch;
      if (ch === "'" && inner[i + 1] === "'") {
        buf += inner[++i];
      } else if (ch === "'") {
        quote = null;
      }
    } else if (ch === '"' || ch === "'") {
      quote = ch;
      buf += ch;
    } else if (ch === ",") {
      items.push(String(parseScalarYaml(buf)));
      buf = "";
    } else {
      buf += ch;
    }
  }
  if (buf.trim()) items.push(String(parseScalarYaml(buf)));
  return items;
}

function parseFrontmatterFallback(markdown) {
  const text = String(markdown || "").replace(/^\ufeff/, "");
  const m = text.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/);
  if (!m) return {};
  const lines = m[1].split(/\r?\n/);
  const data = {};
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) {
      i++;
      continue;
    }
    const km = line.match(/^([A-Za-z0-9_-]+):(.*)$/);
    if (!km) {
      i++;
      continue;
    }
    const key = km[1];
    const rest = km[2].trim();
    if (rest.startsWith("[") && rest.endsWith("]")) {
      data[key] = parseFlowListYaml(rest);
      i++;
    } else if (!rest) {
      const items = [];
      let j = i + 1;
      while (j < lines.length) {
        if (!lines[j].trim()) {
          j++;
          continue;
        }
        const bm = lines[j].match(/^\s+-\s*(.*)$/);
        if (bm) {
          items.push(String(parseScalarYaml(bm[1])));
          j++;
        } else {
          break;
        }
      }
      data[key] = items.length ? items : "";
      i = j;
    } else {
      data[key] = parseScalarYaml(rest);
      i++;
    }
  }
  return data;
}

function parseProposalPayload(payload) {
  const bracket = payload.match(/^\[([a-z_]+)\]\s*(.+?)\s*\|\s*(.+)$/);
  if (bracket && VALID_ACTION_KINDS.has(bracket[1].toLowerCase())) {
    return {
      kind: bracket[1].toLowerCase(),
      target: bracket[2].trim(),
      text: bracket[3].trim(),
    };
  }
  const firstPipe = payload.indexOf("|");
  if (firstPipe !== -1) {
    const secondPipe = payload.indexOf("|", firstPipe + 1);
    if (secondPipe !== -1) {
      const kind = payload.slice(0, firstPipe).trim().toLowerCase();
      const target = payload.slice(firstPipe + 1, secondPipe).trim();
      const text = payload.slice(secondPipe + 1).trim();
      if (VALID_ACTION_KINDS.has(kind)) {
        return { kind, target, text };
      }
    }
  }
  return null;
}

function parseProposals(markdown) {
  const lines = String(markdown || "").split(/\r?\n/);
  const proposals = [];
  let inCallout = false;
  let inHeading = false;

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (/^>\s*\[!important\]\s*Agent Proposal\b/i.test(line)) {
      inCallout = true;
      inHeading = false;
      continue;
    }
    if (/^##\s+Agent Proposal\s*$/i.test(line)) {
      inHeading = true;
      inCallout = false;
      continue;
    }
    if (inCallout) {
      if (!line.startsWith(">")) {
        inCallout = false;
      } else {
        const inner = line.slice(1).replace(/^ /, "");
        const cm = inner.match(/^\s*[-*]\s+\[([ xX])\]\s+(.+?)\s*$/);
        if (cm) {
          const parsed = parseProposalPayload(cm[2].trim());
          if (parsed) {
            proposals.push({
              lineIndex: i,
              checked: cm[1].toLowerCase() === "x",
              kind: parsed.kind,
              target: parsed.target,
              text: parsed.text,
              rawLine: line,
            });
          }
        }
        continue;
      }
    }
    if (inHeading) {
      if (/^##\s+/.test(line)) {
        inHeading = false;
      } else {
        const cm = line.match(/^\s*[-*]\s+\[([ xX])\]\s+(.+?)\s*$/);
        if (cm) {
          const parsed = parseProposalPayload(cm[2].trim());
          if (parsed) {
            proposals.push({
              lineIndex: i,
              checked: cm[1].toLowerCase() === "x",
              kind: parsed.kind,
              target: parsed.target,
              text: parsed.text,
              rawLine: line,
            });
          }
        }
      }
    }
  }
  return proposals;
}

function toggleProposalLine(markdown, lineIndex, forceChecked) {
  const raw = String(markdown || "");
  const eol = raw.includes("\r\n") ? "\r\n" : "\n";
  const lines = raw.split(/\r?\n/);
  if (lineIndex < 0 || lineIndex >= lines.length) return raw;
  const line = lines[lineIndex];
  const m = line.match(/^((?:>\s*)?\s*[-*]\s+\[)([ xX])(\]\s+.*)$/);
  if (!m) return raw;
  const nextChecked =
    typeof forceChecked === "boolean" ? forceChecked : m[2].toLowerCase() !== "x";
  lines[lineIndex] = `${m[1]}${nextChecked ? "x" : " "}${m[3]}`;
  return lines.join(eol);
}

function parseSenderField(rawSender) {
  const s = String(rawSender || "").trim();
  const angle = s.match(/^(.*?)\s*<([^<>]+)>\s*$/);
  if (angle) {
    return {
      senderName: angle[1].replace(/^["']|["']$/g, "").trim(),
      senderEmail: angle[2].trim(),
    };
  }
  if (s.includes("@")) {
    return { senderName: "", senderEmail: s };
  }
  return { senderName: s, senderEmail: "" };
}

function parseMessageHeading(headingText) {
  const clean = String(headingText || "").replace(/^###\s+/, "").trim();
  const sepMatch = clean.match(/^(.+?)\s+(?:—|--|-)\s+(.+)$/);
  if (sepMatch) {
    const date = sepMatch[1].trim();
    const sender = sepMatch[2].trim();
    const { senderName, senderEmail } = parseSenderField(sender);
    return { date, sender, senderName, senderEmail };
  }
  const { senderName, senderEmail } = parseSenderField(clean);
  return { date: "", sender: clean, senderName, senderEmail };
}

function parseThreadMessages(markdown) {
  const text = String(markdown || "").replace(/^\ufeff/, "");
  const withoutFm = text.replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, "");
  const threadMatch = withoutFm.match(/^##\s+Thread\s*$/m);
  const section = threadMatch
    ? withoutFm.slice(threadMatch.index + threadMatch[0].length).replace(/^\r?\n+/, "")
    : withoutFm.trim();

  if (!section.trim()) return [];

  const lines = section.split(/\r?\n/);
  const messages = [];
  let current = null;
  let pendingId = "";

  const flush = () => {
    if (!current) return;
    current.body = current.bodyLines.join("\n").trim();
    delete current.bodyLines;
    messages.push(current);
    current = null;
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const commentMatch = line.match(/^\s*<!--\s*(msg:[^>]+?)\s*-->\s*$/);
    if (commentMatch) {
      flush();
      pendingId = commentMatch[1].trim();
      continue;
    }
    if (/^###\s+/.test(line)) {
      if (current) flush();
      const meta = parseMessageHeading(line);
      current = {
        id: pendingId || `msg-${messages.length + 1}`,
        date: meta.date,
        sender: meta.sender,
        senderName: meta.senderName,
        senderEmail: meta.senderEmail,
        bodyLines: [],
      };
      pendingId = "";
      continue;
    }
    if (!current) {
      if (!line.trim()) continue;
      current = {
        id: pendingId || `msg-${messages.length + 1}`,
        date: "",
        sender: "",
        senderName: "",
        senderEmail: "",
        bodyLines: [line],
      };
      pendingId = "";
    } else {
      current.bodyLines.push(line);
    }
  }
  flush();
  return messages;
}

function splitQuotedReply(bodyText) {
  const text = String(bodyText || "").replace(/\r\n/g, "\n").trim();
  if (!text) return { fresh: "", quoted: "" };

  const lines = text.split("\n");
  let splitIdx = -1;

  for (let i = 0; i < lines.length; i++) {
    const trimmed = lines[i].trim();
    if (/^On\s+.+wrote:\s*$/i.test(trimmed)) {
      splitIdx = i;
      break;
    }
    if (
      i + 1 < lines.length &&
      /^On\s+.+/i.test(trimmed) &&
      /wrote:\s*$/i.test(lines[i + 1].trim()) &&
      trimmed.length < 180
    ) {
      splitIdx = i;
      break;
    }
    if (
      /^-{2,}\s*(Original Message|Forwarded message)\s*-{2,}$/i.test(trimmed) ||
      /^_{10,}$/.test(trimmed)
    ) {
      splitIdx = i;
      break;
    }
    if (/^From:\s+.+/i.test(trimmed)) {
      const lookahead = lines.slice(i + 1, i + 5).join("\n");
      if (/^(?:Sent|Date):\s+/im.test(lookahead) && /^(?:To|Subject):\s+/im.test(lookahead)) {
        splitIdx = i;
        break;
      }
    }
  }

  if (splitIdx === -1) {
    let lastNonEmpty = lines.length - 1;
    while (lastNonEmpty >= 0 && !lines[lastNonEmpty].trim()) lastNonEmpty--;
    if (lastNonEmpty >= 0 && /^>/.test(lines[lastNonEmpty].trim())) {
      let start = lastNonEmpty;
      while (start > 0) {
        const prev = lines[start - 1].trim();
        if (/^>/.test(prev) || prev === "") {
          start--;
        } else {
          break;
        }
      }
      while (start <= lastNonEmpty && !lines[start].trim()) start++;
      splitIdx = start;
    }
  }

  if (splitIdx === -1) {
    let runStart = -1;
    let runCount = 0;
    for (let i = 0; i < lines.length; i++) {
      if (/^>/.test(lines[i].trim())) {
        if (runStart === -1) runStart = i;
        runCount++;
        if (runCount >= 2) {
          splitIdx = runStart;
          break;
        }
      } else {
        runStart = -1;
        runCount = 0;
      }
    }
  }

  if (splitIdx === -1) {
    return { fresh: text, quoted: "" };
  }

  const fresh = lines.slice(0, splitIdx).join("\n").trim();
  const quoted = lines.slice(splitIdx).join("\n").trim();
  return { fresh, quoted };
}

function splitMarkdownTableRow(line) {
  let s = String(line || "").trim();
  if (!s || !s.includes("|") || s.startsWith("<!--")) return null;
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|")) s = s.slice(0, -1);
  return s.split("|").map((c) => c.trim());
}

function isSeparatorRow(cells) {
  return cells.length > 0 && cells.every((c) => /^:?-{3,}:?$/.test(c));
}

function isRulesHeaderRow(cells) {
  if (cells.length < 3) return false;
  return (
    cells[0].toLowerCase() === "field" &&
    cells[1].toLowerCase() === "pattern" &&
    cells[2].toLowerCase() === "effect"
  );
}

function parseRulesTable(markdown) {
  const lines = String(markdown || "").split(/\r?\n/);
  const rules = [];
  for (const line of lines) {
    const cells = splitMarkdownTableRow(line);
    if (!cells || cells.length < 3) continue;
    if (isSeparatorRow(cells) || isRulesHeaderRow(cells)) continue;
    const field = cells[0].toLowerCase();
    const pattern = cells[1].trim();
    const effect = cells[2].toLowerCase();
    const value = cells.length >= 4 ? cells[3].trim() : "";
    if (!VALID_RULE_FIELDS.has(field) || !VALID_RULE_EFFECTS.has(effect) || !pattern) {
      continue;
    }
    rules.push({ field, pattern, effect, value });
  }
  return rules;
}

function sanitizeTableCell(val) {
  return String(val || "").replace(/[\r\n|]+/g, " ").trim();
}

function formatRulesTable(existingMarkdown, rules) {
  const tableLines = [
    "| Field | Pattern | Effect | Value |",
    "| --- | --- | --- | --- |",
  ];
  for (const r of rules) {
    const field = sanitizeTableCell(r.field).toLowerCase();
    const pattern = sanitizeTableCell(r.pattern);
    const effect = sanitizeTableCell(r.effect).toLowerCase();
    const value = sanitizeTableCell(r.value);
    if (!VALID_RULE_FIELDS.has(field) || !VALID_RULE_EFFECTS.has(effect) || !pattern) {
      continue;
    }
    tableLines.push(`| ${field} | ${pattern} | ${effect} | ${value} |`);
  }

  const raw = String(existingMarkdown || "");
  if (!raw.trim()) {
    return `# Mail Rules\n\n${tableLines.join("\n")}\n`;
  }

  const lines = raw.split(/\r?\n/);
  let firstTableIdx = -1;
  let lastTableIdx = -1;

  for (let i = 0; i < lines.length; i++) {
    const cells = splitMarkdownTableRow(lines[i]);
    if (firstTableIdx === -1) {
      if (cells && isRulesHeaderRow(cells)) {
        firstTableIdx = i;
        lastTableIdx = i;
      }
    } else if (cells && cells.length >= 3) {
      lastTableIdx = i;
    } else if (lines[i].trim() !== "") {
      break;
    }
  }

  if (firstTableIdx !== -1) {
    const before = lines.slice(0, firstTableIdx);
    const after = lines.slice(lastTableIdx + 1);
    const merged = [...before, ...tableLines, ...after];
    return `${merged.join("\n").replace(/\n+$/, "")}\n`;
  }

  return `${raw.replace(/\n+$/, "")}\n\n${tableLines.join("\n")}\n`;
}

function shortenUrl(url) {
  const s = String(url || "");
  if (s.length <= 70) return s;
  try {
    const parsed = new URL(s);
    const pathPart = parsed.pathname && parsed.pathname !== "/" ? parsed.pathname : "";
    const shortPath = pathPart.length > 24 ? `${pathPart.slice(0, 21)}...` : pathPart;
    return `[${parsed.hostname}${shortPath || "/..."}]`;
  } catch (_) {
    return `${s.slice(0, 67)}...`;
  }
}

function tokenizeUrls(text) {
  const s = String(text || "");
  const regex = /https?:\/\/[^\s<>()[\]"']+/g;
  const tokens = [];
  let last = 0;
  let match;
  while ((match = regex.exec(s)) !== null) {
    let url = match[0];
    let trailing = "";
    while (/[.,;:!?]$/.test(url)) {
      trailing = url.slice(-1) + trailing;
      url = url.slice(0, -1);
    }
    if (match.index > last) {
      tokens.push({ type: "text", value: s.slice(last, match.index) });
    }
    tokens.push({ type: "url", href: url, label: shortenUrl(url) });
    if (trailing) {
      tokens.push({ type: "text", value: trailing });
    }
    last = match.index + match[0].length;
  }
  if (last < s.length) {
    tokens.push({ type: "text", value: s.slice(last) });
  }
  return tokens;
}

function formatCompactDate(isoStr, nowDate) {
  const raw = String(isoStr || "").trim();
  if (!raw) return "";
  const parsed = new Date(raw);
  if (Number.isNaN(parsed.getTime())) return raw.slice(0, 10);
  const now = nowDate instanceof Date ? nowDate : new Date();
  const sameDay =
    parsed.getFullYear() === now.getFullYear() &&
    parsed.getMonth() === now.getMonth() &&
    parsed.getDate() === now.getDate();
  if (sameDay && /T\d{2}:\d{2}/.test(raw)) {
    return parsed.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  }
  const sameYear = parsed.getFullYear() === now.getFullYear();
  return parsed.toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    ...(sameYear ? {} : { year: "2-digit" }),
  });
}

function formatFullDate(isoStr) {
  const raw = String(isoStr || "").trim();
  if (!raw) return "";
  const parsed = new Date(raw);
  if (Number.isNaN(parsed.getTime())) return raw;
  if (!/T\d{2}:\d{2}/.test(raw)) {
    return parsed.toLocaleDateString(undefined, {
      weekday: "short",
      month: "short",
      day: "numeric",
      year: "numeric",
    });
  }
  return parsed.toLocaleString(undefined, {
    weekday: "short",
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

function dateSortValue(isoStr) {
  const raw = String(isoStr || "").trim();
  if (!raw) return -Infinity;
  const ts = Date.parse(raw);
  return Number.isNaN(ts) ? -Infinity : ts;
}

function isExecutableFile(filePath) {
  try {
    fs.accessSync(filePath, fs.constants.X_OK);
    return fs.statSync(filePath).isFile();
  } catch (_) {
    return false;
  }
}

function resolvePmailBin() {
  const binNames = process.platform === "win32" ? ["pmail.exe", "pmail"] : ["pmail"];
  const pathDirs = (process.env.PATH || "").split(path.delimiter).filter(Boolean);
  for (const dir of pathDirs) {
    for (const name of binNames) {
      const candidate = path.join(dir, name);
      if (isExecutableFile(candidate)) return candidate;
    }
  }
  const localBin = path.join(os.homedir(), ".local", "bin");
  for (const name of binNames) {
    const candidate = path.join(localBin, name);
    if (isExecutableFile(candidate)) return candidate;
  }
  return null;
}

function runPmailCli(subcommandArgs, vaultPath) {
  return new Promise((resolve, reject) => {
    const bin = resolvePmailBin();
    if (!bin) {
      reject(
        new Error(
          "Could not find `pmail` binary on PATH or in ~/.local/bin/pmail. Install pMail CLI first."
        )
      );
      return;
    }
    const localBin = path.join(os.homedir(), ".local", "bin");
    const envPath = process.env.PATH || "";
    const augmentedPath = envPath.includes(localBin)
      ? envPath
      : [localBin, envPath].filter(Boolean).join(path.delimiter);

    execFile(
      bin,
      [...subcommandArgs, "--vault", vaultPath],
      {
        cwd: vaultPath,
        timeout: 120000,
        maxBuffer: 4 * 1024 * 1024,
        env: { ...process.env, PATH: augmentedPath },
      },
      (err, stdout, stderr) => {
        const output = [stdout, stderr].filter(Boolean).join("\n").trim();
        if (err) {
          reject(new Error(output || err.message));
          return;
        }
        resolve(output || `pmail ${subcommandArgs[0]} completed.`);
      }
    );
  });
}

function appendTextWithLinks(container, text) {
  const lines = String(text || "").split("\n");
  lines.forEach((line, idx) => {
    const tokens = tokenizeUrls(line);
    for (const tok of tokens) {
      if (tok.type === "url") {
        const a = document.createElement("a");
        a.className = "pmail-msg-link";
        a.href = tok.href;
        a.textContent = tok.label;
        a.title = tok.href;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        container.appendChild(a);
      } else {
        container.appendChild(document.createTextNode(tok.value));
      }
    }
    if (idx < lines.length - 1) {
      container.appendChild(document.createElement("br"));
    }
  });
}

function makeIconButton(parent, opts) {
  const btn = parent.createEl("button", {
    cls: opts.cls || "pmail-btn",
    type: opts.type || "button",
  });
  if (opts.icon && typeof setIcon === "function") {
    const iconSpan = btn.createSpan({ cls: "pmail-btn-ico" });
    setIcon(iconSpan, opts.icon);
  }
  if (opts.text) {
    btn.createSpan({ text: opts.text });
  }
  if (opts.title) btn.title = opts.title;
  return btn;
}

class PMailInboxView extends ItemView {
  constructor(leaf, plugin) {
    super(leaf);
    this.plugin = plugin;
    this.activeTab = "queue";
    this.searchQuery = "";
    this.threads = [];
    this.visibleOrder = [];
    this.selectedPath = null;
    this.projects = [];
    this.projectPaths = new Map();
    this.rules = [];
    this.busyAction = null;
    this.refreshTimer = null;
    this.rootEl = null;
    this.tabsEl = null;
    this.searchInputEl = null;
    this.actionsEl = null;
    this.bodyEl = null;
    this.listEl = null;
    this.detailEl = null;
    this.rulesEl = null;
    this.datalistEl = null;
  }

  getViewType() {
    return VIEW_TYPE;
  }

  getDisplayText() {
    return "pMail Inbox";
  }

  getIcon() {
    return "mail";
  }

  async onOpen() {
    this.contentEl.empty();
    this.contentEl.addClass("pmail-view-container");
    this.contentEl.tabIndex = -1;

    this.buildShell();
    this.bindEvents();
    await this.reloadData();
  }

  async onClose() {
    if (this.refreshTimer) {
      clearTimeout(this.refreshTimer);
      this.refreshTimer = null;
    }
  }

  buildShell() {
    this.rootEl = this.contentEl.createDiv({ cls: "pmail-inbox" });

    const topBar = this.rootEl.createDiv({ cls: "pmail-topbar" });
    this.tabsEl = topBar.createDiv({ cls: "pmail-tabs" });

    const searchWrap = topBar.createDiv({ cls: "pmail-search-wrap" });
    this.searchInputEl = searchWrap.createEl("input", {
      cls: "pmail-search-input",
      type: "search",
      placeholder: "Search threads… (/)",
    });
    this.searchInputEl.addEventListener("input", () => {
      this.searchQuery = this.searchInputEl.value;
      this.renderBody();
    });
    this.searchInputEl.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (this.searchInputEl.value) {
          this.searchInputEl.value = "";
          this.searchQuery = "";
          this.renderBody();
        }
        this.searchInputEl.blur();
        this.contentEl.focus();
      }
    });

    this.actionsEl = topBar.createDiv({ cls: "pmail-topbar-actions" });

    this.bodyEl = this.rootEl.createDiv({ cls: "pmail-body" });
    this.listEl = this.bodyEl.createDiv({ cls: "pmail-list-pane" });
    this.detailEl = this.bodyEl.createDiv({ cls: "pmail-detail-pane" });
    this.rulesEl = this.rootEl.createDiv({ cls: "pmail-rules-pane is-hidden" });

    this.datalistEl = this.rootEl.createEl("datalist");
    this.datalistEl.id = "pmail-projects-datalist";
  }

  bindEvents() {
    const isRelevantPath = (p) => {
      if (!p) return false;
      return (
        p.startsWith("mail/") ||
        p === MAIL_RULES_PATH ||
        p.startsWith("projects/") ||
        p.startsWith("_ref/buildtrack/")
      );
    };

    this.registerEvent(
      this.app.vault.on("create", (file) => {
        if (isRelevantPath(file.path)) this.scheduleRefresh();
      })
    );
    this.registerEvent(
      this.app.vault.on("modify", (file) => {
        if (isRelevantPath(file.path)) this.scheduleRefresh();
      })
    );
    this.registerEvent(
      this.app.vault.on("delete", (file) => {
        if (isRelevantPath(file.path)) this.scheduleRefresh();
      })
    );
    this.registerEvent(
      this.app.vault.on("rename", (file, oldPath) => {
        if (isRelevantPath(file.path) || isRelevantPath(oldPath)) this.scheduleRefresh();
      })
    );
    this.registerEvent(
      this.app.metadataCache.on("changed", (file) => {
        if (isRelevantPath(file.path)) this.scheduleRefresh();
      })
    );

    this.registerDomEvent(window, "keydown", (e) => this.handleKeydown(e));
  }

  scheduleRefresh() {
    if (this.refreshTimer) clearTimeout(this.refreshTimer);
    this.refreshTimer = setTimeout(() => {
      this.refreshTimer = null;
      this.reloadData();
    }, 200);
  }

  getVaultBasePath() {
    if (this.app.vault.adapter && typeof this.app.vault.adapter.getBasePath === "function") {
      return this.app.vault.adapter.getBasePath();
    }
    return "";
  }

  async reloadData() {
    const allMd = this.app.vault.getMarkdownFiles();
    const mailFiles = allMd.filter(
      (f) => f.path.startsWith("mail/") && f.basename !== "_index" && !f.basename.startsWith("_")
    );

    const projectSet = new Set();
    const projectMap = new Map();
    for (const f of allMd) {
      if (f.basename === "_index" || f.basename.startsWith("_")) continue;
      if (
        f.path.startsWith("projects/") ||
        f.path.startsWith("_ref/buildtrack/projects/") ||
        f.path.startsWith("_ref/buildtrack/jobs/")
      ) {
        projectSet.add(f.basename);
        if (!projectMap.has(f.basename.toLowerCase())) {
          projectMap.set(f.basename.toLowerCase(), f.path);
        }
      }
    }
    this.projects = Array.from(projectSet).sort((a, b) => a.localeCompare(b));
    this.projectPaths = projectMap;
    this.renderDatalist();

    const loaded = await Promise.all(
      mailFiles.map(async (file) => {
        const content = await this.app.vault.cachedRead(file);
        const cachedFm = this.app.metadataCache.getFileCache(file)?.frontmatter;
        const fm = cachedFm
          ? { ...parseFrontmatterFallback(content), ...cachedFm }
          : parseFrontmatterFallback(content);
        const proposals = parseProposals(content);
        const messages = parseThreadMessages(content);
        return {
          file,
          path: file.path,
          fm,
          content,
          proposals,
          messages,
          messageCount:
            typeof fm.message_count === "number" && fm.message_count > 0
              ? fm.message_count
              : messages.length,
        };
      })
    );

    loaded.sort((a, b) => {
      const diff = dateSortValue(b.fm.last_date) - dateSortValue(a.fm.last_date);
      if (diff !== 0) return diff;
      return String(b.fm.last_date || "").localeCompare(String(a.fm.last_date || "")) || a.path.localeCompare(b.path);
    });
    this.threads = loaded;

    const rulesFile = this.app.vault.getAbstractFileByPath(MAIL_RULES_PATH);
    if (rulesFile instanceof TFile) {
      const rulesContent = await this.app.vault.cachedRead(rulesFile);
      this.rules = parseRulesTable(rulesContent);
    } else {
      this.rules = [];
    }

    this.renderAll();
  }

  renderDatalist() {
    if (!this.datalistEl) return;
    this.datalistEl.empty();
    for (const name of this.projects) {
      const opt = document.createElement("option");
      opt.value = name;
      this.datalistEl.appendChild(opt);
    }
  }

  getThreadsForTab(tabId) {
    switch (tabId) {
      case "queue":
        return this.threads.filter((t) => t.fm.status === "review" || t.fm.status === "new" || !t.fm.status);
      case "review":
        return this.threads.filter((t) => t.fm.status === "review");
      case "new":
        return this.threads.filter((t) => t.fm.status === "new" || !t.fm.status);
      case "waiting":
        return this.threads.filter((t) => t.fm.waiting_on === "us" || t.fm.waiting_on === "party");
      case "muted":
        return this.threads.filter((t) => t.fm.status === "muted" || t.fm.status === "mute");
      case "all":
      default:
        return this.threads;
    }
  }

  filterBySearch(threads) {
    const q = this.searchQuery.trim().toLowerCase();
    if (!q) return threads;
    return threads.filter((t) => {
      const fm = t.fm;
      const haystack = [
        fm.subject,
        fm.from_name,
        fm.from_email,
        fm.summary,
        fm.project,
        fm.job,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return haystack.includes(q);
    });
  }

  renderAll() {
    this.renderTopBar();
    this.renderBody();
  }

  renderTopBar() {
    this.tabsEl.empty();
    for (const tab of TABS) {
      const count =
        tab.id === "rules" ? this.rules.length : this.getThreadsForTab(tab.id).length;
      const btn = this.tabsEl.createEl("button", {
        cls: `pmail-tab${this.activeTab === tab.id ? " is-active" : ""}`,
        type: "button",
      });
      btn.createSpan({ cls: "pmail-tab-label", text: tab.label });
      btn.createSpan({ cls: "pmail-tab-badge", text: String(count) });
      btn.addEventListener("click", () => {
        this.activeTab = tab.id;
        this.renderAll();
      });
    }

    this.actionsEl.empty();

    const syncBtn = makeIconButton(this.actionsEl, {
      cls: "pmail-btn pmail-btn-subtle",
      icon: "refresh-cw",
      text: this.busyAction === "sync" ? "Syncing…" : "Sync",
    });
    syncBtn.disabled = Boolean(this.busyAction);
    syncBtn.addEventListener("click", () => this.runCliAction("sync"));

    const applyBtn = makeIconButton(this.actionsEl, {
      cls: "pmail-btn pmail-btn-subtle",
      icon: "check-circle",
      text: this.busyAction === "apply" ? "Applying…" : "Apply",
    });
    applyBtn.disabled = Boolean(this.busyAction);
    applyBtn.addEventListener("click", () => this.runCliAction("apply"));

    const refreshBtn = makeIconButton(this.actionsEl, {
      cls: "pmail-btn pmail-btn-subtle",
      icon: "rotate-cw",
      text: "Refresh",
    });
    refreshBtn.addEventListener("click", () => this.reloadData());
  }

  renderBody() {
    if (this.activeTab === "rules") {
      this.bodyEl.addClass("is-hidden");
      this.rulesEl.removeClass("is-hidden");
      this.renderRulesTab();
      return;
    }
    this.rulesEl.addClass("is-hidden");
    this.bodyEl.removeClass("is-hidden");
    this.renderThreadList();
    this.renderDetailPane();
  }

  renderThreadList() {
    this.listEl.empty();
    const filtered = this.filterBySearch(this.getThreadsForTab(this.activeTab));
    const grouped = this.activeTab === "queue" || this.activeTab === "review";
    this.visibleOrder = [];

    if (!filtered.length) {
      this.listEl.createDiv({
        cls: "pmail-empty-list",
        text: this.searchQuery.trim()
          ? "No threads match your search."
          : "No threads in this view.",
      });
      return;
    }

    if (grouped) {
      for (const bucket of BUCKET_ORDER) {
        const items = filtered.filter((t) => {
          const b = String(t.fm.bucket || "").toLowerCase();
          return bucket === "" ? !BUCKET_ORDER.slice(0, 4).includes(b) : b === bucket;
        });
        if (!items.length) continue;

        const groupHeader = this.listEl.createDiv({ cls: "pmail-group-header" });
        groupHeader.createSpan({
          cls: "pmail-group-title",
          text: BUCKET_LABELS[bucket] || "Untriaged",
        });
        groupHeader.createSpan({
          cls: "pmail-group-count",
          text: String(items.length),
        });

        for (const thread of items) {
          this.visibleOrder.push(thread.path);
          this.renderThreadRow(thread);
        }
      }
    } else {
      for (const thread of filtered) {
        this.visibleOrder.push(thread.path);
        this.renderThreadRow(thread);
      }
    }
  }

  renderThreadRow(thread) {
    const fm = thread.fm;
    const selected = this.selectedPath === thread.path;
    const row = this.listEl.createDiv({
      cls: `pmail-thread-row${selected ? " is-selected" : ""}`,
    });
    row.dataset.path = thread.path;

    const line1 = row.createDiv({ cls: "pmail-row-top" });
    line1.createSpan({
      cls: "pmail-row-sender",
      text: fm.from_name || fm.from_email || "(unknown sender)",
    });
    line1.createSpan({
      cls: "pmail-row-date",
      text: formatCompactDate(fm.last_date),
    });

    const line2 = row.createDiv({ cls: "pmail-row-mid" });
    line2.createSpan({
      cls: "pmail-row-subject",
      text: fm.subject || "(no subject)",
    });

    const bucketVal = String(fm.bucket || "").toLowerCase();
    const pillKey = bucketVal || (fm.status === "new" || !fm.status ? "new" : "");
    if (pillKey) {
      line2.createSpan({
        cls: `pmail-pill pmail-pill-${pillKey}`,
        text: pillKey,
      });
    }

    const summary = String(fm.summary || "").trim();
    const projectName = stripWikilink(fm.project || fm.job);
    const waiting =
      fm.waiting_on === "us" || fm.waiting_on === "party" ? fm.waiting_on : "";

    if (summary || projectName || waiting) {
      const line3 = row.createDiv({ cls: "pmail-row-bottom" });
      if (summary) {
        line3.createSpan({ cls: "pmail-row-summary", text: summary });
      }
      if (projectName || waiting) {
        const metaChips = line3.createDiv({ cls: "pmail-row-chips" });
        if (projectName) {
          metaChips.createSpan({ cls: "pmail-chip pmail-chip-project", text: projectName });
        }
        if (waiting) {
          metaChips.createSpan({
            cls: `pmail-chip pmail-chip-waiting-${waiting}`,
            text: waiting === "us" ? "waiting: us" : "waiting: party",
          });
        }
      }
    }

    row.addEventListener("click", () => {
      this.selectedPath = thread.path;
      this.renderThreadList();
      this.renderDetailPane();
    });
  }

  getSelectedThread() {
    if (!this.selectedPath) return null;
    return this.threads.find((t) => t.path === this.selectedPath) || null;
  }

  computeNextSelectionPath(currentPath) {
    const idx = this.visibleOrder.indexOf(currentPath);
    if (idx === -1) return this.visibleOrder[0] || null;
    if (idx + 1 < this.visibleOrder.length) return this.visibleOrder[idx + 1];
    if (idx - 1 >= 0) return this.visibleOrder[idx - 1];
    return null;
  }

  renderDetailPane() {
    this.detailEl.empty();
    const thread = this.getSelectedThread();
    if (!thread) {
      const empty = this.detailEl.createDiv({ cls: "pmail-empty-detail" });
      empty.createDiv({
        cls: "pmail-empty-detail-title",
        text: "Select a thread or press j / k",
      });
      empty.createDiv({
        cls: "pmail-empty-detail-hint",
        text: "Shortcuts: a approve & apply · e triaged · m mute sender · o open in Gmail · / search",
      });
      return;
    }

    const fm = thread.fm;

    const sticky = this.detailEl.createDiv({ cls: "pmail-detail-header" });
    sticky.createEl("h2", {
      cls: "pmail-detail-subject",
      text: fm.subject || "(no subject)",
    });

    const senderStr = fm.from_name && fm.from_email
      ? `${fm.from_name} <${fm.from_email}>`
      : fm.from_name || fm.from_email || "(unknown sender)";

    const subline = sticky.createDiv({ cls: "pmail-detail-meta" });
    subline.createSpan({ cls: "pmail-detail-sender", text: senderStr });
    if (fm.last_date) {
      subline.createSpan({ cls: "pmail-detail-sep", text: "·" });
      subline.createSpan({ cls: "pmail-detail-date", text: formatFullDate(fm.last_date) });
    }
    subline.createSpan({ cls: "pmail-detail-sep", text: "·" });
    subline.createSpan({
      cls: "pmail-detail-count",
      text: `${thread.messageCount} ${thread.messageCount === 1 ? "message" : "messages"}`,
    });

    const actionBar = sticky.createDiv({ cls: "pmail-action-bar" });

    const approveBtn = actionBar.createEl("button", {
      cls: "pmail-btn pmail-btn-primary",
      type: "button",
      text: "Approve & Apply",
    });
    approveBtn.title = "Approve proposals & apply (a)";
    approveBtn.addEventListener("click", () => this.actionApproveAndApply(thread));

    const triagedBtn = actionBar.createEl("button", {
      cls: "pmail-btn",
      type: "button",
      text: "Triaged",
    });
    triagedBtn.title = "Mark as triaged (e)";
    triagedBtn.addEventListener("click", () => this.actionMarkTriaged(thread));

    const muteBtn = actionBar.createEl("button", {
      cls: "pmail-btn pmail-btn-danger",
      type: "button",
      text: "Mute Sender",
    });
    muteBtn.title = "Mute sender & apply rule (m)";
    muteBtn.addEventListener("click", () => this.actionMuteSender(thread));

    const muteDomainBtn = actionBar.createEl("button", {
      cls: "pmail-btn pmail-btn-danger-subtle",
      type: "button",
      text: "Mute Domain",
    });
    const domain = extractDomain(fm.from_email);
    muteDomainBtn.disabled = !domain;
    muteDomainBtn.title = domain ? `Add domain mute rule for ${domain}` : "No sender domain";
    muteDomainBtn.addEventListener("click", () => this.actionMuteDomain(thread));

    const spacer = actionBar.createDiv({ cls: "pmail-action-spacer" });
    void spacer;

    const gmailBtn = makeIconButton(actionBar, {
      cls: "pmail-btn pmail-btn-subtle",
      icon: "external-link",
      text: "Open in Gmail",
      title: "Open in Gmail (o)",
    });
    gmailBtn.disabled = !fm.gmail_url;
    gmailBtn.addEventListener("click", () => this.actionOpenGmail(thread));

    const openNoteBtn = makeIconButton(actionBar, {
      cls: "pmail-btn pmail-btn-subtle",
      icon: "file-text",
      text: "Open Note",
    });
    openNoteBtn.addEventListener("click", () => this.actionOpenNote(thread));

    const scrollBody = this.detailEl.createDiv({ cls: "pmail-detail-scroll" });
    this.renderQuickMetadataBar(scrollBody, thread);
    this.renderProposalCard(scrollBody, thread);
    this.renderMessages(scrollBody, thread);
  }

  renderQuickMetadataBar(container, thread) {
    const fm = thread.fm;
    const bar = container.createDiv({ cls: "pmail-meta-bar" });

    const bucketField = bar.createDiv({ cls: "pmail-meta-field" });
    bucketField.createEl("label", { cls: "pmail-meta-label", text: "Bucket" });
    const bucketSel = bucketField.createEl("select", { cls: "pmail-select" });
    for (const [val, label] of [
      ["", "—"],
      ["decision", "Decision"],
      ["action", "Action"],
      ["fyi", "FYI"],
      ["unmatched", "Unmatched"],
    ]) {
      const opt = bucketSel.createEl("option", { value: val, text: label });
      if (String(fm.bucket || "") === val) opt.selected = true;
    }
    bucketSel.addEventListener("change", async () => {
      await this.updateFrontmatter(thread.file, (front) => {
        front.bucket = bucketSel.value;
      });
    });

    const waitField = bar.createDiv({ cls: "pmail-meta-field" });
    waitField.createEl("label", { cls: "pmail-meta-label", text: "Waiting On" });
    const waitSel = waitField.createEl("select", { cls: "pmail-select" });
    for (const [val, label] of [
      ["", "—"],
      ["us", "Us"],
      ["party", "Party"],
      ["none", "None"],
    ]) {
      const opt = waitSel.createEl("option", { value: val, text: label });
      if (String(fm.waiting_on || "") === val) opt.selected = true;
    }
    waitSel.addEventListener("change", async () => {
      await this.updateFrontmatter(thread.file, (front) => {
        front.waiting_on = waitSel.value;
      });
    });

    const projField = bar.createDiv({ cls: "pmail-meta-field pmail-meta-field-grow" });
    projField.createEl("label", { cls: "pmail-meta-label", text: "Project" });
    const projRow = projField.createDiv({ cls: "pmail-project-input-row" });
    const projInput = projRow.createEl("input", {
      cls: "pmail-input",
      type: "text",
      placeholder: "Link project or job…",
      value: stripWikilink(fm.project),
    });
    projInput.setAttribute("list", "pmail-projects-datalist");

    const saveProject = async () => {
      const nextVal = toWikilink(projInput.value);
      if (nextVal === String(fm.project || "")) return;
      await this.updateFrontmatter(thread.file, (front) => {
        front.project = nextVal;
      });
    };
    projInput.addEventListener("change", saveProject);
    projInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        projInput.blur();
      }
    });

    const jumpBtn = projRow.createEl("button", {
      cls: "pmail-btn pmail-btn-icon",
      type: "button",
      text: "↗",
    });
    const syncJumpBtn = () => {
      const name = stripWikilink(projInput.value);
      jumpBtn.disabled = !name;
      jumpBtn.title = name ? `Open ${name}` : "No linked project";
    };
    syncJumpBtn();
    projInput.addEventListener("input", syncJumpBtn);
    jumpBtn.addEventListener("click", () => {
      const name = stripWikilink(projInput.value || fm.project);
      if (name) this.openLinkedNote(name, thread.path);
    });
  }

  renderProposalCard(container, thread) {
    const summary = String(thread.fm.summary || "").trim();
    const proposals = thread.proposals || [];
    if (!summary && !proposals.length) return;

    const card = container.createDiv({ cls: "pmail-proposal-card" });
    const header = card.createDiv({ cls: "pmail-proposal-header" });
    header.createSpan({ cls: "pmail-proposal-title", text: "Agent Proposal" });
    if (proposals.length) {
      const checkedCount = proposals.filter((p) => p.checked).length;
      header.createSpan({
        cls: "pmail-proposal-count",
        text: `${checkedCount}/${proposals.length} selected`,
      });
    }

    if (summary) {
      card.createDiv({ cls: "pmail-proposal-summary", text: summary });
    }

    if (proposals.length) {
      const list = card.createDiv({ cls: "pmail-proposal-list" });
      for (const prop of proposals) {
        const row = list.createEl("label", { cls: "pmail-proposal-row" });
        const cb = row.createEl("input", {
          cls: "pmail-proposal-checkbox",
          type: "checkbox",
        });
        cb.checked = prop.checked;
        cb.addEventListener("change", async () => {
          const desired = cb.checked;
          if (typeof this.app.vault.process === "function") {
            await this.app.vault.process(thread.file, (data) =>
              toggleProposalLine(data, prop.lineIndex, desired)
            );
          } else {
            const cur = await this.app.vault.read(thread.file);
            await this.app.vault.modify(
              thread.file,
              toggleProposalLine(cur, prop.lineIndex, desired)
            );
          }
          await this.reloadData();
        });

        row.createSpan({
          cls: `pmail-kind-badge pmail-kind-${prop.kind}`,
          text: prop.kind,
        });

        const targetName = stripWikilink(prop.target);
        if (targetName) {
          const chip = row.createEl("button", {
            cls: "pmail-target-chip",
            type: "button",
            text: targetName,
          });
          chip.title = `Open ${targetName}`;
          chip.addEventListener("click", (e) => {
            e.preventDefault();
            e.stopPropagation();
            this.openLinkedNote(targetName, thread.path);
          });
        }

        row.createSpan({ cls: "pmail-proposal-text", text: prop.text });
      }
    }
  }

  renderMessages(container, thread) {
    const wrap = container.createDiv({ cls: "pmail-messages" });
    const messages = thread.messages || [];
    if (!messages.length) {
      wrap.createDiv({
        cls: "pmail-empty-messages",
        text: "No messages found under ## Thread.",
      });
      return;
    }

    for (const msg of messages) {
      const card = wrap.createDiv({ cls: "pmail-message-card" });
      const head = card.createDiv({ cls: "pmail-message-head" });
      const fromWrap = head.createDiv({ cls: "pmail-message-from" });
      fromWrap.createSpan({
        cls: "pmail-message-sender-name",
        text: msg.senderName || msg.senderEmail || msg.sender || "(unknown)",
      });
      if (msg.senderName && msg.senderEmail) {
        fromWrap.createSpan({
          cls: "pmail-message-sender-email",
          text: `<${msg.senderEmail}>`,
        });
      }
      if (msg.date) {
        head.createSpan({
          cls: "pmail-message-date",
          text: formatFullDate(msg.date),
        });
      }

      const bodyEl = card.createDiv({ cls: "pmail-message-body" });
      const { fresh, quoted } = splitQuotedReply(msg.body);

      if (fresh) {
        const freshDiv = bodyEl.createDiv({ cls: "pmail-message-fresh" });
        appendTextWithLinks(freshDiv, fresh);
      } else if (!quoted) {
        bodyEl.createDiv({ cls: "pmail-message-empty", text: "(empty message)" });
      }

      if (quoted) {
        const details = bodyEl.createEl("details", { cls: "pmail-quoted" });
        details.createEl("summary", { text: "Show quoted text" });
        const qBody = details.createDiv({ cls: "pmail-quoted-body" });
        appendTextWithLinks(qBody, quoted);
      }
    }
  }

  renderRulesTab() {
    this.rulesEl.empty();
    const wrap = this.rulesEl.createDiv({ cls: "pmail-rules-wrap" });
    const header = wrap.createDiv({ cls: "pmail-rules-header" });
    header.createEl("h2", { text: "Mail Rules" });
    header.createDiv({
      cls: "pmail-rules-subtitle",
      text: "Deterministic mute, keep, and project routing rules stored in _shared/mail-rules.md.",
    });

    const form = wrap.createEl("form", { cls: "pmail-rule-form" });
    const fieldSel = form.createEl("select", { cls: "pmail-select" });
    for (const f of ["from", "domain", "subject"]) {
      fieldSel.createEl("option", { value: f, text: f });
    }

    const patternInput = form.createEl("input", {
      cls: "pmail-input pmail-rule-pattern",
      type: "text",
      placeholder: "Pattern (e.g. noreply@*, example.com, *Digest*)",
    });

    const effectSel = form.createEl("select", { cls: "pmail-select" });
    for (const ef of ["mute", "keep", "project"]) {
      effectSel.createEl("option", { value: ef, text: ef });
    }

    const valueInput = form.createEl("input", {
      cls: "pmail-input pmail-rule-value",
      type: "text",
      placeholder: "Value (for project effect, e.g. [[Project]])",
    });
    valueInput.setAttribute("list", "pmail-projects-datalist");

    const syncValueState = () => {
      valueInput.disabled = effectSel.value !== "project";
      if (valueInput.disabled) valueInput.value = "";
    };
    syncValueState();
    effectSel.addEventListener("change", syncValueState);

    form.createEl("button", {
      cls: "pmail-btn pmail-btn-primary",
      type: "submit",
      text: "Add",
    });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const field = fieldSel.value;
      const pattern = patternInput.value.trim();
      const effect = effectSel.value;
      const value = effect === "project" ? toWikilink(valueInput.value) : "";
      if (!pattern) {
        new Notice("Enter a rule pattern first.");
        return;
      }
      if (effect === "project" && !value) {
        new Notice("Enter a project value for project routing rules.");
        return;
      }
      const exists = this.rules.some(
        (r) =>
          r.field === field &&
          r.effect === effect &&
          r.pattern.toLowerCase() === pattern.toLowerCase()
      );
      if (exists) {
        new Notice("That rule already exists.");
        return;
      }
      const nextRules = [...this.rules, { field, pattern, effect, value }];
      await this.saveRules(nextRules);
      patternInput.value = "";
      valueInput.value = "";
      new Notice(`Added ${effect} rule for ${field}: ${pattern}`);
    });

    if (!this.rules.length) {
      wrap.createDiv({
        cls: "pmail-empty-list",
        text: "No rules configured in _shared/mail-rules.md yet.",
      });
      return;
    }

    const table = wrap.createDiv({ cls: "pmail-rules-list" });
    this.rules.forEach((rule, idx) => {
      const row = table.createDiv({ cls: "pmail-rule-row" });
      row.createSpan({ cls: "pmail-chip pmail-rule-field", text: rule.field });
      row.createEl("code", { cls: "pmail-rule-pattern-text", text: rule.pattern });
      row.createSpan({
        cls: `pmail-pill pmail-rule-effect-${rule.effect}`,
        text: rule.effect,
      });
      row.createSpan({
        cls: "pmail-rule-value-text",
        text: rule.value || "",
      });
      const removeBtn = row.createEl("button", {
        cls: "pmail-btn pmail-btn-danger-subtle pmail-btn-sm",
        type: "button",
        text: "Remove",
      });
      removeBtn.addEventListener("click", async () => {
        const nextRules = this.rules.filter((_, i) => i !== idx);
        await this.saveRules(nextRules);
        new Notice(`Removed ${rule.effect} rule for ${rule.pattern}`);
      });
    });
  }

  async saveRules(nextRules) {
    const existingFile = this.app.vault.getAbstractFileByPath(MAIL_RULES_PATH);
    if (existingFile instanceof TFile) {
      const cur = await this.app.vault.read(existingFile);
      const updated = formatRulesTable(cur, nextRules);
      await this.app.vault.modify(existingFile, updated);
    } else {
      const dir = path.posix.dirname(MAIL_RULES_PATH);
      if (dir && !this.app.vault.getAbstractFileByPath(dir)) {
        await this.app.vault.createFolder(dir);
      }
      await this.app.vault.create(MAIL_RULES_PATH, formatRulesTable("", nextRules));
    }
    await this.reloadData();
  }

  async updateFrontmatter(file, mutator) {
    await this.app.fileManager.processFrontMatter(file, mutator);
  }

  async openLinkedNote(name, sourcePath) {
    const matchedPath = this.projectPaths.get(name.toLowerCase());
    if (matchedPath) {
      const file = this.app.vault.getAbstractFileByPath(matchedPath);
      if (file instanceof TFile) {
        await this.app.workspace.getLeaf("split").openFile(file);
        return;
      }
    }
    await this.app.workspace.openLinkText(name, sourcePath, "split");
  }

  async runCliAction(kind) {
    if (this.busyAction) return;
    const vaultPath = this.getVaultBasePath();
    if (!vaultPath) {
      new Notice("Unable to determine vault path on disk.");
      return;
    }
    this.busyAction = kind;
    this.renderTopBar();
    try {
      const out = await runPmailCli([kind], vaultPath);
      new Notice(out, 6000);
      await this.reloadData();
    } catch (err) {
      new Notice(`pMail ${kind} failed: ${err.message}`, 8000);
    } finally {
      this.busyAction = null;
      this.renderTopBar();
    }
  }

  async actionApproveAndApply(thread) {
    const nextPath = this.computeNextSelectionPath(thread.path);
    await this.updateFrontmatter(thread.file, (fm) => {
      fm.status = "approve";
    });
    this.selectedPath = nextPath;
    await this.runCliAction("apply");
  }

  async actionMarkTriaged(thread) {
    const nextPath = this.computeNextSelectionPath(thread.path);
    await this.updateFrontmatter(thread.file, (fm) => {
      fm.status = "triaged";
    });
    this.selectedPath = nextPath;
    new Notice("Marked thread as triaged.");
    await this.reloadData();
  }

  async actionMuteSender(thread) {
    const nextPath = this.computeNextSelectionPath(thread.path);
    await this.updateFrontmatter(thread.file, (fm) => {
      fm.status = "mute";
    });
    this.selectedPath = nextPath;
    await this.runCliAction("apply");
  }

  async actionMuteDomain(thread) {
    const domain = extractDomain(thread.fm.from_email);
    if (!domain) {
      new Notice("No sender domain available to mute.");
      return;
    }
    const nextPath = this.computeNextSelectionPath(thread.path);
    const exists = this.rules.some(
      (r) =>
        r.field === "domain" &&
        r.effect === "mute" &&
        r.pattern.toLowerCase() === domain.toLowerCase()
    );
    if (!exists) {
      await this.saveRules([
        ...this.rules,
        { field: "domain", pattern: domain, effect: "mute", value: "" },
      ]);
    }
    await this.updateFrontmatter(thread.file, (fm) => {
      fm.status = "muted";
    });
    this.selectedPath = nextPath;
    new Notice(`Muted domain: ${domain}`);
    await this.reloadData();
  }

  actionOpenGmail(thread) {
    const url = String(thread.fm.gmail_url || "").trim();
    if (!/^https?:\/\//i.test(url)) {
      new Notice("No Gmail URL recorded for this thread.");
      return;
    }
    window.open(url, "_blank", "noopener,noreferrer");
  }

  async actionOpenNote(thread) {
    await this.app.workspace.getLeaf("split").openFile(thread.file);
  }

  moveSelection(delta) {
    if (!this.visibleOrder.length) return;
    const idx = this.visibleOrder.indexOf(this.selectedPath);
    let nextIdx;
    if (idx === -1) {
      nextIdx = delta > 0 ? 0 : this.visibleOrder.length - 1;
    } else {
      nextIdx = Math.max(0, Math.min(this.visibleOrder.length - 1, idx + delta));
    }
    this.selectedPath = this.visibleOrder[nextIdx];
    this.renderThreadList();
    this.renderDetailPane();
    const activeRow = this.listEl.querySelector(".pmail-thread-row.is-selected");
    if (activeRow && typeof activeRow.scrollIntoView === "function") {
      activeRow.scrollIntoView({ block: "nearest" });
    }
  }

  handleKeydown(e) {
    if (this.app.workspace.getActiveViewOfType(PMailInboxView) !== this) return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;

    const target = e.target;
    if (
      target &&
      (target.tagName === "INPUT" ||
        target.tagName === "TEXTAREA" ||
        target.tagName === "SELECT" ||
        target.isContentEditable)
    ) {
      return;
    }

    if (e.key === "/") {
      e.preventDefault();
      if (this.searchInputEl) {
        this.searchInputEl.focus();
        this.searchInputEl.select();
      }
      return;
    }

    if (this.activeTab === "rules") return;

    if (e.key === "j" || e.key === "ArrowDown") {
      e.preventDefault();
      this.moveSelection(1);
      return;
    }
    if (e.key === "k" || e.key === "ArrowUp") {
      e.preventDefault();
      this.moveSelection(-1);
      return;
    }

    const thread = this.getSelectedThread();
    if (!thread) return;

    if (e.key === "e") {
      e.preventDefault();
      this.actionMarkTriaged(thread);
    } else if (e.key === "a") {
      e.preventDefault();
      this.actionApproveAndApply(thread);
    } else if (e.key === "m") {
      e.preventDefault();
      this.actionMuteSender(thread);
    } else if (e.key === "o") {
      e.preventDefault();
      this.actionOpenGmail(thread);
    }
  }
}

class PMailInboxPlugin extends Plugin {
  async onload() {
    this.registerView(VIEW_TYPE, (leaf) => new PMailInboxView(leaf, this));

    this.addRibbonIcon("mail", "Open pMail Inbox", () => {
      this.activateView();
    });

    this.addCommand({
      id: "open",
      name: "Open pMail Inbox",
      callback: () => this.activateView(),
    });

    this.addCommand({
      id: "sync",
      name: "Sync pMail now",
      callback: () => this.runGlobalCli("sync"),
    });

    this.addCommand({
      id: "apply",
      name: "Apply approved pMail actions",
      callback: () => this.runGlobalCli("apply"),
    });
  }

  async activateView() {
    const { workspace } = this.app;
    let leaf = workspace.getLeavesOfType(VIEW_TYPE)[0];
    if (!leaf) {
      leaf = workspace.getLeaf("tab");
      await leaf.setViewState({ type: VIEW_TYPE, active: true });
    }
    workspace.revealLeaf(leaf);
  }

  async runGlobalCli(kind) {
    const leaf = this.app.workspace.getLeavesOfType(VIEW_TYPE)[0];
    if (leaf && leaf.view instanceof PMailInboxView) {
      await leaf.view.runCliAction(kind);
      return;
    }
    const vaultPath =
      this.app.vault.adapter && typeof this.app.vault.adapter.getBasePath === "function"
        ? this.app.vault.adapter.getBasePath()
        : "";
    if (!vaultPath) {
      new Notice("Unable to determine vault path on disk.");
      return;
    }
    try {
      new Notice(`Running pmail ${kind}…`);
      const out = await runPmailCli([kind], vaultPath);
      new Notice(out, 6000);
    } catch (err) {
      new Notice(`pMail ${kind} failed: ${err.message}`, 8000);
    }
  }
}

module.exports = PMailInboxPlugin;
module.exports._helpers = {
  parseFrontmatterFallback,
  parseThreadMessages,
  splitQuotedReply,
  parseProposals,
  toggleProposalLine,
  parseRulesTable,
  formatRulesTable,
  tokenizeUrls,
  shortenUrl,
  formatCompactDate,
  stripWikilink,
  toWikilink,
  extractDomain,
};
