/* IT-2406 Defense Queue Calendar — Static GitHub Pages Client (XSS-safe DOM rendering) */
(() => {
  "use strict";

  const CFG = window.QUEUE_CONFIG || {};
  const BOT_USER = CFG.BOT_USERNAME || "def_queue_bot";

  // IT-2406 Trimester 2 Practical Schedule (Asia/Almaty, UTC+5)
  const TERM_START = "2026-12-07";
  const TERM_END = "2027-02-13";
  const HOLIDAYS = {
    "2026-12-16": "Independence Day",
    "2027-01-01": "New Year",
    "2027-01-02": "New Year",
    "2027-01-07": "Christmas",
  };

  // JS getUTCDay() with Mon=1 .. Sat=6, Sun=0
  const COURSES = {
    ISF: {
      code: "ISF",
      name: "Information Security Fundamentals",
      slots: [
        { dow: 2, start: "19:00", end: "19:50", room: "C1.1.223P" },
        { dow: 6, start: "11:00", end: "12:50", room: "202P Korkem" },
      ],
    },
    CDC: {
      code: "CDC",
      name: "Concurrent & Distributed Computing",
      slots: [
        { dow: 2, start: "14:00", end: "15:50", room: "C1.1.232K" },
        { dow: 6, start: "17:00", end: "17:50", room: "C1.2.252K" },
      ],
    },
    SVV: {
      code: "SVV",
      name: "Software Verification & Validation",
      slots: [
        { dow: 4, start: "14:00", end: "15:50", room: "C1.3.234L" },
        { dow: 5, start: "16:00", end: "16:50", room: "C1.3.234L" },
      ],
    },
    GM: {
      code: "GM",
      name: "Generative Models",
      slots: [
        { dow: 1, start: "17:00", end: "17:50", room: "C1.3.349P" },
        { dow: 4, start: "12:00", end: "13:55", room: "C1.2.222P" },
      ],
    },
    PM: {
      code: "PM",
      name: "Project Management",
      slots: [{ dow: 5, start: "17:00", end: "18:50", room: "C1.2.242K" }],
    },
  };

  const MONTHS_EN = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
  ];
  const MONTHS_SHORT = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
  ];
  const WD_SHORT = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

  // ------------------------------------------------------------------
  // Almaty Date Helpers
  // ------------------------------------------------------------------
  function getAlmatyNowParts() {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: "Asia/Almaty",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).formatToParts(new Date());
    const get = (t) => parts.find((p) => p.type === t).value;
    return {
      iso: `${get("year")}-${get("month")}-${get("day")}`,
      hour: Number(get("hour")),
    };
  }

  function getAlmatyTodayISO() {
    return getAlmatyNowParts().iso;
  }

  function isoToUTCDate(iso) {
    const [y, m, d] = iso.split("-").map(Number);
    return new Date(Date.UTC(y, m - 1, d));
  }

  function utcDateToISO(dt) {
    const y = dt.getUTCFullYear();
    const m = String(dt.getUTCMonth() + 1).padStart(2, "0");
    const d = String(dt.getUTCDate()).padStart(2, "0");
    return `${y}-${m}-${d}`;
  }

  function addDaysISO(iso, delta) {
    const dt = isoToUTCDate(iso);
    dt.setUTCDate(dt.getUTCDate() + delta);
    return utcDateToISO(dt);
  }

  function mondayOfWeekISO(iso) {
    const dt = isoToUTCDate(iso);
    const dow = dt.getUTCDay();
    const diff = dow === 0 ? -6 : 1 - dow;
    dt.setUTCDate(dt.getUTCDate() + diff);
    return utcDateToISO(dt);
  }

  function getSmartInitialCursorISO() {
    const { iso, hour } = getAlmatyNowParts();
    const dow = isoToUTCDate(iso).getUTCDay();
    if (dow === 0) return addDaysISO(iso, 1);
    if (dow === 6 && hour >= 18) return addDaysISO(iso, 2);
    return iso;
  }

  function formatHumanDate(iso) {
    const dt = isoToUTCDate(iso);
    return `${WD_SHORT[dt.getUTCDay()]}, ${MONTHS_SHORT[dt.getUTCMonth()]} ${dt.getUTCDate()}`;
  }

  function sessionsForDate(iso, courseFilter) {
    if (iso < TERM_START || iso > TERM_END || HOLIDAYS[iso]) {
      return [];
    }
    const dow = isoToUTCDate(iso).getUTCDay();
    const list = [];
    for (const course of Object.values(COURSES)) {
      if (courseFilter !== "ALL" && course.code !== courseFilter) continue;
      for (const slot of course.slots) {
        if (slot.dow === dow) {
          list.push({
            key: `${course.code}_${iso}_${slot.start}`,
            course: course.code,
            courseName: course.name,
            date: iso,
            start: slot.start,
            end: slot.end,
            room: slot.room,
          });
        }
      }
    }
    list.sort((a, b) => a.start.localeCompare(b.start));
    return list;
  }

  // ------------------------------------------------------------------
  // State & Theme
  // ------------------------------------------------------------------
  const state = {
    view: "week",
    todayISO: getAlmatyTodayISO(),
    cursorISO: getSmartInitialCursorISO(),
    courseFilter: "ALL",
    openDates: new Set(),
    queues: [],
    activeSessionKey: null,
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function applyTheme(theme) {
    const isNoon = theme === "noon";
    document.documentElement.dataset.theme = isNoon ? "noon" : "night";
    const btn = document.getElementById("themeToggleBtn");
    if (btn) btn.textContent = isNoon ? "Night" : "Noon";
    try {
      localStorage.setItem("dq_theme", isNoon ? "noon" : "night");
    } catch (_) {}
  }

  // ------------------------------------------------------------------
  // Silent Background Data Sync (zero technical UI exposed)
  // ------------------------------------------------------------------
  let sbClient = null;

  function applyPayload(data) {
    if (!data || typeof data !== "object") return;
    state.todayISO = getAlmatyTodayISO();
    state.openDates = new Set(Array.isArray(data.open_dates) ? data.open_dates : []);
    state.queues = Array.isArray(data.queues) ? data.queues : [];
    render();
    if (state.activeSessionKey) {
      const [c, d, st] = state.activeSessionKey.split("_");
      const found = sessionsForDate(d, "ALL").find((s) => s.course === c && s.start === st);
      if (found) renderDrawerContent(found);
    }
  }

  async function fetchCalendarState() {
    if (sbClient) {
      const { data, error } = await sbClient.rpc("get_public_calendar_state");
      if (!error && data) {
        applyPayload(data);
      }
      return;
    }

    const fallbackOpen = [];
    for (let i = -7; i <= 4; i++) {
      fallbackOpen.push(addDaysISO(state.todayISO, i));
    }
    applyPayload({ open_dates: fallbackOpen, queues: [] });
  }

  function initDataSync() {
    document.getElementById("topBotLink").href = `https://t.me/${encodeURIComponent(BOT_USER)}`;
    if (CFG.TERM_LABEL) {
      document.getElementById("termSubtitle").textContent = `${CFG.GROUP_NAME || "IT-2406"} · ${CFG.TERM_LABEL}`;
    }

    let savedTheme = "night";
    try {
      savedTheme = localStorage.getItem("dq_theme") || "night";
    } catch (_) {}
    applyTheme(savedTheme);

    if (CFG.SUPABASE_URL && CFG.SUPABASE_ANON_KEY && window.supabase) {
      sbClient = window.supabase.createClient(CFG.SUPABASE_URL, CFG.SUPABASE_ANON_KEY);
      sbClient
        .channel("public-queue-pulse")
        .on(
          "postgres_changes",
          { event: "*", schema: "public", table: "public_pulse" },
          () => {
            fetchCalendarState();
          }
        )
        .subscribe();
    }

    fetchCalendarState();

    setInterval(() => {
      if (document.visibilityState === "visible") {
        fetchCalendarState();
      }
    }, 20000);
  }

  // ------------------------------------------------------------------
  // Queue Matching
  // ------------------------------------------------------------------
  function queuesForSession(session) {
    return state.queues.filter((q) => {
      if (q.course !== session.course || q.session_date !== session.date) return false;
      if (typeof q.session_start === "string") {
        const dt = new Date(q.session_start);
        if (!Number.isNaN(dt.getTime())) {
          const hm = new Intl.DateTimeFormat("en-GB", {
            timeZone: "Asia/Almaty",
            hour: "2-digit",
            minute: "2-digit",
            hour12: false,
          }).format(dt);
          return hm === session.start;
        }
      }
      return true;
    });
  }

  function isDateUnlocked(iso) {
    return iso <= state.todayISO || state.openDates.has(iso);
  }

  // ------------------------------------------------------------------
  // Calendar Rendering
  // ------------------------------------------------------------------
  function buildSessionSlab(session, compact = false) {
    const unlocked = isDateUnlocked(session.date);
    const qs = queuesForSession(session);
    const totalWaiting = qs.reduce(
      (acc, q) => acc + (Array.isArray(q.waiting) ? q.waiting.length : 0),
      0
    );
    const hasActive = qs.some((q) => !q.is_archived) && totalWaiting > 0;

    const btn = el("button", `session-slab${compact ? " compact" : ""}`);
    if (hasActive) btn.classList.add("has-active-queue");
    btn.type = "button";

    const head = el("div", "session-head");
    head.appendChild(
      el("span", "session-code", compact ? `${session.course} ${session.start}` : session.course)
    );

    let countText = "";
    let countCls = "session-count";
    if (!unlocked) {
      countText = "Locked";
    } else if (qs.length > 0) {
      countText = compact ? String(totalWaiting) : `${totalWaiting} waiting`;
      if (hasActive) countCls += " is-live-count";
    } else if (!compact) {
      countText = session.date < state.todayISO ? "Past" : "Open";
    }
    if (countText) {
      head.appendChild(el("span", countCls, countText));
    }
    btn.appendChild(head);

    if (!compact) {
      const meta = el("div", "session-meta");
      meta.appendChild(el("span", "", `${session.start}–${session.end}`));
      meta.appendChild(el("span", "", session.room));
      btn.appendChild(meta);

      if (qs.length > 0) {
        const tags = el("div", "session-tags");
        for (const q of qs) {
          const lbl = q.label ? q.label : "General";
          const cnt = Array.isArray(q.waiting) ? q.waiting.length : 0;
          tags.appendChild(el("span", "session-tag", `${lbl} · ${cnt}`));
        }
        btn.appendChild(tags);
      }
    }

    btn.addEventListener("click", () => openDrawer(session));
    return btn;
  }

  function renderWeekView(root) {
    const monISO = mondayOfWeekISO(state.cursorISO);
    const satISO = addDaysISO(monISO, 5);
    document.getElementById("periodLabel").textContent =
      `${formatHumanDate(monISO)} — ${formatHumanDate(satISO)}`;

    const grid = el("div", "week-grid");
    const dayOffsets = [0, 1, 3, 4, 5];
    if (HOLIDAYS[addDaysISO(monISO, 2)]) {
      dayOffsets.splice(2, 0, 2);
      grid.style.gridTemplateColumns = "repeat(6, minmax(0, 1fr))";
    }

    for (const i of dayOffsets) {
      const iso = addDaysISO(monISO, i);
      const unlocked = isDateUnlocked(iso);
      const isPast = iso < state.todayISO;

      const col = el("div", "day-slab");
      if (iso === state.todayISO) col.classList.add("is-today");
      if (!unlocked) col.classList.add("is-locked-day");

      const head = el("div", "day-header");
      head.appendChild(el("span", "day-title", formatHumanDate(iso)));

      let stateLabel = "Locked";
      let stateCls = "day-state";
      if (HOLIDAYS[iso]) {
        stateLabel = "Holiday";
      } else if (isPast) {
        stateLabel = "Past";
      } else if (unlocked) {
        stateLabel = "Open";
        stateCls += " state-open";
      }
      head.appendChild(el("span", stateCls, stateLabel));
      col.appendChild(head);

      if (HOLIDAYS[iso]) {
        col.appendChild(el("div", "holiday-slab", HOLIDAYS[iso]));
      } else {
        const sessions = sessionsForDate(iso, state.courseFilter);
        if (sessions.length === 0) {
          col.appendChild(el("div", "empty-day", "No sessions"));
        } else {
          for (const s of sessions) {
            col.appendChild(buildSessionSlab(s, false));
          }
        }
      }
      grid.appendChild(col);
    }
    root.appendChild(grid);
  }

  function renderMonthView(root) {
    const cur = isoToUTCDate(state.cursorISO);
    const year = cur.getUTCFullYear();
    const month = cur.getUTCMonth();
    document.getElementById("periodLabel").textContent = `${MONTHS_EN[month]} ${year}`;

    const wdRow = el("div", "month-weekdays");
    for (const name of ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]) {
      wdRow.appendChild(el("div", "month-wd", name));
    }
    root.appendChild(wdRow);

    const firstOfMonth = utcDateToISO(new Date(Date.UTC(year, month, 1)));
    const startISO = mondayOfWeekISO(firstOfMonth);
    const grid = el("div", "month-grid");

    for (let w = 0; w < 6; w++) {
      const rowDays = [];
      let anyInMonth = false;
      let anyInTerm = false;
      for (let d = 0; d < 6; d++) {
        const iso = addDaysISO(startISO, w * 7 + d);
        const dt = isoToUTCDate(iso);
        if (dt.getUTCMonth() === month) anyInMonth = true;
        if (iso >= TERM_START && iso <= TERM_END) anyInTerm = true;
        rowDays.push({ iso, dt, inMonth: dt.getUTCMonth() === month });
      }
      if (!anyInMonth || !anyInTerm) continue;

      for (const { iso, dt, inMonth } of rowDays) {
        const cell = el("div", "month-cell");
        if (!inMonth) cell.classList.add("outside");
        if (iso === state.todayISO) cell.classList.add("is-today");

        const top = el("div", "month-cell-top");
        const dayText = `${String(dt.getUTCDate()).padStart(2, "0")}${
          !inMonth || dt.getUTCDate() === 1 ? " " + MONTHS_SHORT[dt.getUTCMonth()] : ""
        }`;
        top.appendChild(el("span", "", dayText));
        if (iso >= TERM_START && iso <= TERM_END && !HOLIDAYS[iso] && iso >= state.todayISO) {
          top.appendChild(
            el(
              "span",
              `day-state${isDateUnlocked(iso) ? " state-open" : ""}`,
              isDateUnlocked(iso) ? "Open" : "Locked"
            )
          );
        }
        cell.appendChild(top);

        if (HOLIDAYS[iso]) {
          cell.appendChild(el("div", "holiday-slab", HOLIDAYS[iso]));
        } else {
          const sessions = sessionsForDate(iso, state.courseFilter);
          if (sessions.length === 0) cell.classList.add("empty-mobile");
          for (const s of sessions) {
            cell.appendChild(buildSessionSlab(s, true));
          }
        }
        grid.appendChild(cell);
      }
    }
    root.appendChild(grid);
  }

  function render() {
    document.getElementById("weekViewBtn").classList.toggle("active", state.view === "week");
    document.getElementById("monthViewBtn").classList.toggle("active", state.view === "month");

    const root = document.getElementById("calendarRoot");
    root.replaceChildren();
    if (state.view === "week") {
      renderWeekView(root);
    } else {
      renderMonthView(root);
    }
  }

  // ------------------------------------------------------------------
  // Session Queue Drawer
  // ------------------------------------------------------------------
  function openDrawer(session) {
    state.activeSessionKey = session.key;
    renderDrawerContent(session);
    document.getElementById("drawerBackdrop").classList.remove("hidden");
  }

  function closeDrawer() {
    state.activeSessionKey = null;
    document.getElementById("drawerBackdrop").classList.add("hidden");
  }

  function renderDrawerContent(session) {
    document.getElementById("drawerEyebrow").textContent = `${session.course} · Practical`;
    document.getElementById("drawerTitle").textContent = session.courseName;
    document.getElementById("drawerMeta").textContent =
      `${formatHumanDate(session.date)} · ${session.start}–${session.end} · ${session.room}`;

    const body = document.getElementById("drawerBody");
    body.replaceChildren();

    const unlocked = isDateUnlocked(session.date);
    const qs = queuesForSession(session);

    if (!unlocked && qs.length === 0) {
      const box = el("div", "notice-slab");
      box.appendChild(
        el(
          "p",
          "",
          "This day is not open yet. Sessions unlock automatically overnight roughly four days before class."
        )
      );
      body.appendChild(box);
      return;
    }

    if (qs.length === 0) {
      const box = el("div", "notice-slab");
      box.appendChild(el("p", "", "No queues have been opened for this session yet."));
      if (session.date >= state.todayISO) {
        const link = el("a", "btn-spice", "Create Queue in Bot");
        link.href = `https://t.me/${encodeURIComponent(BOT_USER)}`;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        box.appendChild(link);
      }
      body.appendChild(box);
      return;
    }

    for (const q of qs) {
      const waiting = Array.isArray(q.waiting) ? q.waiting : [];
      const done = Array.isArray(q.done) ? q.done : [];
      const isLive = !q.is_archived && waiting.length > 0;

      const slab = el("div", `queue-slab${isLive ? " is-live" : ""}`);
      const head = el("div", "queue-slab-head");
      const titleTxt = q.label ? `${session.course} · ${q.label}` : `${session.course} · General`;
      head.appendChild(el("span", "queue-slab-title", titleTxt));

      let stLabel = "Open";
      if (q.is_archived) stLabel = "Closed";
      else if (q.is_locked) stLabel = "Locked";
      head.appendChild(el("span", "day-state", stLabel));
      slab.appendChild(head);

      if (waiting.length === 0) {
        slab.appendChild(
          el("div", "empty-day", done.length > 0 ? "All students have defended." : "No one in line.")
        );
      } else {
        const table = el("table", "queue-table");
        const tbody = el("tbody");
        waiting.forEach((firstName, idx) => {
          const tr = el("tr");
          tr.appendChild(el("td", "col-num", String(idx + 1).padStart(2, "0")));
          tr.appendChild(el("td", "", firstName));
          tr.appendChild(
            el("td", "col-state", idx === 0 && done.length > 0 && !q.is_archived ? "Current" : "")
          );
          tbody.appendChild(tr);
        });
        table.appendChild(tbody);
        slab.appendChild(table);
      }

      if (done.length > 0) {
        slab.appendChild(el("div", "done-line", `Completed (${done.length}): ${done.join(", ")}`));
      }

      if (!q.is_archived) {
        const actions = el("div", "queue-slab-actions");
        const joinBtn = el("a", "btn-spice", "Open in Bot");
        joinBtn.href = `https://t.me/${encodeURIComponent(BOT_USER)}?start=q_${encodeURIComponent(q.id)}`;
        joinBtn.target = "_blank";
        joinBtn.rel = "noopener noreferrer";
        actions.appendChild(joinBtn);
        slab.appendChild(actions);
      }

      body.appendChild(slab);
    }
  }

  // ------------------------------------------------------------------
  // Event Listeners
  // ------------------------------------------------------------------
  document.getElementById("themeToggleBtn").addEventListener("click", () => {
    const cur = document.documentElement.dataset.theme === "noon" ? "noon" : "night";
    applyTheme(cur === "noon" ? "night" : "noon");
  });

  document.getElementById("weekViewBtn").addEventListener("click", () => {
    state.view = "week";
    render();
  });
  document.getElementById("monthViewBtn").addEventListener("click", () => {
    state.view = "month";
    render();
  });
  document.getElementById("todayBtn").addEventListener("click", () => {
    state.todayISO = getAlmatyTodayISO();
    state.cursorISO = getSmartInitialCursorISO();
    render();
  });
  document.getElementById("prevBtn").addEventListener("click", () => {
    if (state.view === "week") {
      state.cursorISO = addDaysISO(state.cursorISO, -7);
    } else {
      const dt = isoToUTCDate(state.cursorISO);
      dt.setUTCMonth(dt.getUTCMonth() - 1, 1);
      state.cursorISO = utcDateToISO(dt);
    }
    render();
  });
  document.getElementById("nextBtn").addEventListener("click", () => {
    if (state.view === "week") {
      state.cursorISO = addDaysISO(state.cursorISO, 7);
    } else {
      const dt = isoToUTCDate(state.cursorISO);
      dt.setUTCMonth(dt.getUTCMonth() + 1, 1);
      state.cursorISO = utcDateToISO(dt);
    }
    render();
  });

  document.getElementById("courseFilter").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-course]");
    if (!btn) return;
    state.courseFilter = btn.dataset.course;
    for (const link of document.querySelectorAll("#courseFilter .filter-link")) {
      link.classList.toggle("active", link === btn);
    }
    render();
  });

  document.getElementById("drawerCloseBtn").addEventListener("click", closeDrawer);
  document.getElementById("drawerBackdrop").addEventListener("click", (e) => {
    if (e.target.id === "drawerBackdrop") closeDrawer();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeDrawer();
  });

  initDataSync();
})();
