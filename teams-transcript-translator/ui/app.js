"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const FAILED = Symbol("failed");
  const VIEWS = ["live", "history", "vocabulary", "participants"];
  const LANGUAGE_CODES = { English: "en", German: "de" };
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

  const store = {
    view: "live",
    running: false,
    editing: false,
    language: "English",
    region: null,
    preview: null,
    attendeeArea: false,
    entries: [],
    names: [],
    savedNames: "",
    status: "",
    pendingScan: false,
    editBaseText: "",
    editStartCount: 0,
    history: { items: null, selected: null, detail: null, tab: "both", loading: false },
    vocab: { requestId: 0, rows: [], language: "English", languageTouched: false, loaded: false },
  };

  const live = {
    rowById: new Map(),
    lastBlock: null,
    displayedSpeaker: "",
    following: true,
  };

  // Helpers

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? "" : value);
    }
    for (const child of children.flat()) {
      if (child !== null && child !== undefined && child !== false) node.append(child);
    }
    return node;
  }

  function icon(name) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", "icon");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", `#${name}`);
    svg.append(use);
    return svg;
  }

  function errorText(error) {
    if (!error) return "Unknown error.";
    if (typeof error === "string") return error;
    return error.message || String(error);
  }

  async function call(method, ...args) {
    try {
      return await window.pywebview.api[method](...args);
    } catch (error) {
      showError(errorText(error));
      return FAILED;
    }
  }

  function plural(count, word) {
    return `${count.toLocaleString("en-GB")} ${word}${count === 1 ? "" : "s"}`;
  }

  function initials(name) {
    const words = name.replace(/[^\p{L}\s'-]/gu, " ").trim().split(/\s+/).filter(Boolean);
    if (!words.length) return "?";
    const letters = words.length === 1 ? words[0].slice(0, 2) : words[0][0] + words[1][0];
    return letters.toUpperCase();
  }

  function hue(label) {
    // Chat headings carry the message time; the same person keeps one color.
    const name = label.replace(/(^|\s)\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp]\.?[Mm]\.?)?(?=\s|$)/g, " ").trim();
    let hash = 0;
    for (const char of name) hash = (hash * 31 + char.codePointAt(0)) % 360;
    return hash;
  }

  function formatDate(date, time) {
    const value = new Date(`${date}T${time || "00:00"}`);
    if (Number.isNaN(value.getTime())) return date;
    return value.toLocaleDateString("en-GB", {
      weekday: "long",
      day: "numeric",
      month: "long",
      year: "numeric",
    });
  }

  function formatShortDate(date) {
    const value = new Date(`${date}T00:00`);
    if (Number.isNaN(value.getTime())) return date;
    return value.toLocaleDateString("en-GB", {
      weekday: "short",
      day: "numeric",
      month: "short",
      year: "numeric",
    });
  }

  function debounce(fn, wait) {
    let timer = null;
    return (...args) => {
      clearTimeout(timer);
      timer = setTimeout(() => fn(...args), wait);
    };
  }

  function setBusy(button, busy) {
    button.disabled = busy;
    if (busy) button.setAttribute("aria-busy", "true");
    else button.removeAttribute("aria-busy");
  }

  // Status, toasts, dialog

  function setStatus(message) {
    if (!message || message === store.status) return;
    store.status = message;
    $("status-text").textContent = message;
    $("status-text").title = message;
  }

  function updateStatusMeta() {
    const lines = store.entries.filter((entry) => !entry.speaker).length;
    const parts = [];
    if (store.region) parts.push(`Area ${store.region[2]} × ${store.region[3]}`);
    parts.push(store.language);
    if (lines) parts.push(plural(lines, "line"));
    $("status-meta").textContent = parts.join(" · ");
  }

  function toast(message, { tone = "info", title = null, action = null, timeout = null } = {}) {
    const container = $("toasts");
    while (container.children.length >= 4) container.firstElementChild.remove();
    const close = () => node.remove();
    const node = el(
      "div",
      { class: `toast ${tone}`, role: tone === "error" ? "alert" : "status" },
      el("div", { class: "toast-body" }, title && el("strong", { text: title }), el("span", { text: message })),
      action &&
        el("button", {
          class: "btn",
          type: "button",
          text: action.label,
          onclick: () => {
            close();
            action.run();
          },
        }),
      el(
        "button",
        { class: "toast-close", type: "button", "aria-label": "Dismiss notification", onclick: close },
        icon("i-x"),
      ),
    );
    container.append(node);
    const duration = timeout ?? (tone === "error" ? null : action ? 8000 : 4500);
    if (duration) setTimeout(close, duration);
  }

  function showError(message, title = "Something went wrong") {
    toast(message, { tone: "error", title });
  }

  function confirmDialog(title, body, confirmLabel) {
    const dialog = $("confirm-dialog");
    $("confirm-title").textContent = title;
    $("confirm-body").textContent = body;
    $("confirm-ok").textContent = confirmLabel;
    dialog.returnValue = "";
    dialog.showModal();
    $("confirm-cancel").focus();
    return new Promise((resolve) => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true });
    });
  }

  // Navigation

  function showView(name) {
    if (!VIEWS.includes(name)) return;
    store.view = name;
    for (const button of document.querySelectorAll(".nav-item")) {
      if (button.dataset.view === name) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    }
    for (const view of VIEWS) $(`view-${view}`).hidden = view !== name;
    if (name === "history" && store.history.items === null) loadHistory();
    if (name === "vocabulary") openVocabulary();
    if (name === "live" && live.following) scrollToLatest(false);
  }

  // Snapshot from Python

  function applySnapshot(snapshot) {
    store.running = snapshot.running;
    store.language = snapshot.language;
    store.region = snapshot.region;
    store.attendeeArea = snapshot.attendee_area;
    store.entries = snapshot.entries;
    if (!snapshot.editing && store.editing) closeEditor();
    store.names = snapshot.names;
    if (!namesDirty()) setNamesEditor(snapshot.names);
    for (const radio of document.querySelectorAll('input[name="language"]')) {
      radio.checked = radio.value === store.language;
    }
    if (!store.vocab.languageTouched) setVocabLanguage(store.language);
    renderTranscript();
    updateLiveControls();
    updateNamesBadge();
  }

  // Live view

  function updateLiveControls() {
    const startButton = $("start-btn");
    const hasEntries = store.entries.length > 0;

    startButton.classList.toggle("primary", !store.running);
    startButton.classList.toggle("danger", store.running);
    startButton.replaceChildren(
      icon(store.running ? "i-stop" : "i-play"),
      el("span", { text: store.running ? "Stop" : "Start" }),
    );
    startButton.title = store.running ? "Stop and save (⌘↩)" : store.region ? "Start (⌘↩)" : "Select the transcript area first";
    if (!startButton.hasAttribute("aria-busy")) startButton.disabled = !store.running && !store.region;

    $("area-label").textContent = store.region ? `${store.region[2]} × ${store.region[3]}` : "Select area";
    $("area-btn").setAttribute(
      "aria-label",
      store.region
        ? `Change transcript area, currently ${store.region[2]} by ${store.region[3]} points`
        : "Select transcript area",
    );
    const thumb = $("area-thumb");
    if (store.preview) thumb.replaceChildren(el("img", { src: store.preview, alt: "", width: 34, height: 22 }));
    else thumb.replaceChildren(icon("i-area"));

    const editButton = $("edit-btn");
    editButton.disabled = store.editing || !hasEntries;
    editButton.setAttribute("aria-pressed", String(store.editing));

    const runState = $("run-state");
    const runLabel = store.editing ? "Editing" : store.running ? "Recording" : store.region ? "Ready" : "Setup";
    runState.textContent = runLabel;
    runState.dataset.state = store.editing ? "editing" : store.running ? "recording" : store.region ? "ready" : "idle";
    $("nav-rec").hidden = !store.running;

    $("editor").hidden = !store.editing;
    $("transcript").hidden = store.editing || !hasEntries;
    $("live-empty").hidden = store.editing || hasEntries;
    $("onboarding").hidden = store.running;
    $("listening").hidden = !store.running;
    if (store.editing || !hasEntries) $("jump-latest").hidden = true;

    const areaStep = $("step-area");
    const startStep = $("step-start");
    areaStep.dataset.done = String(Boolean(store.region));
    areaStep.dataset.current = String(!store.region);
    startStep.dataset.current = String(Boolean(store.region));
    $("step-start-btn").disabled = !store.region;
    $("step-area-btn").querySelector("span").textContent = store.region ? "Change area" : "Select area";
    $("step-language-value").textContent = store.language;
    const preview = $("area-preview");
    preview.hidden = !store.preview;
    if (store.preview) preview.src = store.preview;

    $("source-head").textContent = `Original · ${store.language}`;
    $("vocab-blocked").hidden = !store.running;
    $("vocab-card").hidden = store.running;
    updateEditorNote();
    updateStatusMeta();
  }

  function startBlock(parent, speaker) {
    const avatar = speaker
      ? el("span", { class: "avatar", style: `--hue: ${hue(speaker)}`, "aria-hidden": "true", text: initials(speaker) })
      : el("span", { class: "avatar unknown", "aria-hidden": "true", text: "?" });
    const rows = el("div", { class: "rows" });
    const section = el(
      "section",
      { class: "block" },
      el("h2", { class: "speaker" }, avatar, el("span", { class: "speaker-name", text: speaker || "Unknown speaker" })),
      rows,
    );
    parent.append(section);
    live.lastBlock = { section, rows };
  }

  function fillRow(row, entry) {
    const [source, translation] = row.children;
    source.textContent = entry.source;
    translation.textContent = entry.translation || "Translating…";
    translation.classList.toggle("pending", !entry.translation);
  }

  function buildRow(entry) {
    const row = el(
      "div",
      { class: "row" },
      el("p", { class: "src", lang: LANGUAGE_CODES[store.language] || "en" }),
      el("p", { class: "tr", lang: "sk" }),
    );
    fillRow(row, entry);
    return row;
  }

  function appendEntry(parent, entry, fresh) {
    if (entry.speaker) {
      startBlock(parent, entry.source);
      live.displayedSpeaker = entry.source;
      return;
    }
    const context = entry.context || "";
    if (!live.lastBlock || (context && context !== live.displayedSpeaker)) {
      startBlock(parent, context);
      live.displayedSpeaker = context;
    }
    const row = buildRow(entry);
    if (fresh) row.classList.add("fresh");
    live.lastBlock.rows.append(row);
    live.rowById.set(entry.id, row);
  }

  function renderTranscript() {
    const container = $("transcript-blocks");
    live.rowById.clear();
    live.lastBlock = null;
    live.displayedSpeaker = "";
    const fragment = document.createDocumentFragment();
    for (const entry of store.entries) appendEntry(fragment, entry, false);
    container.replaceChildren(fragment);
    afterTranscriptChange();
  }

  function afterTranscriptChange() {
    updateStatusMeta();
    if (live.following) scrollToLatest(false);
  }

  function upsertEntry(entry) {
    let index = -1;
    for (let position = store.entries.length - 1; position >= 0; position -= 1) {
      if (store.entries[position].id === entry.id) {
        index = position;
        break;
      }
    }
    if (index === -1) {
      store.entries.push(entry);
      if (store.entries.length === 1) updateLiveControls();
      if (store.editing) {
        updateEditorNote();
        return;
      }
      appendEntry($("transcript-blocks"), entry, true);
      afterTranscriptChange();
      return;
    }
    const previous = store.entries[index];
    store.entries[index] = entry;
    if (store.editing) return;
    const structureChanged =
      previous.speaker !== entry.speaker ||
      previous.context !== entry.context ||
      (entry.speaker && previous.source !== entry.source);
    const row = live.rowById.get(entry.id);
    if (structureChanged || (!entry.speaker && !row)) {
      renderTranscript();
      return;
    }
    if (row) fillRow(row, entry);
    afterTranscriptChange();
  }

  function scrollToLatest(smooth) {
    const transcript = $("transcript");
    transcript.scrollTo({
      top: transcript.scrollHeight,
      behavior: smooth && !reducedMotion.matches ? "smooth" : "auto",
    });
  }

  function onTranscriptScroll() {
    const transcript = $("transcript");
    const distance = transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight;
    live.following = distance < 48;
    $("jump-latest").hidden = live.following || store.editing || !store.entries.length;
  }

  function setLayout(layout) {
    const transcript = $("transcript");
    transcript.classList.remove("layout-both", "layout-translation", "layout-original");
    transcript.classList.add(`layout-${layout}`);
  }

  let runBusy = false;
  let editBusy = false;
  let vocabRequestCounter = 0;

  async function toggleRun() {
    if (runBusy || editBusy) return;
    if (!store.running && !store.region) {
      selectArea("transcript");
      return;
    }
    runBusy = true;
    const button = $("start-btn");
    setBusy(button, true);
    try {
      const draft = store.editing ? $("editor-text").value : null;
      if (store.running) {
        setStatus("Stopping and saving…");
        const result = await call("stop", draft);
        if (result === FAILED) return;
        applySnapshot(result.snapshot);
        if (result.errors.length) showError(result.errors.join(" "), result.message);
        else toast(result.message, { tone: "success" });
        setStatus(result.message);
      } else {
        const snapshot = await call("start", draft);
        if (snapshot === FAILED) return;
        live.following = true;
        applySnapshot(snapshot);
        setStatus("Starting OCR…");
      }
    } finally {
      runBusy = false;
      setBusy(button, false);
      updateLiveControls();
    }
  }

  async function selectArea(kind) {
    setStatus(
      kind === "attendees"
        ? "Drag over the attendee list. Press Esc to cancel."
        : "Drag over the Teams transcript. Press Esc to cancel.",
    );
    await call("select_area", kind);
  }

  async function changeLanguage(language) {
    const result = await call("set_language", language);
    if (result === FAILED) {
      for (const radio of document.querySelectorAll('input[name="language"]')) {
        radio.checked = radio.value === store.language;
      }
      return;
    }
    store.language = result;
    if (!store.vocab.languageTouched) setVocabLanguage(result);
    setStatus(`Meeting language: ${result}`);
    updateLiveControls();
  }

  // Editing

  const syncDraft = debounce((text) => {
    if (store.editing) window.pywebview.api.set_edit_draft(text).catch(() => {});
  }, 400);

  function updateEditorNote() {
    const note = $("editor-live-note");
    if (!store.editing) {
      note.textContent = "";
      return;
    }
    const added = store.entries.length - store.editStartCount;
    if (store.running) {
      note.textContent = added > 0
        ? `OCR is still running: ${plural(added, "new line")} will appear after you apply.`
        : "OCR is still running. New text appears after you apply.";
    } else {
      note.textContent = "";
    }
  }

  async function beginEdit() {
    if (editBusy || store.editing || !store.entries.length) return;
    editBusy = true;
    let text;
    try {
      text = await call("begin_edit");
    } finally {
      editBusy = false;
    }
    if (text === FAILED) return;
    store.editing = true;
    store.editBaseText = text;
    store.editStartCount = store.entries.length;
    const editor = $("editor-text");
    editor.value = text;
    updateLiveControls();
    editor.focus();
    editor.setSelectionRange(text.length, text.length);
    editor.scrollTop = editor.scrollHeight;
    setStatus("Editing. Apply edits to keep your corrections.");
  }

  function closeEditor() {
    store.editing = false;
    store.editBaseText = "";
    $("editor-text").value = "";
  }

  async function applyEdit() {
    if (editBusy || runBusy || !store.editing) return;
    editBusy = true;
    const button = $("edit-apply");
    setBusy(button, true);
    try {
      const result = await call("apply_edit", $("editor-text").value);
      if (result === FAILED) return;
      closeEditor();
      live.following = true;
      applySnapshot(result.snapshot);
      if (result.error) showError(result.error, "Edits not saved");
      setStatus(result.message);
      $("edit-btn").focus();
    } finally {
      editBusy = false;
      setBusy(button, false);
    }
  }

  async function cancelEdit() {
    if (editBusy || runBusy || !store.editing) return;
    if ($("editor-text").value !== store.editBaseText) {
      const discard = await confirmDialog(
        "Discard your edits?",
        "Your corrections will be lost. Text scanned while you were editing is kept.",
        "Discard edits",
      );
      if (!discard) {
        $("editor-text").focus();
        return;
      }
    }
    const snapshot = await call("cancel_edit");
    if (snapshot === FAILED) return;
    closeEditor();
    applySnapshot(snapshot);
    setStatus("Edits discarded.");
    $("edit-btn").focus();
  }

  // History

  async function loadHistory() {
    const container = $("history-items");
    store.history.loading = true;
    container.setAttribute("aria-busy", "true");
    if (store.history.items === null) {
      container.replaceChildren(el("p", { class: "table-state", text: "Loading transcripts…" }));
    }
    const items = await call("list_transcripts");
    store.history.loading = false;
    container.setAttribute("aria-busy", "false");
    if (items === FAILED) {
      container.replaceChildren(
        el(
          "div",
          { class: "table-state", role: "alert" },
          el("strong", { text: "Couldn't load transcripts" }),
          el("button", { class: "btn", type: "button", text: "Try again", onclick: loadHistory }),
        ),
      );
      return;
    }
    store.history.items = items;
    renderHistoryList();
    populateSessions();
    if (!store.history.selected) renderHistoryDetail();
  }

  function historyMatches(item, query) {
    if (!query) return true;
    const haystack = [item.date, item.time, formatDate(item.date, item.time), ...item.speakers].join(" ").toLowerCase();
    return query
      .toLowerCase()
      .split(/\s+/)
      .every((word) => haystack.includes(word));
  }

  function renderHistoryList() {
    const container = $("history-items");
    const items = store.history.items || [];
    const query = $("history-search").value.trim();
    const matches = items.filter((item) => historyMatches(item, query));

    if (!items.length) {
      container.replaceChildren(
        el(
          "div",
          { class: "table-state" },
          el("strong", { text: "No saved transcripts yet" }),
          el("span", { text: "Press Stop after a meeting to save one." }),
        ),
      );
      return;
    }
    if (!matches.length) {
      container.replaceChildren(
        el(
          "div",
          { class: "table-state" },
          el("strong", { text: "No matches" }),
          el("span", { text: `No transcript matches “${query}”.` }),
          el("button", {
            class: "btn",
            type: "button",
            text: "Clear search",
            onclick: () => {
              $("history-search").value = "";
              renderHistoryList();
              $("history-search").focus();
            },
          }),
        ),
      );
      return;
    }

    const fragment = document.createDocumentFragment();
    let currentDate = null;
    let list = null;
    for (const item of matches) {
      if (item.date !== currentDate) {
        currentDate = item.date;
        fragment.append(el("h2", { class: "history-group", text: formatDate(item.date) }));
        list = el("ul");
        fragment.append(list);
      }
      const speakers = item.speakers.length ? item.speakers.join(", ") : "No speakers recognised";
      list.append(
        el(
          "li",
          {},
          el(
            "button",
            {
              class: "history-item",
              type: "button",
              "data-label": item.label,
              "aria-current": item.label === store.history.selected ? "true" : null,
              onclick: () => selectTranscript(item.label),
            },
            el(
              "span",
              { class: "history-item-top" },
              el("span", { text: item.time || "—" }),
              el("span", { class: "meta", text: plural(item.lines, "line") }),
              item.has_notes && el("span", { class: "notes-flag", text: "Notes" }),
            ),
            el("span", { class: "history-item-speakers", text: speakers }),
          ),
        ),
      );
    }
    container.replaceChildren(fragment);
  }

  async function selectTranscript(label) {
    store.history.selected = label;
    store.history.detail = null;
    for (const button of document.querySelectorAll(".history-item")) {
      if (button.dataset.label === label) button.setAttribute("aria-current", "true");
      else button.removeAttribute("aria-current");
    }
    const detail = $("history-detail");
    detail.setAttribute("aria-busy", "true");
    detail.replaceChildren(el("div", { class: "empty-state small", role: "status" }, el("p", { text: "Loading transcript…" })));
    const data = await call("get_transcript", label);
    detail.setAttribute("aria-busy", "false");
    if (store.history.selected !== label) return;
    if (data === FAILED) {
      detail.replaceChildren(
        el(
          "div",
          { class: "empty-state small", role: "alert" },
          el("h2", { text: "Couldn't open this transcript" }),
          el("button", { class: "btn", type: "button", text: "Try again", onclick: () => selectTranscript(label) }),
        ),
      );
      return;
    }
    store.history.detail = data;
    renderHistoryDetail();
  }

  const HISTORY_TABS = [
    { id: "both", label: "Side by side" },
    { id: "translation", label: "Slovak" },
    { id: "original", label: "Original" },
    { id: "notes", label: "Meeting notes" },
  ];

  function renderHistoryDetail() {
    const detail = $("history-detail");
    const data = store.history.detail;
    if (!data) {
      detail.replaceChildren(
        el(
          "div",
          { class: "empty-state small" },
          el("h2", { text: store.history.items?.length ? "Select a transcript" : "Nothing here yet" }),
          el("p", {
            text: store.history.items?.length
              ? "Pick a meeting on the left to read it."
              : "Saved meetings appear here after you press Stop.",
          }),
        ),
      );
      return;
    }

    const { summary } = data;
    const tabs = HISTORY_TABS.map((tab) =>
      el("button", {
        class: "tab",
        type: "button",
        role: "tab",
        id: `tab-${tab.id}`,
        "aria-selected": String(tab.id === store.history.tab),
        "aria-controls": "history-panel",
        tabindex: tab.id === store.history.tab ? "0" : "-1",
        text: tab.label,
        onclick: () => selectHistoryTab(tab.id, true),
      }),
    );
    const tabList = el("div", { class: "tabs", role: "tablist", "aria-label": "Transcript view" }, tabs);
    tabList.addEventListener("keydown", onTabKeydown);

    const head = el(
      "div",
      { class: "detail-head" },
      el(
        "div",
        { class: "title-row" },
        el("h2", { text: `${formatDate(summary.date, summary.time)} · ${summary.time}` }),
        el("span", { class: "toolbar-spacer" }),
        el(
          "div",
          { class: "detail-actions" },
          el(
            "button",
            { class: "btn", type: "button", onclick: () => openVocabularyFor(summary.label) },
            icon("i-book"),
            el("span", { text: "Review words" }),
          ),
          el(
            "button",
            { class: "btn", type: "button", onclick: () => call("reveal_transcript", summary.label) },
            icon("i-reveal"),
            el("span", { text: "Show in Finder" }),
          ),
        ),
      ),
      el("p", {
        class: "field-hint",
        text: `${plural(summary.lines, "line")} · ${plural(summary.speakers.length, "speaker")}`,
      }),
      summary.speakers.length
        ? el(
            "ul",
            { class: "chips", "aria-label": "Speakers" },
            summary.speakers.map((speaker) => el("li", { class: "chip", text: speaker })),
          )
        : null,
      tabList,
    );
    const panel = el("div", {
      class: "tab-panel",
      id: "history-panel",
      role: "tabpanel",
      tabindex: "0",
      "aria-labelledby": `tab-${store.history.tab}`,
    });
    detail.replaceChildren(head, panel);
    renderHistoryPanel();
  }

  function selectHistoryTab(id, focus) {
    store.history.tab = id;
    for (const tab of document.querySelectorAll("#history-detail .tab")) {
      const selected = tab.id === `tab-${id}`;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
      if (selected && focus) tab.focus();
    }
    $("history-panel").setAttribute("aria-labelledby", `tab-${id}`);
    renderHistoryPanel();
  }

  function onTabKeydown(event) {
    const ids = HISTORY_TABS.map((tab) => tab.id);
    const index = ids.indexOf(store.history.tab);
    let next = null;
    if (event.key === "ArrowRight") next = ids[(index + 1) % ids.length];
    else if (event.key === "ArrowLeft") next = ids[(index - 1 + ids.length) % ids.length];
    else if (event.key === "Home") next = ids[0];
    else if (event.key === "End") next = ids[ids.length - 1];
    if (next) {
      event.preventDefault();
      selectHistoryTab(next, true);
    }
  }

  function historyBlock(speaker, rows) {
    const avatar = speaker
      ? el("span", { class: "avatar", style: `--hue: ${hue(speaker)}`, "aria-hidden": "true", text: initials(speaker) })
      : el("span", { class: "avatar unknown", "aria-hidden": "true", text: "?" });
    return el(
      "section",
      { class: "block" },
      el("h3", { class: "speaker" }, avatar, el("span", { class: "speaker-name", text: speaker || "Unknown speaker" })),
      el("div", { class: "rows" }, rows),
    );
  }

  function singleColumn(blocks, field, lang) {
    return blocks.map((block) =>
      historyBlock(
        block.speaker,
        block.lines.map((line) => el("div", { class: "row" }, el("p", { class: field, lang, text: line }))),
      ),
    );
  }

  function renderHistoryPanel() {
    const panel = $("history-panel");
    const data = store.history.detail;
    if (!panel || !data) return;
    const tab = store.history.tab;
    panel.scrollTop = 0;

    if (tab === "notes") {
      panel.className = "tab-panel";
      panel.replaceChildren(
        data.notes
          ? renderMarkdown(data.notes)
          : el(
              "div",
              { class: "empty-state small" },
              el("h3", { text: "No meeting notes" }),
              el("p", { text: "Notes are created in the background after Stop when meeting notes are enabled." }),
            ),
      );
      return;
    }

    const original = data.original;
    const translation = data.translation;
    const sourceLang = "en";
    if (tab === "translation" || tab === "original") {
      const blocks = tab === "translation" ? translation : original;
      panel.className = `tab-panel transcript-static layout-${tab}`;
      panel.replaceChildren(
        ...(blocks.length
          ? singleColumn(blocks, tab === "translation" ? "tr" : "src", tab === "translation" ? "sk" : sourceLang)
          : [el("div", { class: "empty-state small" }, el("p", { text: "This file is empty." }))]),
      );
      return;
    }

    panel.className = "tab-panel transcript-static layout-both";
    const heads = el(
      "div",
      { class: "column-heads", "aria-hidden": "true" },
      el("span", { class: "src", text: "Original" }),
      el("span", { class: "tr", text: "Slovak" }),
    );
    if (original.length === translation.length) {
      const blocks = original.map((block, index) => {
        const other = translation[index].lines;
        const count = Math.max(block.lines.length, other.length);
        const rows = [];
        for (let line = 0; line < count; line += 1) {
          rows.push(
            el(
              "div",
              { class: "row" },
              el("p", { class: "src", lang: sourceLang, text: block.lines[line] || "" }),
              el("p", { class: "tr", lang: "sk", text: other[line] || "" }),
            ),
          );
        }
        return historyBlock(block.speaker, rows);
      });
      panel.replaceChildren(heads, ...blocks);
      return;
    }
    panel.replaceChildren(
      heads,
      el(
        "div",
        { class: "columns" },
        el("div", {}, singleColumn(original, "src", sourceLang)),
        el("div", {}, singleColumn(translation, "tr", "sk")),
      ),
    );
  }

  function renderInline(text) {
    const nodes = [];
    const pattern = /(\*\*[^*]+\*\*|`[^`]+`|_[^_]+_)/g;
    let last = 0;
    for (const match of text.matchAll(pattern)) {
      if (match.index > last) nodes.push(text.slice(last, match.index));
      const token = match[0];
      if (token.startsWith("**")) nodes.push(el("strong", { text: token.slice(2, -2) }));
      else if (token.startsWith("`")) nodes.push(el("code", { text: token.slice(1, -1) }));
      else nodes.push(el("em", { class: "muted", text: token.slice(1, -1) }));
      last = match.index + token.length;
    }
    if (last < text.length) nodes.push(text.slice(last));
    return nodes;
  }

  function renderMarkdown(text) {
    const root = el("div", { class: "notes" });
    let list = null;
    for (const raw of text.split("\n")) {
      const line = raw.trimEnd();
      if (!line.trim()) {
        list = null;
        continue;
      }
      const heading = line.match(/^(#{1,3})\s+(.*)$/);
      const item = line.match(/^\s*[-*]\s+(.*)$/);
      if (heading) {
        list = null;
        root.append(el(`h${heading[1].length + 2}`, {}, renderInline(heading[2])));
      } else if (item) {
        if (!list) {
          list = el("ul");
          root.append(list);
        }
        list.append(el("li", {}, renderInline(item[1])));
      } else {
        list = null;
        root.append(el("p", {}, renderInline(line)));
      }
    }
    return root;
  }

  // Vocabulary

  function populateSessions() {
    const select = $("vocab-session");
    const current = select.value;
    const options = [el("option", { value: "", text: "Current session" })];
    for (const item of store.history.items || []) {
      const speakers = item.speakers.slice(0, 2).join(", ");
      const label = `${formatShortDate(item.date)} · ${item.time}${speakers ? ` · ${speakers}` : ""}`;
      options.push(el("option", { value: item.label, text: label }));
    }
    select.replaceChildren(...options);
    if ([...select.options].some((option) => option.value === current)) select.value = current;
  }

  function setVocabLanguage(language) {
    store.vocab.language = language;
    for (const radio of document.querySelectorAll('input[name="vocab-language"]')) {
      radio.checked = radio.value === language;
    }
  }

  async function openVocabulary() {
    if (store.history.items === null) await loadHistory();
    if (!store.vocab.loaded) {
      if (!store.entries.length && store.history.items?.length && !$("vocab-session").value) {
        $("vocab-session").value = store.history.items[0].label;
      }
      loadVocabulary();
    }
  }

  async function openVocabularyFor(label) {
    showView("vocabulary");
    if (store.history.items === null) await loadHistory();
    $("vocab-session").value = label;
    loadVocabulary();
  }

  function setVocabState(...children) {
    $("vocab-state").replaceChildren(...children);
  }

  async function loadVocabulary() {
    if (store.running) {
      updateLiveControls();
      return;
    }
    store.vocab.loaded = true;
    const session = $("vocab-session").value || null;
    const language = store.vocab.language;
    const refresh = $("vocab-refresh");
    setBusy(refresh, true);
    store.vocab.rows = [];
    // Translation events can arrive before load_vocabulary returns, so the id is chosen here.
    const requestId = ++vocabRequestCounter;
    store.vocab.requestId = requestId;
    renderVocabRows();
    updateVocabSummary();
    $("vocab-card").setAttribute("aria-busy", "true");
    setVocabState(el("span", { text: "Finding frequent words…" }));
    let result;
    try {
      result = await call("load_vocabulary", session, language, requestId);
    } finally {
      setBusy(refresh, false);
      $("vocab-card").setAttribute("aria-busy", "false");
    }
    if (requestId !== store.vocab.requestId) return;
    if (result === FAILED) {
      setVocabState(
        el("strong", { text: "Couldn't load the words" }),
        el("span", { text: "Check the notification for details." }),
        el("button", { class: "btn", type: "button", text: "Try again", onclick: loadVocabulary }),
      );
      updateVocabSummary();
      return;
    }
    store.vocab.rows = result.rows.map((row) => ({ ...row, selected: false }));
    renderVocabRows();
    if (!store.vocab.rows.length) {
      setVocabState(
        el("strong", { text: "No new words" }),
        el("span", {
          text: session
            ? "You already know every frequent word in this session."
            : "The current session has no new words yet. Pick a saved session above.",
        }),
      );
    } else {
      setVocabState();
    }
    updateVocabSummary();
  }

  function renderVocabRows() {
    const tbody = $("vocab-rows");
    const rows = store.vocab.rows;
    const max = Math.max(1, ...rows.map((row) => row.count));
    const lang = LANGUAGE_CODES[store.vocab.language] || "en";
    tbody.replaceChildren(
      ...rows.map((row, index) => {
        const checkbox = el("input", {
          type: "checkbox",
          id: `word-${index}`,
          "aria-label": `Select “${row.word}”`,
          onchange: (event) => {
            row.selected = event.target.checked;
            event.target.closest("tr").setAttribute("aria-selected", String(row.selected));
            updateVocabSummary();
          },
        });
        checkbox.checked = row.selected;
        const translation = row.translation
          ? el("td", { lang: "sk", text: row.translation })
          : el("td", {}, el("span", { class: "pending-text", text: "Translating…" }));
        const tr = el(
          "tr",
          {
            "aria-selected": String(row.selected),
            onclick: (event) => {
              if (event.target === checkbox) return;
              checkbox.click();
            },
          },
          el("td", {}, checkbox),
          el("td", { class: "word", lang }, el("label", { for: `word-${index}`, text: row.word })),
          el(
            "td",
            {},
            el(
              "span",
              { class: "count" },
              el("span", { text: String(row.count) }),
              el("span", { class: "count-bar", "aria-hidden": "true" }, el("span", { style: `width: ${(row.count / max) * 100}%` })),
            ),
          ),
          translation,
        );
        return tr;
      }),
    );
    $("vocab-table").hidden = !rows.length;
  }

  function updateVocabSummary() {
    const rows = store.vocab.rows;
    const selected = rows.filter((row) => row.selected).length;
    const all = $("vocab-all");
    all.checked = rows.length > 0 && selected === rows.length;
    all.indeterminate = selected > 0 && selected < rows.length;
    all.disabled = !rows.length;
    $("mark-known").disabled = !selected;
    $("mark-known-label").textContent = selected ? `Mark ${selected} as known` : "Mark as known";
    $("vocab-summary").textContent = rows.length
      ? `${plural(rows.length, "word")} · ${store.vocab.language} → Slovak${selected ? ` · ${selected} selected` : ""}`
      : "";
  }

  async function markKnown() {
    const language = store.vocab.language;
    const words = store.vocab.rows.filter((row) => row.selected).map((row) => row.word);
    if (!words.length) return;
    const button = $("mark-known");
    setBusy(button, true);
    const count = await call("mark_known", language, words);
    setBusy(button, false);
    if (count === FAILED) {
      updateVocabSummary();
      return;
    }
    toast(`${plural(words.length, "word")} marked as known.`, {
      tone: "success",
      action: {
        label: "Undo",
        run: async () => {
          const restored = await call("unmark_known", language, words);
          if (restored === FAILED) return;
          setStatus(`${plural(restored, "word")} restored.`);
          loadVocabulary();
        },
      },
    });
    await loadVocabulary();
    ($("vocab-all").disabled ? $("vocab-refresh") : $("vocab-all")).focus();
  }

  function onVocabularyEvent(payload) {
    if (payload.request_id !== store.vocab.requestId) return;
    if (payload.type === "vocabulary-row") {
      const row = store.vocab.rows[payload.index];
      if (!row) return;
      row.translation = payload.translation;
      const cell = $("vocab-rows").children[payload.index]?.lastElementChild;
      if (cell) {
        cell.replaceChildren(payload.translation);
        cell.lang = "sk";
      }
    } else if (payload.type === "vocabulary-done") {
      setStatus("Words translated.");
    } else if (payload.type === "vocabulary-error") {
      showError(payload.message, "Translating words failed");
    }
  }

  // Participants

  function normalizedNames(text) {
    const seen = new Set();
    const names = [];
    for (const line of text.split("\n")) {
      const name = line.trim();
      const key = name.toLocaleLowerCase();
      if (!name || name.startsWith("#") || seen.has(key)) continue;
      seen.add(key);
      names.push(name);
    }
    return names;
  }

  function sortedNamesText(names) {
    return [...names].sort((a, b) => a.localeCompare(b, "en", { sensitivity: "base" })).join("\n");
  }

  function namesDirty() {
    const editor = $("names-editor");
    return sortedNamesText(normalizedNames(editor.value)) !== store.savedNames;
  }

  function setNamesEditor(names) {
    store.savedNames = sortedNamesText(names);
    $("names-editor").value = store.savedNames;
    updateNamesState();
  }

  function updateNamesState() {
    const dirty = namesDirty();
    const count = normalizedNames($("names-editor").value).length;
    $("names-count").textContent = plural(count, "name");
    $("names-dirty").hidden = !dirty;
    $("names-save").disabled = !dirty;
    $("names-revert").disabled = !dirty;
  }

  function updateNamesBadge() {
    const badge = $("nav-names-count");
    badge.textContent = String(store.names.length);
    badge.setAttribute("aria-label", plural(store.names.length, "participant"));
  }

  async function saveNames(event) {
    event?.preventDefault();
    if (!namesDirty()) return;
    const button = $("names-save");
    setBusy(button, true);
    const result = await call("save_participants", $("names-editor").value);
    setBusy(button, false);
    if (result === FAILED) {
      updateNamesState();
      return;
    }
    store.names = result.names;
    setNamesEditor(result.names);
    updateNamesBadge();
    setStatus(result.message);
    toast(result.message, { tone: "success" });
  }

  async function scanAttendees() {
    const button = $("scan-attendees");
    const output = $("scan-result");
    setBusy(button, true);
    output.textContent = "Scanning attendees…";
    const result = await call("scan_attendees", $("names-editor").value);
    setBusy(button, false);
    if (result === FAILED) {
      output.textContent = "The attendee scan failed.";
      return;
    }
    if (result.needs_area) {
      store.pendingScan = true;
      output.textContent = "Drag over the attendee list. Press Esc to cancel.";
      selectArea("attendees");
      return;
    }
    if (result.found.length) {
      store.names = result.names;
      setNamesEditor(result.names);
      updateNamesBadge();
      output.textContent = `Added ${result.found.length}: ${result.found.join(", ")}. ${result.message}`;
    } else {
      output.textContent = "No new attendees found. Scroll the list and scan again.";
    }
    setStatus(output.textContent);
  }

  // Events from Python

  function onEvent(payload) {
    switch (payload.type) {
      case "status":
        setStatus(payload.message);
        break;
      case "error":
        showError(payload.message);
        break;
      case "reset":
        store.entries = [];
        live.following = true;
        renderTranscript();
        updateLiveControls();
        break;
      case "upsert":
        upsertEntry(payload.entry);
        break;
      case "sync":
        applySnapshot(payload.snapshot);
        break;
      case "capture-error":
        applySnapshot(payload.snapshot);
        showError(`${payload.message} ${payload.stop.errors.join(" ")}`.trim(), "Transcription stopped");
        setStatus(payload.stop.message);
        break;
      case "area":
        onArea(payload);
        break;
      case "area-cancelled":
        setStatus("Area selection cancelled.");
        if (payload.kind === "attendees" && store.pendingScan) {
          store.pendingScan = false;
          $("scan-result").textContent = "";
        }
        break;
      case "vocabulary-row":
      case "vocabulary-done":
      case "vocabulary-error":
        onVocabularyEvent(payload);
        break;
      default:
        break;
    }
  }

  function onArea(payload) {
    if (payload.kind === "attendees") {
      store.attendeeArea = true;
      setStatus("Attendee area selected.");
      if (store.pendingScan) {
        store.pendingScan = false;
        scanAttendees();
      }
      return;
    }
    store.region = payload.region;
    store.preview = payload.preview || null;
    const warning = $("area-preview-error");
    warning.hidden = !payload.preview_error;
    warning.textContent = payload.preview_error || "";
    if (payload.preview_error) showError(payload.preview_error, "Can't capture the screen");
    setStatus(`Area selected: ${payload.region[2]} × ${payload.region[3]}. ${store.running ? "Reading the new area." : "Ready to start."}`);
    updateLiveControls();
    if (store.view === "live") {
      const target = store.running ? $("area-btn") : $("start-btn");
      target.focus();
    }
  }

  // Wiring

  function bind() {
    for (const button of document.querySelectorAll(".nav-item")) {
      button.addEventListener("click", () => showView(button.dataset.view));
    }
    for (const radio of document.querySelectorAll('input[name="language"]')) {
      radio.addEventListener("change", () => changeLanguage(radio.value));
    }
    for (const radio of document.querySelectorAll('input[name="layout"]')) {
      radio.addEventListener("change", () => setLayout(radio.value));
    }
    for (const radio of document.querySelectorAll('input[name="vocab-language"]')) {
      radio.addEventListener("change", () => {
        store.vocab.languageTouched = true;
        setVocabLanguage(radio.value);
        loadVocabulary();
      });
    }

    $("area-btn").addEventListener("click", () => selectArea("transcript"));
    $("step-area-btn").addEventListener("click", () => selectArea("transcript"));
    $("start-btn").addEventListener("click", toggleRun);
    $("step-start-btn").addEventListener("click", toggleRun);
    $("edit-btn").addEventListener("click", beginEdit);
    $("edit-apply").addEventListener("click", applyEdit);
    $("edit-cancel").addEventListener("click", cancelEdit);
    $("editor-text").addEventListener("input", (event) => syncDraft(event.target.value));
    $("editor-text").addEventListener("blur", (event) => {
      if (store.editing) window.pywebview.api.set_edit_draft(event.target.value).catch(() => {});
    });
    $("transcript").addEventListener("scroll", onTranscriptScroll, { passive: true });
    $("jump-latest").addEventListener("click", () => {
      live.following = true;
      scrollToLatest(true);
      $("jump-latest").hidden = true;
      $("transcript").focus();
    });

    $("open-folder").addEventListener("click", () => call("open_transcripts_folder"));
    $("history-refresh").addEventListener("click", async () => {
      const button = $("history-refresh");
      setBusy(button, true);
      await loadHistory();
      setBusy(button, false);
    });
    $("history-search").addEventListener("input", renderHistoryList);

    $("vocab-session").addEventListener("change", loadVocabulary);
    $("vocab-refresh").addEventListener("click", loadVocabulary);
    $("vocab-all").addEventListener("change", (event) => {
      for (const row of store.vocab.rows) row.selected = event.target.checked;
      renderVocabRows();
      updateVocabSummary();
    });
    $("mark-known").addEventListener("click", markKnown);

    $("names-form").addEventListener("submit", saveNames);
    $("names-editor").addEventListener("input", updateNamesState);
    $("names-revert").addEventListener("click", () => {
      $("names-editor").value = store.savedNames;
      updateNamesState();
      $("names-editor").focus();
    });
    $("scan-attendees").addEventListener("click", scanAttendees);
    $("attendee-area").addEventListener("click", () => {
      store.pendingScan = true;
      selectArea("attendees");
    });

    document.addEventListener("keydown", onKeydown);
  }

  function onKeydown(event) {
    if ($("confirm-dialog").open) return;
    const key = event.key.toLowerCase();
    if (event.metaKey && !event.altKey && !event.ctrlKey) {
      if (/^[1-4]$/.test(key)) {
        event.preventDefault();
        showView(VIEWS[Number(key) - 1]);
      } else if (key === "enter" && store.view === "live") {
        event.preventDefault();
        toggleRun();
      } else if (key === "e" && store.view === "live") {
        event.preventDefault();
        if (store.editing) applyEdit();
        else beginEdit();
      } else if (key === "s" && store.view === "participants") {
        event.preventDefault();
        $("names-form").requestSubmit();
      } else if (key === "f" && store.view === "history") {
        event.preventDefault();
        $("history-search").focus();
      }
    } else if (key === "escape" && store.editing && store.view === "live") {
      event.preventDefault();
      cancelEdit();
    }
  }

  let started = false;

  async function init() {
    if (started || !window.pywebview?.api?.ready) return;
    started = true;
    const snapshot = await call("ready");
    if (snapshot === FAILED) {
      setStatus("The app could not start. Restart it from the terminal.");
      return;
    }
    applySnapshot(snapshot);
    setNamesEditor(snapshot.names);
    setStatus(snapshot.region ? "Ready." : "Select the transcript area to begin.");
  }

  window.app = { onEvent };
  bind();
  setLayout("both");
  updateLiveControls();
  window.addEventListener("pywebviewready", init);
  init();
})();
