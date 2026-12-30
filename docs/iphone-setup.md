# iPhone happy path: Live Mode and notifications

Use **Safari or Chrome → Add to Home Screen → launch the installed tmux-rc app**
for the iPhone workflow. Do not enable push from an ordinary browser tab or an
embedded browser. Installation is required for iPhone Web Push; it is also the supported
path for our Live Mode + notifications workflow. It does not guarantee uninterrupted
voice when iOS locks or suspends the app.

## Set up once

1. Use iOS 16.4 or later. In **Safari or Chrome**, open your authenticated **HTTPS** tmux-rc
   address at `/m`. Sign in and confirm that your panes appear.
2. Open **Share → Add to Home Screen**. If offered, leave **Open as Web App**
   enabled, then tap **Add**.
3. Leave the browser and launch **tmux-rc from its Home Screen icon**. Sign in again if
   prompted. Use this installed app from now on, including when enabling permissions.
4. Open **Settings** (the gear in the header), turn on **Push notifications**, and allow
   notifications when iOS asks. A question
   card inside the app is not proof that push permission or delivery works.
5. Tap **Voice** (in the menu ☰, on a pane, or in the **New session** sheet), pick a
   model, and start the session. Allow microphone access. Wait for **Listening**, then
   speak and confirm you hear a response. The header's connection indicator alone does
   not establish a voice session.
6. Test notifications separately: leave an agent at a real, unanswered permission
   or choice prompt. Wait for the app to classify it as **Needs you**, then leave it
   unanswered for at least five seconds. Check both a banner and Notification Center;
   tap the notification and confirm it opens the correct pane. Repeat with the phone
   locked. Do not test using a menu that was already answered and remains in scrollback.

Apple documents the installed-app and user-gesture requirements in
[Web Push for Web Apps on iOS and iPadOS](https://webkit.org/blog/13878/web-push-for-web-apps-on-ios-and-ipados/).
Installing from Chrome also works: see [Chrome's iPhone web-app instructions](https://support.google.com/chrome/answer/9658361?co=GENIE.Platform%3DiOS&hl=en).
The requirement is the installed web app, not which browser installed it. A shortcut
that merely opens a normal browser tab is not equivalent.
Microphone and notification permissions are separate: allowing one does not allow
the other. If notifications were denied, enable them for the installed app in iOS
**Settings → Notifications**; repeatedly turning the switch on cannot override a denial.

## Share a link into a pane

iOS lists no web app in its share sheet (it has no Web Share Target), so a Shortcut stands
in: one that receives URLs from the share sheet and opens `/m?url=<the link, URL-encoded>`.
iOS opens that in the default browser, not the installed app, since a home-screen app
can't claim links; the browser keeps its own sign-in, so sign in there once too. On
Android the installed app is a share target itself, through its manifest, and opens the
same address. Either way the list asks which pane, Needs you first, and the pane picked
opens with the link in its composer, as a draft link would: nothing is sent until you Send.

## While using it: screen timeout, lock, and interruptions

| Situation | Expected behavior / what to do |
|---|---|
| Live Mode in the foreground | The app requests a screen wake lock to prevent automatic screen timeout. This is best-effort: browser policy or Low Power Mode can deny it. |
| Switch apps or lock the phone | The app does not deliberately stop Live Mode just because it becomes hidden. It keeps the microphone/socket and attempts audio recovery, but iOS can interrupt audio or suspend the page. Do not assume it is still listening. |
| Screen timed out; voice stopped | Unlock and reopen the Home Screen app. Open Live Mode and follow the **Audio interrupted** message; tap the microphone control to resume, checking its mute state. If recovery fails, stop and start Live Mode again. |
| Network or tunnel interruption | Live Mode attempts bounded reconnection after an established connection drops. If it ends with **Live Mode disconnected. Try again.**, start it again once connectivity returns. |
| Navigate away, reload, or terminate the app | Navigation releases the voice session; start Live Mode again when you return. Closing only the voice dialog does not stop it—tap **End Live Mode** to end the session. |
| Phone locked, voice stopped, or app closed | Push does not depend on the browser's voice socket. The server continues watching panes and sends through Apple's push service, provided the daemon/tunnel setup and device subscription remain healthy. |

For a reliable hands-free conversation, keep the installed app foregrounded and
check that it says **Listening** after an interruption. For unattended agents, use
push as the attention channel; do not depend on background voice staying alive.
iOS Focus, notification settings, network availability, and delivery scheduling can
affect when a push is presented. Turning Live Mode off does **not** turn notifications off.

## Exactly what triggers a notification today

- The normal pane watcher/classifier supplies the state. Push adds no second LLM
  judgment and works whether Live Mode is on or off.
- A valid, non-stale pane must be **waiting for the user**, not running, idle, or
  waiting on an external agent/CI. Structured questions use their prompt/options;
  questionless user-waits (such as a rewind picker) use the headline.
- The same answer contract, turn and notification (for a wait with no question, its
  rewind entries too) must remain stable for **five seconds**. The notifier
  checks roughly once per second, so this is not a five-second delivery guarantee.
- Each contract buzzes once per turn of its pane, subject to the cooldown and cap
  below. Its identity includes the pane incarnation, wait state, question text, option list/order, and answer style.
  Changing those can create a new notification; clearing the wait allows a later
  occurrence of the same question to notify again.
- The same question on a pane (for one not offered answer buttons, whether or not the phone
  shows them: the same text, choices, command it
  approves, link it asks you to open and list rows, even past what the notification shows; for a wait with no
  question, also the same rewind entries, but not the replies or commands it suggests)
  buzzes once while it stays up, however much the agent writes under it, and again
  only after **ten minutes** without it (or without the pane being read, if the parser is
  down), and a pane you just answered from the app stays quiet for
  **thirty seconds**. Snoozing the pane, or a daemon restart, ends that ten minutes
  early.
- The cap is **three buzzing notifications per pane incarnation per rolling fifteen
  minutes**. Those limits are on buzzes: while a question stays held, its notification
  is sent again silently whenever its buttons need updating (new wording) or restoring
  (a misread voided them), and those quiet updates are not capped. A device
  subscribed through Apple's push relay (an iPhone or iPad) gets none of them, since iOS
  shows every push as a new banner and shows no buttons, so it keeps the first wording.
  That is best effort: if the relay refused the first notification, the device misses
  the updates too. Being at the
  keyboard, viewing that pane, or having another browser tab open does **not**
  suppress notifications.
- Every subscribed device receives the push (but the quiet updates above skip Apple's relay).
  The title uses the pane title, then
  label; the body uses the question, then headline. Notifications share a per-pane
  tag so subsequent ones can replace the prior entry.
- A tap opens that pane in `/m`. On iPhone, answer using the app's buttons or composer;
  do not expect inline replies or notification action buttons. Supporting platforms
  can offer up to two options, validated against the still-current question before
  sending input. Stale actions fall back to opening the app.
- Delivery is best-effort, with a ten-minute push TTL. Relay failures are logged and
  dropped, not replayed after an outage. An accepted queue entry counts as notified
  even if its later delivery fails. **Completion/milestone pushes are not implemented.**

The classifier is fallible: an old menu above a newer idle prompt can be mistaken
for a current question. Five seconds of a cached wrong classification can still
notify—it is not five independent confirmations. This is a classification bug, not
an instruction to answer that old menu. Unchanged panes normally reuse their last
classification; content changes, explicit input-driven refreshes, startup, and
bounded failed-parse retries can cause another read. Volatile weekly percentages
are ignored by the content fingerprint. Notification deduplication/rate state is
in memory, so a daemon restart can notify again for an outstanding wait; subscriptions
and VAPID keys survive the restart.

## Operator prerequisites and troubleshooting

Before the phone steps, serve the app over authenticated HTTPS with WebSocket
support and configure Live Mode (`TMUXRC_LIVE_MODE=1` plus credentials for the
selected provider). See [Live Mode](design/live-mode.md) and [deployment](deploy/_index.md).
The server must keep running even when the phone is asleep.

The sender contact defaults to `mailto:tmux-rc@openbus.io`; no configuration is
required. This identifies the push sender, not the tunnel URL. To use your own
contact, set `TMUXRC_PUSH_SUBJECT=mailto:you@your-real-domain.com` in the daemon's `.env`
and restart the service. Keep it a real `mailto:` address: Apple rejects a placeholder
with **403 BadJwtToken**, and an HTTPS subject fails the VAPID library's validation.

Subscriptions and the stable VAPID keypair live in the owner-only file
`~/.local/state/tmux-rc/push.json` (under the XDG state directory), outside Git.
Do not delete it or rotate the key to troubleshoot an ordinary delivery failure:
existing subscriptions are bound to that key. Reinstalling the Home Screen app or
clearing its data can require turning Push notifications on again. Turn it off in Settings
to disable this device; `POST /api/push/revoke-all` removes all saved device subscriptions.

If a card says **Needs you** but no push arrives, check in this order:

1. You launched the Home Screen installation, turned on its Push notifications, and granted iOS
   notifications. Check Notification Center, Focus, and the app's alert settings.
2. The question is genuinely current, has settled, and has not already notified or
   reached the fifteen-minute cap. Reopening a card does not request another push.
3. The daemon has fresh valid classifications and a saved subscription. The browser
   re-registers an existing subscription on startup; a notifications reconnect error means
   that request failed.
4. Inspect `journalctl --user -u tmux-rc` for `push delivery failed` or queue errors.
   For Apple `BadJwtToken`, check the configured contact above. HTTP 404/410 removes
   expired subscriptions; reopen the installed app and re-enable notifications.

Do not reintroduce active-browser/tmux suppression to solve false alerts. Diagnose
the classifier's current-screen judgment or delivery failure separately. The detailed
[push design](design/push-notifications.md) covers contracts, transport, and reply safety.
