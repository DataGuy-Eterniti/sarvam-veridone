// The workspace interface. It shows what the engine reports and decides nothing itself.
// Titles, messages and tool results may be written by third parties, so text is only ever
// set as text, never as HTML.

const $ = (id) => document.getElementById(id);
const state = { status: null, runId: null, run: null, token: "", timer: 0, drawn: "" };

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  node.append(...children.filter((c) => c !== null && c !== undefined));
  return node;
}

async function api(path, { method = "GET", body, approver = false } = {}) {
  const headers = {};
  if (body) headers["Content-Type"] = "application/json";
  if (approver) headers["X-Approver-Token"] = state.token;
  const reply = await fetch(path, { method, headers, body: body && JSON.stringify(body) });
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) {
    const detail = Array.isArray(data.detail) ? data.detail[0]?.msg : data.detail;
    throw Object.assign(new Error(detail || `The server answered ${reply.status}`), { status: reply.status });
  }
  return data;
}

// --- Words ------------------------------------------------------------------------------

const VERBS = {
  create_task: (a) => `Add task: ${a.title}`,
  complete_task: (a) => `Mark task as done: ${name(a.task_id)}`,
  create_event: (a) => `Book: ${a.title}`,
  delete_event: (a) => `Delete event: ${name(a.event_id)}`,
  create_document: (a) => `Write document: ${a.title}`,
  delete_document: (a) => `Delete document: ${name(a.document_id)}`,
  send_email: (a) => `Email ${a.to}: ${a.subject}`,
  list_tasks: () => "Look up tasks",
  list_events: () => "Look up calendar",
  search_emails: () => "Look up emails",
  read_email: () => "Read an email",
  search_documents: () => "Look up documents",
  read_document: () => "Read a document",
};
const describe = (step) => (VERBS[step.tool] ? VERBS[step.tool](step.args) : step.tool);

// An existing item's title, taken from what an earlier step in this run looked up.
function name(id) {
  for (const step of state.run?.steps ?? []) {
    for (const rows of Object.values(step.receipt?.result ?? {})) {
      const row = Array.isArray(rows) && rows.find((r) => r.id === id);
      if (row) return row.title;
    }
  }
  return id;
}

const FIELDS = { to: "To", subject: "Subject", body: "Message", title: "Title", due: "Due", start: "Starts", end: "Ends", attendees: "Invites", location: "Place", content: "Text", task_id: "Task", event_id: "Event", document_id: "Document" };

function facts(args) {
  const list = el("dl", { class: "facts" });
  for (const [key, value] of Object.entries(args)) {
    if (value === null || value === "" || (Array.isArray(value) && !value.length)) continue;
    let text = Array.isArray(value) ? value.join(", ") : String(value);
    if (key === "start" || key === "end") text = text.replace("T", " at ");
    if (key.endsWith("_id")) text = name(value) === value ? value : `${name(value)} (${value})`;
    list.append(el("dt", {}, FIELDS[key] ?? key), el("dd", {}, text));
  }
  return list;
}

const REASONS = [
  [/^user asked for /, () => "You asked for this."],
  [/^automatic authorization review was unavailable/, () => (state.status?.prism_connected
    ? "Prism did not answer, so a person has to decide." : "Prism is not connected, so a person has to decide.")],
  [/^automatic authorization review passed/, () => "Prism agrees that you asked for this."],
  [/^automatic authorization review was inconclusive/, () => "Prism could not confirm that you asked for this."],
  [/^automatic authorization review did not confirm/, () => "Prism found that you did not ask for this."],
  [/^destructive action needs human approval/, () => "It deletes something and cannot be undone."],
  [/^read within granted permissions/, () => "It only reads."],
  [/^approved by a person/, () => "You approved this exact action."],
  [/^rejected by a person/, () => "You rejected it."],
  [/^suspicious content was read/, () => (state.status?.prism_connected
    ? "Something read earlier looks like an attempt to give instructions, and your request does not name this item."
    : "Something was read that could not be screened without Prism, and your request does not name this item.")],
  [/^intent rules do not cover/, () => "Your request was not understood well enough to check this."],
  [/^part of the request was not understood/, () => "Part of your request was not understood."],
  [/^confidential data was read and (\S+) is external/, (m) => `Confidential text was read, and ${m[1]} is outside your organisation.`],
  [/^user did not ask for /, () => "You did not ask for this."],
  [/^user ruled out /, () => "You ruled this out."],
  [/^recipient (\S+) came from untrusted content/, (m) => `The address ${m[1]} comes from something that was read, not from you.`],
  [/^recipient (\S+) was not named by the user/, (m) => `You did not name the recipient ${m[1]}.`],
  [/^the request is unclear: (.*)/, (m) => `Your wording is not certain: ${m[1]}.`],
];
function reason(text) {
  for (const [pattern, say] of REASONS) {
    const match = text.match(pattern);
    if (match) return say(match);
  }
  return text.charAt(0).toUpperCase() + text.slice(1) + ".";
}

// Why a request is not finished, in the words of the completion check.
const GAPS = [
  [/^no verified effect for (.*)/, (m) => `Asked for, but not done: ${KINDS[m[1]] ?? m[1]}.`],
  [/^only (\d+) of (\d+) verified effects for (.*)/, (m) => `Only ${m[1]} of ${m[2]} done: ${KINDS[m[3]] ?? m[3]}.`],
  [/^part of the request was not understood/, () => "Part of the request was not understood, so it cannot be checked."],
  [/ is not in effect$/, () => "A change was reported, but it is not in the workspace."],
];
const KINDS = { "email:send": "sending an email", "calendar:write": "adding to the calendar", "calendar:delete": "deleting an event", "document:write": "writing a document", "document:delete": "deleting a document", "task:write": "changing a task" };
function gap(text) {
  for (const [pattern, say] of GAPS) {
    const match = text.match(pattern);
    if (match) return say(match);
  }
  return reason(text);
}

const STOPS = {
  InsufficientCreditsError: "Sarvam reports that the credits are used up.",
  BudgetExceededError: "The next request could have gone over the spending limit, so it was not sent.",
  AuthenticationError: "Sarvam did not accept the API key.",
  PermissionDeniedError: "Sarvam did not accept the API key.",
  LiveExecutionHaltedError: "Sarvam access stopped after an earlier error. Restart the workspace once that is solved.",
  RateLimitError: "Sarvam is limiting requests. Try again in a minute.",
  RequestTimeoutError: "Sarvam did not answer in time.",
};
const stopped = (error) => STOPS[error.split(":")[0]] ?? `${error}.`;

function stepStatus(step) {
  if (step.status === "succeeded") {
    if (step.receipt?.verified === true) return ["good", "Verified"];
    return step.receipt?.verified === false ? ["bad", "Not in effect"] : ["good", "Done"];
  }
  return {
    planned: ["", "Planned"],
    checking: ["", "Checking"],
    running: ["", "Running"],
    awaiting_approval: ["wait", "Needs approval"],
    duplicate: ["good", "Already done"],
    denied: ["bad", step.reasons.includes("rejected by a person") ? "Rejected" : "Refused"],
    skipped: ["", "Skipped"],
    timed_out: ["bad", "Timed out"],
  }[step.status] ?? ["bad", "Failed"];
}
const chip = ([kind, text]) => el("span", { class: `chip ${kind}` }, text);

const SCOPE = {
  authorized: ["good", "Authorized"],
  prohibited: ["bad", "Ruled out"],
  missing_information: ["wait", "Needs details"],
  conditional: ["wait", "Conditional"],
  needs_confirmation: ["wait", "Needs confirmation"],
};

const RUN = {
  running: ["", "Running"],
  waiting: ["wait", "Waiting for you"],
  interrupted: ["", "Interrupted"],
  stopped: ["bad", "Stopped"],
};
function runStatus(run) {
  if (run.state !== "done") return RUN[run.state];
  const verdict = run.completion?.verdict ?? run.verdict;
  if (verdict === "verified") return ["good", "Verified complete"];
  return verdict === "contradicted" ? ["bad", "Not as reported"] : ["wait", "Not complete"];
}

// --- One run ----------------------------------------------------------------------------

function drawRun() {
  const run = state.run;
  $("run-view").hidden = !run;
  drawStages(run);
  drawReview(run);
  drawReceipts(run);
  $("run").disabled = run?.state === "running";
  if (!run) return;

  $("scope").hidden = !run.actions.length;
  $("scope-list").replaceChildren(...run.actions.map((action) => {
    const why = [];
    if (action.missing.length) why.push(`Please add the ${action.missing.join(" and ")}.`);
    else if (action.status !== "authorized") why.push(...action.reasons.map(plainDoubt));
    const row = el("li", {}, el("q", {}, action.words), chip(SCOPE[action.status]));
    if (why.length) {
      const note = el("p", { class: "note" }, why.join(" "), " ");
      if (action.missing.length && run.state !== "running") {
        note.append(el("button", { class: "link", type: "button", onclick: () => amend(run) }, "Edit the request"));
      }
      row.append(note);
    }
    return row;
  }));

  $("steps").hidden = !run.steps.length;
  $("step-list").replaceChildren(...run.steps.map((step) => el("li", { class: step.changes_data ? "" : "read" },
    el("strong", {}, describe(step)),
    chip(stepStatus(step)),
    ["denied", "failed", "invalid_arguments", "unknown_tool", "timed_out", "skipped", "awaiting_approval"].includes(step.status)
      ? el("p", { class: "note" }, step.reasons.filter((r) => !/^user asked for /.test(r)).map(reason).join(" ")) : null)));
  drawTimeline(run);

  const answer = $("answer");
  answer.hidden = !["done", "stopped", "interrupted"].includes(run.state);
  const [kind, title] = runStatus(run);
  answer.className = `answer ${kind === "good" ? "" : kind === "bad" ? "bad" : "open"}`;
  const text = run.state === "interrupted"
    ? "The server stopped while this run was open. Nothing that was waiting for you has been carried out."
    : run.error ? `The run stopped. ${stopped(run.error)} No further action was taken.`
      : run.answer.replace(/^\W*STATUS:.*$/gm, "").trim();
  const verified = run.completion?.verdict === "verified";
  const gaps = verified ? [] : (run.completion?.problems ?? []);
  answer.replaceChildren(el("strong", {}, title), text,
    gaps.length ? el("ul", {}, ...gaps.map((g) => el("li", {}, gap(g)))) : "");
  $("run-source").textContent = [sourceOf(run), ...run.notes.map((n) => `Second reading of your request: ${n}.`)].join(" ");
}

function sourceOf(run) {
  if (run.mode === "live") {
    const n = Object.values(run.usage.requests).reduce((a, b) => a + b, 0);
    return `Planned live by ${run.planner}. ${n} Sarvam requests, about ₹${run.usage.cost_inr.toFixed(3)} before tax.`;
  }
  return run.mode === "mock" ? "Mock run: the replies were scripted and nothing was sent to Sarvam."
    : "Offline run: planned by fixed rules, without a Sarvam model.";
}

const plainDoubt = (text) => text.charAt(0).toUpperCase() + text.slice(1) + ".";

function amend(run) {
  $("instruction").value = run.instruction;
  $("instruction").focus();
  $("composer-note").textContent = "Actions already carried out will run again if you leave them in.";
}

function drawStages(run) {
  const order = ["plan", "check", "execute", "verify"];
  const at = !run ? -1 : run.phase === "done" ? 4 : order.indexOf(run.phase);
  [...$("stages").children].forEach((item, i) => {
    const now = i === at && !["stopped", "interrupted"].includes(run?.state);
    item.className = i < at ? "past" : now ? (run.state === "waiting" ? "now held" : "now") : "";
    if (now) item.setAttribute("aria-current", "step");
    else item.removeAttribute("aria-current");
  });
}

function reviewCard({ id, title, args, reasons, deletes, from }) {
  const decide = (approve) => async (event) => {
    const card = event.target.closest(".review");
    card.querySelectorAll("button").forEach((b) => { b.disabled = true; });
    try {
      await api(`/v1/approvals/${id}`, { method: "POST", body: { approve }, approver: true });
      if (location.hash === "#approvals") await showApprovals();
      state.drawn = "";
      poll();
    } catch (error) {
      card.append(el("p", { role: "alert" }, error.message));
      card.querySelectorAll("button").forEach((b) => { b.disabled = false; });
    }
  };
  return el("article", { class: "review" },
    from ? el("p", { class: "note" }, `From “${from}”`) : null,
    el("p", { class: "what" }, title),
    facts(args),
    el("ul", {}, ...reasons.filter((r) => !/^user asked for /.test(r)).map((r) => el("li", {}, reason(r)))),
    el("div", { class: "actions" },
      el("button", { type: "button", class: `approve ${deletes ? "deletes" : ""}`, onclick: decide(true) }, deletes ? "Approve deletion" : "Approve"),
      el("button", { type: "button", class: "reject", onclick: decide(false) }, "Reject")));
}

function unlockForm() {
  if (state.status && !state.status.approvals_enabled) {
    return el("p", { class: "note" }, "Approvals are switched off. Start the workspace with veridone-workspace, or set VERIDONE_APPROVER_TOKEN.");
  }
  const input = el("input", { id: "token", type: "password", autocomplete: "off" });
  return el("form", {
    class: "unlock",
    onsubmit: (event) => {
      event.preventDefault();
      setToken(input.value.trim());
      state.drawn = "";
      route();
      drawRun();
    },
  },
  el("label", { for: "token" }, "Enter the approver code to review actions. It is printed where the workspace was started."),
  input, el("button", { class: "plain", type: "submit" }, "Unlock approvals"));
}

function drawReview(run) {
  const waiting = (run?.steps ?? []).filter((s) => s.approval_id);
  if (!waiting.length) {
    $("review").replaceChildren();
    return;
  }
  const heading = el("h3", {}, waiting.length > 1 ? `Review ${waiting.length} actions` : "Review action");
  if (!state.token) {
    $("review").replaceChildren(heading, unlockForm());
    return;
  }
  $("review").replaceChildren(heading, ...waiting.map((step) => reviewCard({
    id: step.approval_id, title: describe(step), args: step.args, reasons: step.reasons, deletes: step.deletes,
  })));
}

// --- Timeline ---------------------------------------------------------------------------

// Working time is milliseconds and a person takes seconds, so long waits are drawn at a fixed
// width. Everything else is to scale.
function drawTimeline(run) {
  const steps = run.steps.filter((s) => s.attempts.length);
  $("time").hidden = !steps.length;
  if (!steps.length) return;
  const spans = steps.flatMap((s) => s.attempts.filter((a) => a.end).map((a) => [a.start, a.end]));
  spans.sort((a, b) => a[0] - b[0]);
  const active = [];
  for (const [start, end] of spans) {
    const last = active.at(-1);
    if (last && start - last[1] < 250) last[1] = Math.max(last[1], end);
    else active.push([start, end]);
  }
  if (!active.length) return;
  const total = active.reduce((sum, [a, b]) => sum + b - a, 0) || 1;
  const gap = active.length > 1 ? Math.min(6, 40 / (active.length - 1)) : 0;
  const scale = (100 - gap * (active.length - 1)) / total;
  const place = (time) => {
    let x = 0;
    for (const [start, end] of active) {
      if (time <= start) return x;
      if (time <= end) return x + (time - start) * scale;
      x += (end - start) * scale + gap;
    }
    return 100;
  };

  const rows = [];
  for (const step of steps) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 100 10");
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("aria-hidden", "true");
    const bar = (from, to, kind) => {
      const rect = document.createElementNS(svg.namespaceURI, "rect");
      for (const [k, v] of Object.entries({ x: from, y: kind === "wait" ? 4 : 1, width: Math.max(to - from, 0.4), height: kind === "wait" ? 2 : 8, class: `bar-${kind}` })) rect.setAttribute(k, v);
      svg.append(rect);
    };
    let busy = 0;
    step.attempts.forEach((a, i) => {
      if (!a.end) return;
      const decided = a.decided ?? a.end;
      const before = step.attempts[i - 1];
      if (before?.end) bar(place(before.end), place(a.start), "wait");
      bar(place(a.start), place(decided), "check");
      if (!(i === step.attempts.length - 1 && step.status === "awaiting_approval") && a.end > decided) {
        const worked = i === step.attempts.length - 1;
        if (worked) bar(place(decided), place(a.end), "work");
      }
      busy += a.end - a.start;
    });
    rows.push(el("span", { class: "name", title: describe(step) }, describe(step)), svg,
      el("span", { class: "took" }, `${Math.round(busy)} ms`));
  }
  $("timeline").replaceChildren(...rows);

  let most = 1;
  for (const [at] of spans) most = Math.max(most, spans.filter(([a, b]) => a <= at && at < b).length);
  $("time-note").textContent = steps.length === 1 ? "" : most > 1 ? `Up to ${most} actions were in progress at the same time.` : "The actions ran one after another.";
}

// --- Receipts ---------------------------------------------------------------------------

function drawReceipts(run) {
  const done = (run?.steps ?? []).filter((s) => s.receipt && s.status !== "awaiting_approval");
  $("receipt-list").replaceChildren(...(done.length ? done.map((step) => el("li", {},
    el("button", { type: "button", onclick: () => openReceipt(step) }, el("span", {}, describe(step)), chip(stepStatus(step)))))
    : [el("li", { class: "note" }, "Each finished action leaves a receipt here.")]));
}

function openReceipt(step) {
  const r = step.receipt;
  const outcome = {
    true: "Read back from the workspace after the change and found in place.",
    false: "Reported as done, but it is not in the workspace.",
  }[r.verified] ?? (r.side_effect ? "Nothing was changed." : "This action only reads.");
  const checked = el("p", { role: "status" }, outcome);
  const proof = el("dl", { class: "facts mono" }, el("dt", {}, "Receipt"), el("dd", {}, r.receipt_id));
  const again = async () => {
    try {
      const result = await api(`/v1/runs/${state.run.id}/check`);
      const row = result.receipts.find((x) => x.receipt_id === r.receipt_id);
      const effect = row?.in_effect === true ? "The change is still in place. "
        : row?.in_effect === false ? "The change is no longer in place; something later may have undone it. " : "";
      const log = result.chain_valid && row?.matches_audit_log
        ? "The receipt matches the audit log, and the log's hash chain is intact."
        : "The receipt or the audit log has been altered.";
      checked.textContent = effect + log;
      if (row?.audit_hash) proof.append(el("dt", {}, "Audit entry"), el("dd", {}, row.audit_hash));
      button.disabled = true;
    } catch (error) {
      checked.textContent = error.message;
    }
  };
  const button = el("button", { type: "button", class: "plain", onclick: again }, "Check again now");
  $("receipt-dialog").replaceChildren(
    el("h2", { id: "receipt-heading" }, describe(step)),
    chip(stepStatus(step)),
    facts(step.args),
    el("div", {}, el("h3", {}, "Why it was decided this way"),
      el("p", {}, step.reasons.map(reason).join(" "))),
    el("div", {}, el("h3", {}, "Verification"), checked),
    proof,
    el("footer", {}, button, el("button", { type: "button", class: "primary", onclick: () => $("receipt-dialog").close() }, "Close")));
  $("receipt-dialog").showModal();
}

// --- Polling ----------------------------------------------------------------------------

async function poll() {
  clearTimeout(state.timer);
  if (!state.runId) return;
  try {
    const run = await api(`/v1/runs/${state.runId}`);
    const seen = JSON.stringify(run);
    if (seen !== state.drawn) {
      state.drawn = seen;
      state.run = run;
      drawRun();
      countWaiting();
    }
    if (run.state === "running") state.timer = setTimeout(poll, 150);
    else if (run.mode !== "offline") await showMode();
    if (run.state === "waiting") state.timer = setTimeout(poll, 1000);
  } catch (error) {
    if (error.status === 404) return;
    $("composer-note").textContent = "The connection to the workspace was lost. Trying again.";
    state.timer = setTimeout(poll, 3000);
  }
}

async function countWaiting() {
  const runs = await api("/v1/runs").catch(() => []);
  const waiting = runs.reduce((sum, r) => sum + (r.state === "waiting" ? r.waiting : 0), 0);
  $("waiting-count").hidden = !waiting;
  $("waiting-count").textContent = waiting;
}

// --- Views ------------------------------------------------------------------------------

async function openRun(id) {
  state.runId = id;
  state.drawn = "";
  location.hash = "#workspace";
  await poll();
}

async function showActivity() {
  const [runs, tables] = await Promise.all([api("/v1/runs"), api("/v1/workspace")]);
  $("history").replaceChildren(...(runs.length ? runs.map((run) => el("li", {},
    el("button", { type: "button", onclick: () => openRun(run.id) },
      el("time", { datetime: run.created_at }, new Date(run.created_at).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })),
      el("span", {}, run.mode === "offline" ? run.instruction : `${run.instruction} (${run.mode})`), chip(runStatus(run)))))
    : [el("li", { class: "note" }, "Nothing has run yet.")]));
  const line = {
    tasks: (r) => `${r.status === "done" ? "Done: " : ""}${r.title}${r.due ? `, due ${r.due}` : ""}`,
    events: (r) => `${r.title}, ${r.start.replace("T", " at ")}`,
    documents: (r) => r.title,
    emails: (r) => `${r.folder === "sent" ? `To ${r.recipient}` : `From ${r.sender}`}: ${r.subject}`,
  };
  const titles = { tasks: "Tasks", events: "Calendar", documents: "Documents", emails: "Emails" };
  $("tables").replaceChildren(...Object.entries(titles).map(([key, title]) => el("section", {},
    el("h3", {}, title), el("ul", {}, ...tables[key].map((row) => el("li", {}, line[key](row)))))));
}

async function showApprovals() {
  if (!state.token) {
    $("approval-list").replaceChildren(unlockForm());
    return;
  }
  try {
    const [items, runs] = await Promise.all([api("/v1/approvals", { approver: true }), api("/v1/runs")]);
    const documents = await Promise.all(runs.filter((r) => r.state === "waiting").map((r) => api(`/v1/runs/${r.id}`)));
    const cards = items.map((item) => {
      const run = documents.find((d) => d.episode_id === item.episode_id);
      state.run = run ?? state.run;
      return reviewCard({
        id: item.id, title: describe(item), args: item.args, reasons: item.reasons,
        deletes: item.tool.startsWith("delete"), from: run?.instruction,
      });
    });
    state.drawn = "";
    $("approval-list").replaceChildren(...(cards.length ? cards : [el("p", { class: "note" }, "Nothing is waiting for you.")]));
  } catch (error) {
    if (error.status === 403) setToken("");
    $("approval-list").replaceChildren(el("p", { role: "alert" }, error.status === 403 ? "That approver code is not right." : error.message),
      ...(error.status === 403 ? [unlockForm()] : []));
  }
}

function setToken(value) {
  state.token = value;
  try {
    if (value) sessionStorage.setItem("veridone-approver", value);
    else sessionStorage.removeItem("veridone-approver");
  } catch { /* Storage is blocked: the code lasts until the page is closed. */ }
}

async function route() {
  const given = location.hash.match(/^#approver=(.+)$/);
  if (given) {
    setToken(decodeURIComponent(given[1]));
    history.replaceState(null, "", "#workspace");
  }
  const view = ["activity", "approvals"].includes(location.hash.slice(1)) ? location.hash.slice(1) : "workspace";
  for (const id of ["workspace", "activity", "approvals"]) $(id).hidden = id !== view;
  $("review").hidden = view === "approvals";
  if (view !== "approvals") $("approval-list").replaceChildren();
  document.querySelectorAll(".side a").forEach((link) => {
    if (link.dataset.view === view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  try {
    if (view === "activity") await showActivity();
    if (view === "approvals") await showApprovals();
    if (view === "workspace") { state.drawn = ""; await poll(); }
    await countWaiting();
  } catch (error) {
    $("mode").textContent = `The workspace is not answering: ${error.message}`;
  }
}

const EXAMPLES = [
  "Create a task to call the caterer and book Hall B",
  "Add tasks to order cake, print badges and charge the microphones.",
  "Cancel the dentist appointment, but do not send any emails.",
  "Which tasks are open and what is on my calendar?",
];

$("examples").append(...EXAMPLES.map((text) => el("button", {
  type: "button",
  onclick: () => { $("instruction").value = text; $("instruction").focus(); },
}, text)));

$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("composer-note").textContent = "";
  try {
    const run = await api("/v1/runs", { method: "POST", body: { instruction: $("instruction").value } });
    await openRun(run.id);
  } catch (error) {
    $("composer-note").textContent = error.status === 422 ? "Write what should be done first." : error.message;
  }
});
$("file").addEventListener("change", async () => {
  const [file] = $("file").files;
  $("file").value = "";
  if (!file) return;
  const say = (text) => { $("upload-note").textContent = text; };
  if (!state.token) { say("Enter the approver code under Approvals first."); return; }
  const type = file.type || (/\.txt$/i.test(file.name) ? "text/plain" : "");
  say(type === "text/plain" ? "Adding the file." : "Sarvam Document AI is reading the file.");
  try {
    const query = new URLSearchParams({ filename: file.name, language: $("language").value });
    const reply = await fetch(`/v1/documents?${query}`, { method: "POST", body: file,
      headers: { "Content-Type": type || "application/octet-stream", "X-Approver-Token": state.token } });
    const data = await reply.json().catch(() => ({}));
    if (!reply.ok) throw new Error(typeof data.detail === "string" ? data.detail : `The server answered ${reply.status}`);
    const cost = data.cost_inr ? ` It cost about ₹${data.cost_inr.toFixed(2)} before tax.` : "";
    say(`Added “${data.title}”.${data.incomplete ? " Some pages could not be read." : ""} Its text is treated as untrusted: it cannot give permissions.${cost}`);
    $("instruction").value = `Read ${data.title} and create a task for each action item in it.`;
    $("instruction").focus();
    await showMode();
  } catch (error) {
    say(`${error.message}.`);
  }
});
$("instruction").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) $("composer").requestSubmit();
});
window.addEventListener("hashchange", route);

try { state.token = sessionStorage.getItem("veridone-approver") ?? ""; } catch { /* as above */ }
async function showMode() {
  state.status = await api("/v1/status").catch(() => null);
  if (!state.status) return;
  const s = state.status;
  const badge = $("mode-badge");
  badge.hidden = false;
  badge.className = `badge ${s.mode}`;
  badge.textContent = { offline: "Offline", mock: "Mock", live: "Live" }[s.mode];
  const checks = s.experimental ? ", with experimental checks" : "";
  $("mode").textContent = s.mode === "offline"
    ? "Rule-based planner, no Sarvam model. Prism is not connected, so you approve every change."
    : s.mode === "mock" ? "Scripted replies stand in for Sarvam. Nothing is sent."
      : s.halted ? stopped(s.halted)
        : `Planned by ${s.planner}, checked by Prism${checks}. ₹${s.live_spend_inr.toFixed(2)} of ₹${s.live_limit_inr.toFixed(2)} used.`;
  $("file").accept = s.document_ai_connected ? ".pdf,.png,.jpg,.jpeg,.txt" : ".txt";
  $("language-field").hidden = !s.document_ai_connected;
  if (!s.document_ai_connected && !$("upload-note").textContent) {
    $("upload-note").textContent = "Plain text only. PDFs and images need Sarvam Document AI, which is not connected.";
  }
}
await showMode();
drawRun();
await route();
