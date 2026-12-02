// Ship By account settings. Fill these in to turn on sign-in (see README.md, "Accounts").
// Leave them empty and Ship By still works, saving plans only in this browser.
//
// Both values below are PUBLIC by design and safe to commit:
//  - the Supabase "anon" key only allows what the database's row-level security allows;
//  - the Turnstile *site* key is meant to be shown in the page.
// NEVER put the Supabase service_role key or the Turnstile *secret* key in this file.
window.SHIPBY_CONFIG = {
  supabaseUrl: "https://wjlaxspsqycbzccijhii.supabase.co",        // e.g. "https://abcdefghijkl.supabase.co"
  supabaseAnonKey: "sb_publishable_GosO52JTzkrWBpODO8QxKQ_OlUNr_TY",    // Supabase → Project Settings → API → anon public key
  turnstileSiteKey: ""    // Cloudflare Turnstile site key (optional, turns on the captcha)
};
