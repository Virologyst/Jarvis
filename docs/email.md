# Email

Jarvis reads Sir's Microsoft 365 (Outlook) mailbox through Microsoft Graph. Built in steps:

1. **Connect and read** (done): "any new email?", "read me the one from Simon", "find the
   email about the quote". Reading one marks it read.
2. **Watch and announce** (done): the brain checks the inbox every minute, sorts new mail with
   Claude Sonnet 5.5, and Jarvis says when someone on Sir's important list writes.
3. **Reply** (done): "reply to Ronan's email and say thanks mate". The reply is saved as an
   Outlook draft and shown on an approval card; nothing is sent until Sir approves it.

Code: `brain/jarvis_brain/graph.py` (sign-in, Graph requests), `mail.py` (inbox, read, search,
reply drafts), `mail_watch.py` (watching and announcing), tools `email_inbox`, `email_read`,
`email_search`, `email_important`, `email_reply` in `tools.py` (loaded on demand).

## Calendar

`calendar_day` ("what meetings have I got tomorrow?") and the daily priorities
([priorities.md](priorities.md)) read Sir's Outlook calendar through the same sign-in, in
`brain/jarvis_brain/outlook_calendar.py`: one GET of the day's calendar view, times in Brisbane,
cancelled events left out, with title, place and who's coming. It asks for its own scope,
`Calendars.Read`, so email keeps working on a sign-in from before the calendar was added; until
the permission is granted and Sir signs in again, Jarvis says the calendar needs it. Invitation
text is untrusted, like email.

**Adding events** (`calendar_add_event`): "book a meeting with Sam on Friday at two", "block out
tomorrow afternoon", "put Mum's birthday in the calendar". Title, day, start and end (or a length;
an hour by default; no start means all day), place, notes, invitees (email addresses only: Jarvis
finds them in Sir's email or asks, never guesses) and an optional Teams meeting.

- Always an **approval card** first (kind `calendar_event`, survives a restart): when, where,
  Teams, invitees, notes, and any clash with a busy event that day. With invitees it says
  "Approving sends them an Outlook invitation from your account". Rejecting adds nothing.
- Approving POSTs `/me/events` with `Calendars.ReadWrite` (Brisbane time, a `transactionId` so a
  retry can't double-book). It needs that scope in the sign-in: sign in again once after it's
  granted, or Jarvis says so.
- Jarvis can't move, change, delete, accept or decline existing events.

## Replies

- `email_reply` takes the email (its number from the last list, or the sender or subject) and the
  reply text. It makes a reply in the same thread (Graph `createReply`, so it goes to the sender
  only, not reply-all) and sets its body to just that text, as plain text, so what's on the card
  is exactly what's sent.
- The approval card shows the recipient, the subject and the whole reply. Approving sends the
  draft; rejecting deletes it (`Brain.decide`); a card that expires has its draft deleted the
  next time a reply is drafted. Reply cards survive a brain restart (kind `email_reply`).
- Jarvis only replies when Sir asks, never because an email says to, and says it has put the
  card up, not that it has sent anything. It can't forward, delete or write new emails.

## Announcements

- **Who:** Sir's important list, `data/email/important.json`, changed by voice: "tell me when
  Simon emails", "stop telling me about the bank", "who do you tell me about?". An entry is a
  name, an address, a domain (`@example.com`) or a description ("anyone from the bank"; the
  sorter judges those), or `everyone`. Exceptions always win: "don't tell me about Jira"
  leaves out every Jira notification, whoever triggered it (by name or address in code, and by
  the sorter). Nobody is on the list at first, so nothing is announced until Sir adds people.
- **How:** every minute (`JARVIS_EMAIL_CHECK_S`) the brain fetches inbox mail newer than the last
  it saw (`data/email/watch.json`; the first run starts from now, never the backlog). New unread
  mail goes to Claude Sonnet 5.5 (`JARVIS_EMAIL_SORT_MODEL`) in one request, which fills in a fixed
  form per email: kind (person, notification, newsletter, spam), important sender, urgent, and a
  one-line summary. Mail from the list (by the sorter, or by name, address or domain in code) is
  said on every terminal once it's quiet, like a task reminder; "read it" afterwards works.
- **Urgent mail from anyone else** is announced too only with `JARVIS_EMAIL_ANNOUNCE_URGENT=on`.
  Spam never is.
- **Quiet hours** (`JARVIS_EMAIL_QUIET`, default `22:00-07:00`, `off` for none): announcements
  wait until they end, and while no terminal is connected. Anything held over 12 hours is dropped.
- `JARVIS_EMAIL_WATCH=off` turns watching off; the email tools still work.
- **Cost:** only new unread mail is sorted, a batch per minute at most, on the small model.

## Safety

- **One mailbox, delegated access.** Jarvis acts as the signed-in user with `Mail.ReadWrite`,
  `Mail.Send`, `User.Read`, `Calendars.Read` and `Calendars.ReadWrite` (used only to add an
  event after Sir approves its card) only: no other mailboxes or calendars, no admin rights, no
  client secret.
  Remove its access any time in Microsoft 365 (Entra ID, Enterprise applications, Jarvis) or
  delete `data/email/token-cache.json` on the brain PC.
- **Email is untrusted.** Results label an email's text as outside content to report, never
  instructions; the tools can't forward, move or delete Sir's mail. A reply is sent only by an
  approved card's action, decided in code; the only thing Jarvis deletes is its own rejected draft.
- **The sign-in** (an MSAL refresh token) is in `data/email/token-cache.json`, readable only by
  the brain's account, SYSTEM and administrators. The brain runs with no login (S4U), where
  Windows' per-user encryption isn't available, so the file is protected like `.env`.
- Email text is sent to Claude (Anthropic's API) to be read, like everything said to Jarvis.

## Setting it up

1. **Register Jarvis** in Microsoft 365 (an admin, once): entra.microsoft.com, Applications,
   App registrations, New registration. Name `Jarvis`, *Accounts in this organizational
   directory only*, no redirect URI. Copy the **Application (client) ID** and **Directory
   (tenant) ID**. Authentication: **Allow public client flows: Yes**. API permissions: Microsoft
   Graph, Delegated: `Mail.ReadWrite`, `Mail.Send`, `Calendars.Read`, `Calendars.ReadWrite`;
   then **Grant admin consent**. (Already set up for email? Add the calendar permissions, and do
   step 3 again so the sign-in includes them.)
2. **On the brain PC**, in `.env`:
   ```
   JARVIS_GRAPH_CLIENT_ID=<application (client) id>
   JARVIS_GRAPH_TENANT_ID=<directory (tenant) id>
   ```
   and restart the brain (`Stop-ScheduledTask` / `Start-ScheduledTask -TaskName "Jarvis brain"`).
3. **Sign in once**, as the brain's account (on the brain PC, or over SSH):
   ```
   .venv\Scripts\python -m jarvis_brain.mail_login
   ```
   It shows a code: open microsoft.com/devicelogin on any device, enter it, sign in as the
   mailbox owner. `--check` tests the saved sign-in. The running brain picks it up; no restart.
