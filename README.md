# Ship By

Track a deadline like a package: plan milestones backward from the due date, get a lock-screen wallpaper that is always current, and export calendar reminders.

It's a static site (`index.html`, `auth.js`, `config.js`), so it can be hosted on GitHub Pages, Netlify or Vercel with no build step.

## Accounts (optional)

Without setup, Ship By works in guest mode and saves the plan in the visitor's browser.
With accounts turned on, people can:

- create an account with their email and a password (the email must be confirmed first)
- sign in, sign out, reset a forgotten password by email, and change their password
- keep several shipments, switch between them, and have them sync across devices
- keep the plan they made as a guest: it moves into their account the first time they sign in

Protection built in:

- **Captcha** (Cloudflare Turnstile) on sign-up, sign-in and password reset. Supabase checks it on the server, so it can't be skipped by editing the page.
- **Row-level security**: the database only ever returns a user's own shipments.
- Password rules (at least 10 characters, with a letter and a number, no obvious passwords) and a strength meter.
- A slowdown after repeated failed sign-ins, on top of Supabase's server rate limits.
- A hidden honeypot field that catches simple bots.
- The same response whether or not an email is registered, so accounts can't be discovered by probing.

### Setup (about 15 minutes, all free tiers)

1. **Create a Supabase project** at https://supabase.com.
2. **Create the table.** In the project, open **SQL Editor → New query**, paste the contents of `supabase/schema.sql`, and click **Run**.
3. **Set the site URL.** Open **Authentication → URL Configuration**. Set **Site URL** to where Ship By is hosted (e.g. `https://<you>.github.io/ship-by/`) and add the same URL under **Redirect URLs**. Confirmation and password-reset emails link back here.
4. **Check the email settings.** Under **Authentication → Providers → Email**, keep **Confirm email** on. Under **Authentication → Policies** (or **Attack Protection**), turn on **leaked password protection** if your plan offers it.
5. **Add the captcha (recommended).**
   - In the Cloudflare dashboard, open **Turnstile → Add widget**. Add your site's domain (and `localhost` for testing) and copy the **site key** and **secret key**.
   - In Supabase, open **Authentication → Attack Protection**, enable **CAPTCHA protection**, choose **Turnstile**, and paste the **secret key**.
6. **Fill in `config.js`** with the project URL and **anon public** key (from **Project Settings → API**) and the Turnstile **site key**. These values are public by design. Never put the `service_role` key or the Turnstile secret key in this repository.
7. **Send real email (before launch).** Supabase's built-in email sender only allows a few emails per hour. For real users, add your own SMTP provider (e.g. Resend, Brevo or SendGrid) under **Project Settings → Authentication → SMTP Settings**.

### Hosting on GitHub Pages

Open **Settings → Pages**, set the source to **Deploy from a branch**, and choose `main` and `/ (root)`. The site appears at `https://<you>.github.io/ship-by/`.
