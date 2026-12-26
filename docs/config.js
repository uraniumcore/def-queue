// Public client configuration for GitHub Pages.
// Safe to commit ONLY the public SUPABASE_URL and SUPABASE_ANON_KEY
// (RLS blocks all direct table reads/writes; only get_public_calendar_state() RPC is exposed).
window.QUEUE_CONFIG = {
  SUPABASE_URL: "",      // e.g. "https://abcdefghijklm.supabase.co"
  SUPABASE_ANON_KEY: "", // e.g. "eyJhbGciOiJIUzI1NiIsInR5cCI6..."
  BOT_USERNAME: "def_queue_bot",
  GROUP_NAME: "IT-2406",
  TERM_LABEL: "Year 3 • Trimester 2 (Winter 2026–2027)",
};
