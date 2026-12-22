"use strict";
// The page owns the document being edited (the JSON of a captions file) and sends
// it whole after each change. All pictures of the captions come from the server,
// drawn by the code that burns them in.

const $ = (id) => document.getElementById(id);
const video = $("video");
const MIN = 0.04; // shortest word, seconds
const ZOOM = 110; // timeline pixels per second

const tab = Array.from(crypto.getRandomValues(new Uint32Array(2)), (n) => n.toString(36)).join("");

let info, doc, style, presets, envelope;
let uncovered = [];
let selected = null; // {c, w}
let rev = 0;
let savedText = "";
let undoStack = [], redoStack = [], lastEdit = { key: null, at: 0 };
const pictures = new Map(); // what a caption looks like -> its strips

// ---------------------------------------------------------------- server

async function api(path, body) {
  let res;
  try {
    res = await fetch(path, body === undefined ? {} : {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Wordcaps": "1" },
      body: JSON.stringify(body),
    });
  } catch {
    throw new Error("The editor stopped. Run wordcaps edit again: what you saved is in the captions file.");
  }
  const data = await res.json();
  if (!res.ok) throw Object.assign(new Error(data.error), { status: res.status });
  return data;
}

// A refused save stays on screen until a save goes through: other news must not
// hide it, because the next save would overwrite the file.
const RANK = { page: 0, export: 1, save: 2 };
let errorFrom = "page";
function fail(error, from = "page") {
  if (RANK[from] < RANK[errorFrom]) {
    if (error) say(error.message);
    return;
  }
  errorFrom = error ? from : "page";
  $("error").textContent = error ? error.message : "";
  $("error").hidden = !error;
}

let pushTimer, pushing = false, pushAgain = false;
function push() {
  clearTimeout(pushTimer);
  pushTimer = setTimeout(sendDoc, 90);
}
async function sendDoc() {
  if (pushing) { pushAgain = true; return; }
  pushing = true;
  const sent = version;
  try {
    const res = await api("api/doc", { doc, tab });
    rev = res.rev;
    uncovered = res.uncovered;
    style = res.style;
    synced = sent;
    fail(null);
    showLook();
    refreshPictures();
  } catch (e) {
    fail(e);
  }
  pushing = false;
  if (pushAgain) { pushAgain = false; sendDoc(); }
}
let version = 0, synced = -1; // the document here, and the one the server is drawing

// ---------------------------------------------------------------- editing

const clone = (x) => JSON.parse(JSON.stringify(x));
const round = (t) => Math.round(t * 10000) / 10000; // as precise as the file
const cueStart = (c) => c.words[0][1];
const cueEnd = (c) => c.words[c.words.length - 1][2];
const word = (s = selected) => (s && doc.cues[s.c] ? doc.cues[s.c].words[s.w] : undefined);

// Takes the text still being typed in a field, before something else changes the
// selection or the document.
function commitTyping() {
  const a = document.activeElement;
  if (a && a.matches("input[type=text], input[type=number], textarea")) a.blur();
}

// Changes with the same key in quick succession are undone together (sliders, dragging).
function edit(change, key = null) {
  const before = JSON.stringify(doc);
  const sel = selected && { ...selected };
  change();
  tidy();
  if (JSON.stringify(doc) === before) return;
  const now = Date.now();
  if (!(key && key === lastEdit.key && now - lastEdit.at < 1200)) {
    undoStack.push({ text: before, selected: sel });
    if (undoStack.length > 200) undoStack.shift();
  }
  lastEdit = { key, at: now };
  redoStack = [];
  changed();
}

function tidy() {
  const kept = selected && doc.cues[selected.c];
  doc.cues = doc.cues.filter((c) => c.words.length);
  doc.cues.sort((a, b) => cueStart(a) - cueStart(b));
  if (!kept) selected = null;
  else {
    const c = doc.cues.indexOf(kept);
    selected = c < 0 ? null : { c, w: Math.min(selected.w, kept.words.length - 1) };
  }
  for (const c of doc.cues) {
    if (c.emphasis && !c.emphasis.length) delete c.emphasis;
    if (c.lines && c.lines.length < 2) delete c.lines;
    if (c.speaker === 1) delete c.speaker;
  }
}

function changed() {
  version++;
  if (!drag) drawCues(); // while dragging only the timeline moves
  showWord();
  showTitle();
  showStatus();
  push();
}

function travel(from, to) {
  const step = from.pop();
  if (!step) return;
  to.push({ text: JSON.stringify(doc), selected });
  doc = JSON.parse(step.text);
  selected = step.selected;
  lastEdit = { key: null, at: 0 };
  tidy();
  changed();
}
const undo = () => travel(undoStack, redoStack);
const redo = () => travel(redoStack, undoStack);

// Word positions move when words come and go: lines and emphasis point at them.
function shift(cue, at, by) {
  for (const key of ["lines", "emphasis"]) {
    if (!cue[key]) continue;
    const moved = by < 0
      ? cue[key].filter((i) => i !== at || (key === "lines" && at < cue.words.length)).map((i) => (i > at ? i - 1 : i))
      : cue[key].map((i) => (i >= at ? i + by : i));
    cue[key] = [...new Set(moved)].filter((i) => i < cue.words.length);
    if (key === "lines") {
      cue.lines[0] = 0;
      cue.lines = [...new Set(cue.lines)];
    }
  }
}

function retype(s, text) {
  const parts = text.trim().split(/\s+/).filter(Boolean);
  if (!parts.length) return removeWord(s);
  edit(() => {
    const cue = doc.cues[s.c];
    const [, start, end] = cue.words[s.w];
    const total = parts.reduce((n, p) => n + p.length, 0);
    let at = start;
    const words = parts.map((p, i) => {
      const from = at;
      at = i === parts.length - 1 ? end : round(at + ((end - start) * p.length) / total);
      return [p, from, at];
    });
    const strong = (cue.emphasis || []).includes(s.w);
    cue.words.splice(s.w, 1, ...words);
    if (words.length > 1) {
      shift(cue, s.w + 1, words.length - 1);
      if (strong) cue.emphasis.push(...words.slice(1).map((_, i) => s.w + 1 + i));
    }
  });
}

function removeWord(s = selected) {
  if (!word(s)) return;
  edit(() => {
    const cue = doc.cues[s.c];
    cue.words.splice(s.w, 1);
    shift(cue, s.w, -1);
  });
}

function addWord() {
  const s = selected;
  const w = word();
  if (!w) return;
  const next = neighbor(s, 1);
  const limit = next ? word(next)[1] : info.duration;
  edit(() => {
    const cue = doc.cues[s.c];
    // in the pause after the word when there is one, otherwise in its second half
    let start = w[2], end = Math.min(limit, w[2] + 0.4);
    if (end - start < 0.1) {
      start = round((w[1] + w[2]) / 2);
      end = w[2];
      w[2] = start;
    }
    cue.words.splice(s.w + 1, 0, [cue.words[s.w][0] === cue.words[s.w][0].toUpperCase() ? "NEW" : "new", round(start), round(end)]);
    shift(cue, s.w + 1, 1);
    selected = { c: s.c, w: s.w + 1 };
  });
  $("w-text").focus();
  $("w-text").select();
}

function splitCue() {
  const s = selected;
  if (!word() || s.w === 0) return;
  edit(() => {
    const cue = doc.cues[s.c];
    const second = { words: cue.words.splice(s.w) };
    if (cue.speaker) second.speaker = cue.speaker;
    if (cue.emphasis) {
      second.emphasis = cue.emphasis.filter((i) => i >= s.w).map((i) => i - s.w);
      cue.emphasis = cue.emphasis.filter((i) => i < s.w);
    }
    if (cue.lines) {
      second.lines = [...new Set([0, ...cue.lines.filter((i) => i > s.w).map((i) => i - s.w)])];
      cue.lines = cue.lines.filter((i) => i < s.w);
    }
    doc.cues.splice(s.c + 1, 0, second);
    selected = { c: s.c + 1, w: 0 };
  });
}

const sameSpeaker = (c) => !doc.cues[c + 1] || (doc.cues[c].speaker || 1) === (doc.cues[c + 1].speaker || 1);
function joinCue() {
  const s = selected;
  const next = s && doc.cues[s.c + 1];
  if (!next) return;
  if (!sameSpeaker(s.c)) return say("These two captions belong to different speakers. Give them the same one to join them.");
  edit(() => {
    const cue = doc.cues[s.c];
    const n = cue.words.length;
    if (next.emphasis) cue.emphasis = [...(cue.emphasis || []), ...next.emphasis.map((i) => i + n)];
    if (cue.lines || next.lines) cue.lines = [...(cue.lines || [0]), ...(next.lines || []).map((i) => i + n)];
    cue.words.push(...next.words);
    doc.cues.splice(s.c + 1, 1);
  });
}

function toggleLine() {
  const s = selected;
  if (!word() || s.w === 0) return;
  edit(() => {
    const cue = doc.cues[s.c];
    const lines = new Set(cue.lines || [0]);
    lines.has(s.w) ? lines.delete(s.w) : lines.add(s.w);
    cue.lines = [...lines].sort((a, b) => a - b);
  });
}

function neighbor(s, step) {
  let { c, w } = s;
  w += step;
  if (w < 0) { c -= 1; w = doc.cues[c] ? doc.cues[c].words.length - 1 : 0; }
  else if (w >= doc.cues[c].words.length) { c += 1; w = 0; }
  return doc.cues[c] ? { c, w } : null;
}

// Move a word without crossing its neighbors. Neighbors that touch it follow.
function setTimes(s, start, end, key) {
  if (!Number.isFinite(start) || !Number.isFinite(end)) return showWord();
  const w = word(s);
  const before = neighbor(s, -1), after = neighbor(s, 1);
  const p = before && word(before), n = after && word(after);
  // an edge already closer than that to its neighbor may stay where it is
  const low = Math.min(w[1], p ? p[1] + MIN : 0);
  const high = Math.max(w[2], n ? n[2] - MIN : info.duration);
  if (high - low < MIN) {
    showWord();
    return say("There is no room to move this word: the ones around it are too close.");
  }
  edit(() => {
    const touchP = p && Math.abs(p[2] - w[1]) < 0.002, touchN = n && Math.abs(n[1] - w[2]) < 0.002;
    start = round(Math.max(low, Math.min(start, high - MIN)));
    end = round(Math.min(high, Math.max(end, start + MIN)));
    w[1] = start;
    w[2] = end;
    if (p && (touchP && before.c === s.c || p[2] > start)) p[2] = start;
    if (n && (touchN && after.c === s.c || n[1] < end)) n[1] = end;
  }, key);
}

function setStyle(key, value) {
  if (pendingStyle) pendingStyle[key] = value; // the regrouping on its way keeps it too
  edit(() => { doc.style = { extends: "reel", ...doc.style, [key]: value }; }, "style-" + key);
}

const GROUPING = ["uppercase", "strip_punctuation", "max_words", "max_chars", "max_pause"];
let restyling = 0, pendingStyle = null, regrouping = null;
function restyle(spec, note) {
  regrouping = regroup(spec, note);
}
// Waits for the captions to match the chosen style. False if that failed.
async function settled() {
  if (!pendingStyle) return true;
  for (;;) {
    const current = regrouping;
    const ok = await current;
    if (regrouping === current) return ok; // otherwise a newer choice decides
  }
}
async function regroup(spec, note) {
  const mine = ++restyling;
  pendingStyle = spec;
  say("Regrouping the captions…");
  try {
    for (;;) {
      const at = version;
      const res = await api("api/restyle", { doc, style: pendingStyle });
      if (mine !== restyling) return true; // a newer choice took over, starting from this one
      if (version === at) {
        pendingStyle = null;
        edit(() => { doc = res.doc; selected = null; });
        say(note);
        return true;
      } // otherwise something was edited while waiting: group again with it
    }
  } catch (e) {
    if (mine !== restyling) return true;
    pendingStyle = null;
    fail(e);
    showLook();
    return false;
  }
}

function choosePreset(name) {
  const preset = presets.find((p) => p.name === name);
  if (!preset) return;
  const current = doc.source ? doc.source.options : style;
  const spec = { extends: name };
  if (pendingStyle || GROUPING.some((k) => preset[k] !== current[k])) {
    restyle(spec, `Captions regrouped for ${name}. Undo to go back.`);
  } else {
    edit(() => { doc.style = spec; });
  }
}

// ---------------------------------------------------------------- captions list

const clock = (t) => `${Math.floor(t / 60)}:${(t % 60).toFixed(1).padStart(4, "0")}`;
const speakerColor = (n) => (n < 2 || !style.speaker_colors.length
  ? style.highlight : style.speaker_colors[(n - 2) % style.speaker_colors.length]);

function drawCues() {
  const list = $("cues");
  const focused = document.activeElement && document.activeElement.classList.contains("word");
  list.replaceChildren(...doc.cues.map((cue, c) => {
    const li = document.createElement("li");
    const time = document.createElement("time");
    if ((cue.speaker || 1) > 1) {
      const dot = document.createElement("span");
      dot.className = "who";
      dot.style.background = speakerColor(cue.speaker);
      dot.dataset.n = cue.speaker;
      dot.title = `Speaker ${cue.speaker}`;
      time.append(dot);
    }
    time.append(clock(cueStart(cue)));
    const words = document.createElement("div");
    words.className = "words";
    cue.words.forEach(([text], w) => {
      if (w && (cue.lines || []).includes(w)) {
        const br = document.createElement("span");
        br.className = "break";
        words.append(br);
      }
      const b = document.createElement("button");
      b.type = "button";
      b.className = "word" + ((cue.emphasis || []).includes(w) ? " emphasis" : "");
      b.textContent = text;
      b.dataset.c = c;
      b.dataset.w = w;
      b.tabIndex = selected ? (selected.c === c && selected.w === w ? 0 : -1) : (c + w === 0 ? 0 : -1);
      b.setAttribute("aria-pressed", Boolean(selected && selected.c === c && selected.w === w));
      words.append(b);
    });
    li.append(time, words);
    return li;
  }));
  if (!doc.cues.length) {
    const li = document.createElement("li");
    li.className = "hint";
    li.style.display = "block";
    li.textContent = "No captions left. Undo to bring them back.";
    list.append(li);
  }
  if (focused) focusWord();
  spokenButton = null;
  shownCue = -1;
}

const wordButton = (s) => s && $("cues").querySelector(`[data-c="${s.c}"][data-w="${s.w}"]`);
function focusWord() {
  const b = wordButton(selected);
  if (b) b.focus({ preventScroll: false });
}

function select(s, { seek = true, focus = false } = {}) {
  selected = s;
  for (const b of $("cues").querySelectorAll(".word")) {
    const on = Boolean(s && +b.dataset.c === s.c && +b.dataset.w === s.w);
    b.setAttribute("aria-pressed", on);
    b.tabIndex = on ? 0 : -1;
  }
  const b = wordButton(s);
  if (b) b.scrollIntoView({ block: "nearest" });
  if (focus) focusWord();
  if (seek && word() && video.paused) seekToWord();
  showWord();
}

function editInPlace(button) {
  const s = { c: +button.dataset.c, w: +button.dataset.w };
  const input = document.createElement("input");
  input.type = "text";
  input.className = "word-edit";
  input.value = word(s)[0];
  input.size = Math.max(4, input.value.length + 1);
  input.setAttribute("aria-label", "Word");
  let done = false;
  const finish = (keep) => {
    if (done) return;
    done = true;
    const value = input.value;
    if (keep && value.trim() !== word(s)[0]) retype(s, value);
    else drawCues();
  };
  input.addEventListener("keydown", (e) => {
    if (e.ctrlKey || e.metaKey) return; // Ctrl+S saves from here too
    e.stopPropagation();
    if (e.key === "Enter" || e.key === "Escape") {
      e.preventDefault();
      finish(e.key === "Enter");
      focusWord();
    }
  });
  input.addEventListener("blur", () => finish(true));
  button.replaceWith(input);
  input.focus();
  input.select();
}

// Taking the typed text redraws the list under the mouse, and a click on a button
// that is gone never arrives. Follow its word instead, wherever it ends up.
let pressed = null;
$("cues").addEventListener("pointerdown", (e) => {
  const b = e.target.closest(".word");
  const target = b && word({ c: +b.dataset.c, w: +b.dataset.w });
  if (!target) return;
  commitTyping();
  if (!b.isConnected) pressed = target;
});
addEventListener("pointercancel", () => { pressed = null; });
addEventListener("pointerup", () => {
  if (!pressed) return;
  const c = doc.cues.findIndex((cue) => cue.words.includes(pressed));
  if (c >= 0) select({ c, w: doc.cues[c].words.indexOf(pressed) });
  pressed = null;
});
$("cues").addEventListener("click", (e) => {
  const b = e.target.closest(".word");
  if (b) select({ c: +b.dataset.c, w: +b.dataset.w });
});
$("cues").addEventListener("dblclick", (e) => {
  const b = e.target.closest(".word");
  if (b) editInPlace(b);
});
$("cues").addEventListener("keydown", (e) => {
  const b = e.target.closest(".word");
  if (!b || e.ctrlKey || e.metaKey || e.altKey) return;
  const s = { c: +b.dataset.c, w: +b.dataset.w };
  const jump = { ArrowRight: () => neighbor(s, 1), ArrowLeft: () => neighbor(s, -1),
    ArrowDown: () => doc.cues[s.c + 1] && { c: s.c + 1, w: 0 },
    ArrowUp: () => doc.cues[s.c - 1] && { c: s.c - 1, w: 0 } }[e.key];
  if (jump) {
    const to = jump();
    if (to) select(to, { focus: true });
  } else if (e.key === "Enter" || e.key === "F2") {
    selected = s;
    editInPlace(b);
  } else if (e.key === "Delete" || e.key === "Backspace") {
    removeWord(s);
    focusWord();
  } else if (e.key === "s") {
    selected = s;
    splitCue();
  } else if (e.key === "j") {
    selected = s;
    joinCue();
  } else return;
  e.preventDefault();
  e.stopPropagation();
});

// ---------------------------------------------------------------- side panel

const put = (id, value) => { if (document.activeElement !== $(id)) $(id).value = value; };

function showWord() {
  const w = word();
  $("word-form").hidden = !w;
  $("word-empty").hidden = Boolean(w);
  if (!w) return;
  const cue = doc.cues[selected.c];
  put("w-text", w[0]);
  put("w-start", w[1].toFixed(2));
  put("w-end", w[2].toFixed(2));
  $("w-emphasis").checked = (cue.emphasis || []).includes(selected.w);
  const speakers = $("w-speaker");
  const n = cue.speaker || 1;
  while (speakers.options.length < n) speakers.add(new Option(`Speaker ${speakers.options.length + 1}`, speakers.options.length + 1));
  speakers.value = n;
  $("split").disabled = $("line").disabled = selected.w === 0;
  $("line").textContent = (cue.lines || []).slice(1).includes(selected.w) ? "Remove new line" : "Start new line";
  $("join").disabled = !doc.cues[selected.c + 1] || !sameSpeaker(selected.c);
  $("join").title = sameSpeaker(selected.c) ? "J" : "The next caption belongs to another speaker";
  showSpeakerColor(n);
}

function showSpeakerColor(n) {
  if (!style) return;
  $("w-speaker-label").textContent = `Color of speaker ${n}`;
  put("w-speaker-color", speakerColor(n).toLowerCase());
}
$("w-speaker-color").addEventListener("input", (e) => {
  const n = doc.cues[selected.c].speaker || 1;
  if (n === 1) return setStyle("highlight", e.target.value);
  // speakers past the end of the list take turns: give them their own place
  const colors = Array.from({ length: Math.max(n - 1, style.speaker_colors.length) }, (_, i) => speakerColor(i + 2));
  colors[n - 2] = e.target.value;
  style = { ...style, speaker_colors: colors };
  setStyle("speaker_colors", colors);
});

$("word-form").addEventListener("submit", (e) => { e.preventDefault(); document.activeElement.blur(); });
$("w-text").addEventListener("change", (e) => { if (word()) retype(selected, e.target.value); });
$("w-start").addEventListener("change", (e) => { if (word()) setTimes(selected, e.target.valueAsNumber, word()[2]); });
$("w-end").addEventListener("change", (e) => { if (word()) setTimes(selected, word()[1], e.target.valueAsNumber); });
$("w-emphasis").addEventListener("change", (e) => edit(() => {
  const cue = doc.cues[selected.c];
  const on = new Set(cue.emphasis || []);
  e.target.checked ? on.add(selected.w) : on.delete(selected.w);
  cue.emphasis = [...on].sort((a, b) => a - b);
}));
$("w-speaker").addEventListener("change", (e) => edit(() => { doc.cues[selected.c].speaker = +e.target.value; }));
$("split").addEventListener("click", splitCue);
$("join").addEventListener("click", joinCue);
$("line").addEventListener("click", toggleLine);
$("add").addEventListener("click", addWord);
$("delete").addEventListener("click", () => removeWord());

function showTitle() {
  const t = doc.title;
  put("t-text", t ? t.text : "");
  if (t) { put("t-start", t.start); put("t-end", t.end); }
}
function editTitle() {
  const text = $("t-text").value;
  const start = $("t-start").valueAsNumber, end = $("t-end").valueAsNumber;
  const bad = !(start >= 0 && end > start);
  $("t-end").setCustomValidity(bad ? "The title must leave after it appears" : "");
  if (bad) return;
  edit(() => {
    if (text.trim()) doc.title = { text, start, end };
    else delete doc.title;
  }, "title");
}
for (const id of ["t-text", "t-start", "t-end"]) $(id).addEventListener("input", editTitle);

function showLook() {
  if (word()) showSpeakerColor(doc.cues[selected.c].speaker || 1);
  for (const dot of $("cues").querySelectorAll(".who")) dot.style.background = speakerColor(+dot.dataset.n);
  const base = (doc.style && doc.style.extends) || "reel";
  const select = $("s-preset");
  if (![...select.options].some((o) => o.value === base)) select.add(new Option(base, base));
  select.value = base;
  put("s-highlight", style.highlight.toLowerCase());
  put("s-color", style.color.toLowerCase());
  put("s-mode", style.highlight_mode);
  put("s-enter", style.enter);
  put("s-size", style.size);
  put("s-baseline", style.baseline);
  put("s-words", style.max_words);
  $("s-words-out").value = $("s-words").value;
}
$("s-preset").addEventListener("change", (e) => choosePreset(e.target.value));
$("s-highlight").addEventListener("input", (e) => setStyle("highlight", e.target.value));
$("s-color").addEventListener("input", (e) => setStyle("color", e.target.value));
$("s-mode").addEventListener("change", (e) => setStyle("highlight_mode", e.target.value));
$("s-enter").addEventListener("change", (e) => setStyle("enter", e.target.value));
$("s-size").addEventListener("input", (e) => setStyle("size", +e.target.value));
$("s-baseline").addEventListener("input", (e) => setStyle("baseline", +e.target.value));
$("s-words").addEventListener("input", (e) => { $("s-words-out").value = e.target.value; });
$("s-words").addEventListener("change", (e) => {
  const n = +e.target.value;
  // more words need more room, or the character limit would win
  restyle({ extends: "reel", ...(pendingStyle || doc.style), max_words: n, max_chars: Math.max(style.max_chars, n * 7) },
    `Captions regrouped, up to ${n} ${n === 1 ? "word" : "words"} each. Undo to go back.`);
});

// ---------------------------------------------------------------- preview

// A picture depends on the caption and the style only, so edits elsewhere keep it.
let styleKey = "";
const cueKey = (c) => JSON.stringify([doc.cues[c].words, doc.cues[c].lines, doc.cues[c].emphasis, doc.cues[c].speaker]) + styleKey;
const titleKey = () => "title" + JSON.stringify(doc.title) + styleKey;

function refreshPictures() {
  styleKey = JSON.stringify(style);
  if (pictures.size > 400) pictures.clear();
}

let fetching = 0;
function strips(which) {
  if (synced !== version) return null; // the server has not caught up yet
  const key = which === "title" ? titleKey() : cueKey(which);
  const have = pictures.get(key);
  if (have) return have.list;
  if (fetching >= 3) return null;
  const entry = { list: null };
  pictures.set(key, entry);
  fetching++;
  api(`api/strips?rev=${rev}&cue=${which}`).then((list) => {
    entry.list = list.map((s) => ({ ...s, src: "data:image/png;base64," + s.png }));
  }).catch((e) => {
    pictures.delete(key);
    if (e.status !== 409) fail(e);
    else push(); // the server let go of this tab's captions: send them again
  }).finally(() => { fetching--; });
  return null;
}

function show(img, list, t) {
  let strip = null;
  for (const s of list) { if (s.t <= t + 0.001) strip = s; else break; }
  strip = strip || list[0];
  if (!strip) { img.hidden = true; return; }
  if (img.strip !== strip) {
    img.strip = strip;
    img.src = strip.src;
    img.style.top = strip.top * 100 + "%";
    img.style.height = strip.height * 100 + "%";
  }
  img.hidden = false;
}

const cueAt = (t) => {
  for (let c = doc.cues.length - 1; c >= 0; c--) {
    if (cueStart(doc.cues[c]) <= t) return t < cueEnd(doc.cues[c]) ? c : -1;
  }
  return -1;
};

let spokenButton = null, shownCue = -1, playhead = 0;
// a little into the word, past the entrance, to see it lit
function seekToWord() {
  const [, a, b] = word();
  seekTo(a + Math.min(0.15, (b - a) / 2));
}
function seekTo(t) {
  playhead = Math.max(0, Math.min(t, info.duration - 0.01));
  video.currentTime = playhead;
}

function frame() {
  requestAnimationFrame(frame);
  if (!doc || !style) return;
  const t = video.seeking ? playhead : video.currentTime;
  playhead = t;
  if (document.activeElement !== $("seek") || !video.paused) $("seek").value = t;
  $("clock").value = clock(t);

  const c = cueAt(t);
  if (c < 0) $("cue-layer").hidden = true;
  else {
    const list = strips(c);
    if (list) show($("cue-layer"), list, t);
  }
  const next = c >= 0 ? c + 1 : doc.cues.findIndex((q) => cueStart(q) > t);
  if (doc.cues[next]) strips(next);
  if (doc.title && t >= doc.title.start && t < doc.title.end) {
    const list = strips("title");
    if (list) show($("title-layer"), list, t);
  } else $("title-layer").hidden = true;

  // the word being said lights up in the list too
  let button = null;
  if (c >= 0) {
    const w = doc.cues[c].words.findIndex(([, a, b]) => a <= t && t < b);
    if (w >= 0) button = wordButton({ c, w });
  }
  if (button !== spokenButton) {
    if (spokenButton) spokenButton.classList.remove("spoken");
    if (button) button.classList.add("spoken");
    spokenButton = button;
  }
  if (c !== shownCue) {
    const rows = $("cues").children;
    for (const li of $("cues").querySelectorAll(".current")) li.classList.remove("current");
    if (c >= 0 && rows[c]) {
      rows[c].classList.add("current");
      if (!video.paused && matchMedia("(min-width: 641px)").matches) rows[c].scrollIntoView({ block: "nearest" });
    }
    shownCue = c;
  }
  drawTimeline(t);
}

function fitStage() {
  const area = $("stage").parentElement, bar = area.querySelector(".transport");
  const css = getComputedStyle(area);
  const w = area.clientWidth - parseFloat(css.paddingLeft) - parseFloat(css.paddingRight);
  const h = area.clientHeight - parseFloat(css.paddingTop) - parseFloat(css.paddingBottom) - bar.offsetHeight - parseFloat(css.rowGap);
  const k = Math.min(w / info.width, h / info.height);
  $("stage").style.width = Math.max(80, Math.floor(info.width * k)) + "px";
  $("stage").style.height = Math.max(80, Math.floor(info.height * k)) + "px";
}

function togglePlay() {
  if (video.paused) video.play().catch(() => {}); else video.pause();
}
function showPlay() {
  $("play").setAttribute("aria-label", video.paused ? "Play" : "Pause");
  $("play").querySelector("use").setAttribute("href", video.paused ? "#i-play" : "#i-pause");
}
video.addEventListener("play", showPlay);
video.addEventListener("pause", showPlay);
$("play").addEventListener("click", togglePlay);
$("seek").addEventListener("input", (e) => seekTo(+e.target.value));

// Some formats play only after a conversion, HEVC and ProRes above all.
function stageNote(text) { $("stage-note").textContent = text; $("stage-note").hidden = !text; }
let proxied = false;
function useProxy() {
  if (proxied) return stageNote("This browser cannot play the video. Editing and export still work.");
  proxied = true;
  stageNote("Preparing a copy this browser can play…");
  const at = playhead;
  video.src = "proxy";
  video.addEventListener("loadeddata", () => { stageNote(""); seekTo(at); }, { once: true });
}
video.addEventListener("error", useProxy);
video.addEventListener("loadedmetadata", () => { if (!video.videoWidth) useProxy(); });

// ---------------------------------------------------------------- timeline

const canvas = $("timeline"), ctx = canvas.getContext("2d");
let drag = null, view = 0, painted = "";
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const ink = { muted: css("--muted"), text: css("--ink"), field: css("--field"), line: css("--line"), spoken: css("--spoken"), onSpoken: css("--on-spoken"), bad: css("--bad"), panel: css("--panel") };
const WAVE = 44, TOP = 52, BLOCK = 34;

function drawTimeline(t) {
  const W = canvas.clientWidth, H = 112, dpr = devicePixelRatio || 1;
  if (!drag) {
    // follow the playhead, without scrolling past the ends
    const span = W / ZOOM;
    view = Math.max(0, Math.min(t - span / 2, info.duration - span));
  }
  const key = [W, dpr, view, t, JSON.stringify(selected), version, rev, uncovered.length, drag && drag.tick].join();
  if (key === painted && !drag) return;
  painted = key;
  if (canvas.width !== Math.round(W * dpr)) canvas.width = Math.round(W * dpr);
  if (canvas.height !== H * dpr) canvas.height = H * dpr;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);
  const x = (s) => (s - view) * ZOOM;
  const last = view + W / ZOOM;

  if (envelope) {
    ctx.fillStyle = "#6d717a";
    for (let i = Math.max(0, Math.floor(view / envelope.hop)); i < envelope.db.length && i * envelope.hop < last; i++) {
      const h = Math.max(1, ((envelope.db[i] + 60) / 60) * WAVE);
      ctx.fillRect(x(i * envelope.hop), WAVE - h, envelope.hop * ZOOM - 1, h);
    }
  }
  ctx.font = `500 13px ${css("--sans")}`;
  for (const [a, b] of uncovered) {
    if (b < view || a > last) continue;
    ctx.fillStyle = ink.bad;
    ctx.fillRect(x(a), WAVE + 1, (b - a) * ZOOM, 3);
    if ((b - a) * ZOOM > 74) ctx.fillText("No caption", x(a) + 4, TOP + 22);
  }
  ctx.textBaseline = "middle";
  doc.cues.forEach((cue, c) => {
    if (cueEnd(cue) < view || cueStart(cue) > last) return;
    ctx.fillStyle = ink.line;
    ctx.fillRect(x(cueStart(cue)), TOP + BLOCK + 4, (cueEnd(cue) - cueStart(cue)) * ZOOM - 1, 3);
    cue.words.forEach(([text, a, b], w) => {
      const left = x(a), width = Math.max(2, (b - a) * ZOOM - 1);
      const now = a <= t && t < b, on = selected && selected.c === c && selected.w === w;
      ctx.fillStyle = now ? ink.spoken : "#3d4149";
      ctx.beginPath();
      ctx.roundRect(left, TOP, width, BLOCK, 4);
      ctx.fill();
      if (on) {
        ctx.strokeStyle = ink.text;
        ctx.lineWidth = 2;
        ctx.stroke();
      }
      ctx.save();
      ctx.beginPath();
      ctx.rect(left, TOP, width - 2, BLOCK);
      ctx.clip();
      ctx.fillStyle = now ? ink.onSpoken : ink.text;
      ctx.fillText(text, left + 6, TOP + BLOCK / 2 + 1);
      ctx.restore();
    });
  });
  ctx.textBaseline = "alphabetic";
  ctx.fillStyle = ink.muted;
  ctx.font = `400 12px ${css("--sans")}`;
  for (let s = Math.ceil(view); s < last; s++) ctx.fillText(clock(s).replace(".0", ""), x(s) + 3, 109);
  ctx.fillStyle = ink.text;
  ctx.fillRect(Math.round(x(t)), 0, 2, 98);
}

function hit(e) {
  const box = canvas.getBoundingClientRect();
  const px = e.clientX - box.left, py = e.clientY - box.top;
  const t = view + px / ZOOM;
  if (py < TOP - 4 || py > TOP + BLOCK + 8) return { t };
  const grip = e.pointerType === "touch" ? 14 : 6;
  // the selected word first: its edges are shared with the words around it
  const order = selected ? [selected] : [];
  doc.cues.forEach((cue, c) => cue.words.forEach((_, w) => order.push({ c, w })));
  for (const s of order) {
    const [, a, b] = word(s);
    const l = (a - view) * ZOOM, r = (b - view) * ZOOM, g = Math.min(grip, (r - l) / 3);
    if (px >= l - 2 && px <= r + 2) return { t, s, part: px < l + g ? "start" : px > r - g ? "end" : "body" };
  }
  return { t };
}

canvas.addEventListener("pointermove", (e) => {
  if (!drag) {
    const h = hit(e);
    canvas.style.cursor = h.s ? (h.part === "body" ? "grab" : "ew-resize") : "pointer";
    return;
  }
  const dt = (e.clientX - drag.x) / ZOOM;
  if (!drag.moved && Math.abs(e.clientX - drag.x) < 3) return;
  drag.moved = true;
  drag.tick = (drag.tick || 0) + 1;
  if (!drag.s) {
    view = Math.max(0, Math.min(drag.view - dt, info.duration - canvas.clientWidth / ZOOM));
    return;
  }
  const { part, start, end, s } = drag;
  const key = "drag-" + drag.id;
  lastEdit.at = lastEdit.key === key ? Date.now() : lastEdit.at; // one drag, one undo
  if (part === "start") setTimes(s, Math.min(start + dt, end - MIN), end, key);
  else if (part === "end") setTimes(s, start, end + dt, key);
  else {
    const p = neighbor(s, -1), n = neighbor(s, 1), len = end - start;
    const low = p ? word(p)[1] + MIN : 0, high = (n ? word(n)[2] - MIN : info.duration) - len;
    const at = Math.max(low, Math.min(start + dt, high));
    if (high >= low) setTimes(s, at, at + len, key);
  }
});
let drags = 0;
canvas.addEventListener("pointerdown", (e) => {
  if (e.button) return;
  commitTyping();
  const h = hit(e);
  canvas.setPointerCapture(e.pointerId);
  drag = { x: e.clientX, view, id: ++drags, ...h };
  if (h.s) {
    video.pause();
    select(h.s, { seek: false });
    [, drag.start, drag.end] = word(h.s);
  }
});
canvas.addEventListener("pointerup", () => {
  if (!drag) return;
  const { s, moved, t } = drag;
  drag = null;
  if (s) {
    if (moved) drawCues();
    if (word()) seekToWord();
  } else seekTo(moved ? view + canvas.clientWidth / ZOOM / 2 : t);
});
canvas.addEventListener("pointercancel", () => { drag = null; drawCues(); });
canvas.addEventListener("wheel", (e) => {
  e.preventDefault();
  video.pause();
  seekTo(playhead + (Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY) / ZOOM);
}, { passive: false });

// ---------------------------------------------------------------- save and export

const isDirty = () => JSON.stringify(doc) !== savedText;
let sayTimer, message = "";
function say(text) {
  message = text;
  clearTimeout(sayTimer);
  sayTimer = setTimeout(() => { message = ""; showStatus(); }, 6000);
  showStatus();
}
function showStatus() {
  $("status").textContent = message || (isDirty() ? "Unsaved changes" : `Saved in ${names.captions}`);
  $("undo").disabled = !undoStack.length;
  $("redo").disabled = !redoStack.length;
  $("save").disabled = !isDirty();
}

let names = {};
let base = null; // the version of the file these changes start from, null to overwrite it
function saveFailed(e) {
  if (e.status === 409) base = null;
  fail(e, "save");
}
function saved(res, text) {
  base = res.base;
  savedText = text;
  fail(null, "save");
  message = "";
  showStatus();
}
async function save() {
  commitTyping();
  if (!(await settled())) return;
  const text = JSON.stringify(doc);
  try {
    saved(await api("api/save", { doc, base }), text);
  } catch (e) { saveFailed(e); }
}

let exporting = false;
async function exportVideo() {
  if (exporting) { api("api/cancel", {}).catch(fail); return; }
  commitTyping();
  exporting = true;
  if (!(await settled())) { exporting = false; return; }
  const text = JSON.stringify(doc);
  try {
    saved(await api("api/export", { doc, base }), text);
  } catch (e) {
    exporting = false;
    return saveFailed(e);
  }
  video.pause();
  let s;
  do {
    try { s = await api("api/export"); } catch (e) { s = { state: "error", error: e.message }; }
    $("export").textContent = `Cancel, ${Math.floor((s.progress || 0) * 100)}%`;
    if (s.state === "running") await new Promise((r) => setTimeout(r, 300));
  } while (s.state === "running");
  exporting = false;
  $("export").textContent = "Export video";
  if (s.state === "done") say(`Exported to ${s.path}`);
  else if (s.state === "cancelled") say("Export cancelled");
  else fail(new Error(`The export failed. ${s.error}`), "export");
}
$("undo").addEventListener("click", undo);
$("redo").addEventListener("click", redo);
$("save").addEventListener("click", save);
$("export").addEventListener("click", exportVideo);
addEventListener("beforeunload", (e) => {
  if (!doc) return;
  commitTyping();
  if (isDirty() || pendingStyle) e.preventDefault();
});

addEventListener("keydown", (e) => {
  const mod = e.ctrlKey || e.metaKey, key = e.key.toLowerCase();
  const typing = e.target.matches("input[type=text], input[type=number], textarea");
  if (mod && key === "s") { e.preventDefault(); save(); }
  else if (mod && !typing && key === "z") { e.preventDefault(); e.shiftKey ? redo() : undo(); }
  else if (mod && !typing && key === "y") { e.preventDefault(); redo(); }
  else if (e.key === " " && !mod && !typing && !e.target.matches("button:not(.word), select, input[type=checkbox], input[type=color]")) {
    e.preventDefault();
    togglePlay();
  }
});
// a focused word would otherwise be clicked when Space is released
addEventListener("keyup", (e) => { if (e.key === " " && e.target.matches(".word")) e.preventDefault(); });

// ---------------------------------------------------------------- start

const MODE_NAMES = { color: "Changes color", box: "Colored box", pop: "Grows", fill: "Fills up" };
const ENTER_NAMES = { fade: "Fades in", rise: "Rises", none: "Appears" };

async function start() {
  const s = await api("api/state");
  info = s.video;
  doc = s.doc;
  presets = s.presets;
  envelope = s.envelope;
  names = s;
  savedText = s.unsaved ? "" : JSON.stringify(doc);
  base = s.base;
  document.title = `${info.name}, wordcaps editor`;
  $("file").textContent = info.name;
  $("file").title = info.name;
  $("export").title = `Save and write ${s.output}`;
  $("export").disabled = false;
  $("seek").max = info.duration;
  for (const p of presets) $("s-preset").add(new Option(p.name, p.name));
  for (const m of s.highlight_modes) $("s-mode").add(new Option(MODE_NAMES[m] || m, m));
  for (const m of s.enter_modes) $("s-enter").add(new Option(ENTER_NAMES[m] || m, m));
  fitStage();
  new ResizeObserver(fitStage).observe($("stage").parentElement);
  video.src = "video";
  await sendDoc();
  if (!style) return;
  drawCues();
  showTitle();
  showStatus();
  if (doc.cues.length) seekTo(cueStart(doc.cues[0]) + 0.12);
  requestAnimationFrame(frame);
}
start().catch((e) => { $("file").textContent = "Could not open the video"; fail(e); });
