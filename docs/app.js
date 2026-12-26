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
  // Almaty Date Helpers (timezone-independent YYYY-MM-DD math)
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

  function getSmartInitialCursorISO() {
    const { iso, hour } = getAlmatyNowParts();
    const dow = isoToUTCDate(iso).getUTCDay(); // 0=Sun, 6=Sat
    // If all practicals this week already ended (Sat >= 18:00 or Sun), start on next week
    if (dow === 0) return addDaysISO(iso, 1);
    if (dow === 6 && hour >= 18) return addDaysISO(iso, 2);
    return iso;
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
    const dow = dt.getUTCDay(); // 0=Sun..6=Sat
    const diff = dow === 0 ? -6 : 1 - dow;
    dt.setUTCDate(dt.getUTCDate() + diff);
    return utcDateToISO(dt);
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
  // State
  // ------------------------------------------------------------------
  // Default to Week view so the active upcoming classes fit on 1 screen with zero scrolling
  const state = {
    view: "week",
    todayISO: getAlmatyTodayISO(),
    cursorISO: getSmartInitialCursorISO(),
    courseFilter: "ALL",
    openDates: new Set(),
    queues: [],
    activeSessionKey: null,
  };

  // Safe DOM factory (never uses innerHTML for data)
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  // ------------------------------------------------------------------
  // Data Fetching (Supabase RPC + Realtime, or local demo_state.json)
  // ------------------------------------------------------------------
  let sbClient = null;

  function setSyncBadge(isLive, label) {
    const dot = document.getElementById("syncDot");
    const txt = document.getElementById("syncText");
    dot.classList.toggle("live", Boolean(isLive));
    txt.textContent = label;
  }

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
      if (error) {
        console.error("Supabase RPC error:", error.message);
        setSyncBadge(false, "Sync error");
        return;
      }
      applyPayload(data);
      setSyncBadge(true, "Live");
      return;
    }

    // Offline / preview fallback before Supabase credentials are filled into config.js
    try {
      const resp = await fetch(`./demo_state.json?t=${Date.now()}`, { cache: "no-store" });
      if (resp.ok) {
        const data = await resp.json();
        applyPayload(data);
        setSyncBadge(true, "Local preview");
        return;
      }
    } catch (_) {
      // No local demo_state.json yet — compute default 4-day preview window
    }

    const fallbackOpen = [];
    for (let i = -7; i <= 4; i++) {
      fallbackOpen.push(addDaysISO(state.todayISO, i));
    }
    applyPayload({ open_dates: fallbackOpen, queues: [] });
    setSyncBadge(false, "Configure Supabase");
  }

  function initDataSync() {
    document.getElementById("topBotLink").href = `https://t.me/${encodeURIComponent(BOT_USER)}`;
    if (CFG.TERM_LABEL) {
      document.getElementById("termSubtitle").textContent = `${CFG.GROUP_NAME || "IT-2406"} • ${CFG.TERM_LABEL}`;
    }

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

    // Lightweight fallback refresh while tab is visible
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
      // Match start HH:MM in Asia/Almaty (+05:00)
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
  // Rendering Calendar (Week & Month)
  // ------------------------------------------------------------------
  function buildSessionCard(session, compact = false) {
    const unlocked = isDateUnlocked(session.date);
    const qs = queuesForSession(session);
    const totalWaiting = qs.reduce((acc, q) => acc + (Array.isArray(q.waiting) ? q.waiting.length : 0), 0);
    const hasActive = qs.some((q) => !q.is_archived);

    const btn = el("button", `class-card course-${session.course}${compact ? " compact" : ""}`);
    btn.type = "button";

    const top = el("div", "class-top");
    top.appendChild(el("span", "class-code", `${session.course} ${session.start}`));

    let badgeText = compact ? "" : "Open";
    let badgeCls = "class-badge";
    if (!unlocked) {
      badgeText = "🔒";
    } else if (qs.length > 0) {
      badgeText = `👥 ${totalWaiting}`;
      if (hasActive) badgeCls += " has-active";
    } else if (session.date < state.todayISO) {
      badgeText = compact ? "" : "Past";
    }
    if (badgeText) {
      top.appendChild(el("span", badgeCls, badgeText));
    }
    btn.appendChild(top);

    if (!compact) {
      const sub = el("div", "class-sub");
      sub.appendChild(el("span", "", session.room));
      sub.appendChild(el("span", "", `${session.start}–${session.end}`));
      btn.appendChild(sub);

      if (qs.length > 0) {
        const labelsRow = el("div", "class-labels");
        for (const q of qs) {
          const lbl = q.label ? q.label : "General";
          const cnt = Array.isArray(q.waiting) ? q.waiting.length : 0;
          labelsRow.appendChild(el("span", "mini-label", `${lbl} (${cnt})`));
        }
        btn.appendChild(labelsRow);
      }
    }

    btn.addEventListener("click", () => openDrawer(session));
    return btn;
  }

  function renderWeekView(root) {
    const monISO = mondayOfWeekISO(state.cursorISO);
    const satISO = addDaysISO(monISO, 5);
    document.getElementById("periodLabel").textContent =
      `${formatHumanDate(monISO)} – ${formatHumanDate(satISO)}`;

    const grid = el("div", "week-grid");
    // IT-2406 practicals are Mon, Tue, Thu, Fri, Sat (skip empty Wed unless holiday)
    const dayOffsets = [0, 1, 3, 4, 5];
    if (HOLIDAYS[addDaysISO(monISO, 2)]) {
      dayOffsets.splice(2, 0, 2);
      grid.style.gridTemplateColumns = "repeat(6, minmax(0, 1fr))";
    }

    for (const i of dayOffsets) {
      const iso = addDaysISO(monISO, i);
      const unlocked = isDateUnlocked(iso);
      const isPast = iso < state.todayISO;

      const col = el("div", "day-column");
      if (iso === state.todayISO) col.classList.add("is-today");
      if (!unlocked) col.classList.add("is-locked-day");

      const head = el("div", "day-header");
      head.appendChild(el("span", "day-title", formatHumanDate(iso)));

      if (HOLIDAYS[iso]) {
        head.appendChild(el("span", "day-status-tag tag-past", "Holiday"));
      } else if (isPast) {
        head.appendChild(el("span", "day-status-tag tag-past", "Past"));
      } else if (unlocked) {
        head.appendChild(el("span", "day-status-tag tag-open", "Open"));
      } else {
        head.appendChild(el("span", "day-status-tag tag-locked", "🔒 Locked"));
      }
      col.appendChild(head);

      if (HOLIDAYS[iso]) {
        col.appendChild(el("div", "holiday-banner", `🎉 ${HOLIDAYS[iso]}`));
      } else {
        const sessions = sessionsForDate(iso, state.courseFilter);
        if (sessions.length === 0) {
          col.appendChild(el("div", "empty-day", "No practicals"));
        } else {
          for (const s of sessions) {
            col.appendChild(buildSessionCard(s, false));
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

    // Build up to 6 week rows (Mon..Sat only) and skip rows with zero days in term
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
        top.appendChild(
          el("span", "", `${dt.getUTCDate()}${!inMonth || dt.getUTCDate() === 1 ? " " + MONTHS_SHORT[dt.getUTCMonth()] : ""}`)
        );
        if (iso >= TERM_START && iso <= TERM_END && !HOLIDAYS[iso] && iso >= state.todayISO) {
          top.appendChild(
            el(
              "span",
              `day-status-tag ${isDateUnlocked(iso) ? "tag-open" : "tag-locked"}`,
              isDateUnlocked(iso) ? "Open" : "🔒"
            )
          );
        }
        cell.appendChild(top);

        if (HOLIDAYS[iso]) {
          cell.appendChild(el("div", "holiday-banner", HOLIDAYS[iso]));
        } else {
          const sessions = sessionsForDate(iso, state.courseFilter);
          if (sessions.length === 0) cell.classList.add("empty-mobile");
          for (const s of sessions) {
            cell.appendChild(buildSessionCard(s, true));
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
  // Drawer (Expanded Queue View)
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
    document.getElementById("drawerEyebrow").textContent = `${session.course} • Practical`;
    document.getElementById("drawerTitle").textContent = session.courseName;
    document.getElementById("drawerMeta").textContent =
      `${formatHumanDate(session.date)} • ${session.start}–${session.end} (Almaty) • Room ${session.room}`;

    const body = document.getElementById("drawerBody");
    body.replaceChildren();

    const unlocked = isDateUnlocked(session.date);
    const qs = queuesForSession(session);

    if (!unlocked && qs.length === 0) {
      const box = el("div", "notice-card");
      box.appendChild(
        el("p", "", "🔒 This class day is not unlocked yet. Days open automatically at a random overnight time (~4 days before class).")
      );
      body.appendChild(box);
      return;
    }

    if (qs.length === 0) {
      const box = el("div", "notice-card");
      box.appendChild(el("p", "", "No queues have been opened for this session yet."));
      if (session.date >= state.todayISO) {
        const link = el("a", "btn-join-bot", `➕ Create Queue in @${BOT_USER} ↗`);
        link.href = `https://t.me/${encodeURIComponent(BOT_USER)}`;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        box.appendChild(link);
      }
      body.appendChild(box);
      return;
    }

    for (const q of qs) {
      const card = el("div", "queue-box");
      const head = el("div", "queue-box-head");
      const titleTxt = q.label ? `${session.course} • ${q.label}` : `${session.course} • General Queue`;
      head.appendChild(el("span", "queue-box-title", titleTxt));

      let stLabel = "Active";
      let stCls = "day-status-tag tag-open";
      if (q.is_archived) {
        stLabel = "Closed";
        stCls = "day-status-tag tag-past";
      } else if (q.is_locked) {
        stLabel = "🔒 Locked";
        stCls = "day-status-tag tag-locked";
      }
      head.appendChild(el("span", stCls, stLabel));
      card.appendChild(head);

      const waiting = Array.isArray(q.waiting) ? q.waiting : [];
      const done = Array.isArray(q.done) ? q.done : [];

      if (waiting.length === 0) {
        card.appendChild(
          el(
            "div",
            "empty-day",
            done.length > 0 ? "Everyone in this queue has defended 🎉" : "No one waiting right now."
          )
        );
      } else {
        const ol = el("ol", "queue-list");
        waiting.forEach((firstName, idx) => {
          const li = el("li", "", firstName);
          if (idx === 0 && done.length > 0 && !q.is_archived) {
            li.appendChild(el("span", "now-pill", "Up now"));
          }
          ol.appendChild(li);
        });
        card.appendChild(ol);
      }

      if (done.length > 0) {
        card.appendChild(
          el("div", "done-line", `✅ Done (${done.length}): ${done.join(", ")}`)
        );
      }

      if (!q.is_archived) {
        const actions = el("div", "queue-box-actions");
        const joinBtn = el("a", "btn-join-bot", "Open in Bot ↗");
        joinBtn.href = `https://t.me/${encodeURIComponent(BOT_USER)}?start=q_${encodeURIComponent(q.id)}`;
        joinBtn.target = "_blank";
        joinBtn.rel = "noopener noreferrer";
        actions.appendChild(joinBtn);
        card.appendChild(actions);
      }

      body.appendChild(card);
    }
  }

  // ------------------------------------------------------------------
  // Event Listeners
  // ------------------------------------------------------------------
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
    state.cursorISO = state.todayISO;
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
    for (const chip of document.querySelectorAll("#courseFilter .chip")) {
      chip.classList.toggle("active", chip === btn);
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
