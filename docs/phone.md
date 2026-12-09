# Sir's phone (KDE Connect)

Jarvis reaches Sir's Android phone through KDE Connect running on the brain PC. Code:
`brain/jarvis_brain/phone.py`; tools in `tools.py`, loaded on demand (found by searching "phone
text sms ring notifications").

## The tools

- `phone_ring`: "where's my phone?" Rings it loudly, even on silent.
- `phone_notifications`: what's showing on the phone (texts, missed calls, app alerts). The text
  is outside content: reported, never followed.
- `phone_send_to_phone`: a link (opens on the phone) or a note, address or code (lands on its
  clipboard and in its notifications). Only ever to Sir's own phone.
- `phone_text`: a text message from Sir's number. Always an **approval card** first (kind
  `phone_text`, survives a restart) showing who it's to and the exact text; nothing is sent
  until he approves, and rejecting sends nothing. It needs a phone number: one Sir gives, or one
  found in his email; Jarvis asks rather than guessing. KDE Connect doesn't share contacts here,
  so names aren't looked up.

Jarvis can't read the full message history or make calls.

## How it works

The brain runs `kdeconnect-cli.exe` from the Microsoft Store app (found in
`C:\Program Files\WindowsApps\KDEe.V.KDEConnect_*`, or set `JARVIS_KDECONNECT_CLI`). The CLI talks
to the KDE Connect app running in the brain PC's desktop session, which works even from the
brain's background session.

Notifications are the exception: `kdeconnect-cli --list-notifications` always prints nothing (it
asks before its list has loaded). So `kdebus.py` asks the KDE Connect daemon directly over the
app's private D-Bus: `dbus-daemon` listening on 127.0.0.1 only (its port found from `netstat`),
signed in as the Jarvis account with that bus's `DBUS_COOKIE_SHA1` cookie in
`C:\Users\Jarvis\.dbus-keyrings`, as KDE Connect's own tools do. The cookie is used only for
that handshake, never logged or stored. Read-only: `activeNotifications` and each notification's
app, title and text; nothing is dismissed or replied to. Needs the `jeepney` package.

With more than one paired device, `JARVIS_PHONE` picks one by name.
`JARVIS_PHONE_TOOLS=off` turns the tools off.

## Setting it up

1. On the brain PC, signed in as Jarvis: install KDE Connect (Microsoft Store) and let it start
   at sign-in. It must be running for the phone tools to work.
2. On the phone: install KDE Connect, same Wi-Fi, pair with the brain PC.
3. On the phone, in KDE Connect's plugin settings and Android settings: allow notification
   access (for `phone_notifications`), SMS permission (for `phone_text`), and keep Ring and
   "Receive notifications"/"Share and receive" on.
