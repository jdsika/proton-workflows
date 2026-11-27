# Mail best practices for Proton Mail

How to organize a Proton Mail account so that nothing important gets missed,
based on what Proton actually supports (checked October 2026) and on established
email-management practice. Sources are listed at the end; claims marked
*(code)* come from Proton's open-source clients rather than the support docs
and may change without notice.

## What Proton offers

| Tool | What it does | Notes |
|---|---|---|
| **Folders** | Exactly one folder per message, plus `Starred`/`All mail` views. Nestable; can have color and per-folder notifications. [S1] | Max 3 levels including the parent. [S2] |
| **Labels** | Any number per message. They survive moves between folders but are removed in Trash. [S1] | Flat, no sub-labels *(code)*. Label and folder names must differ. [S2] |
| **Filters** | Simple UI: subject, sender, recipient or attachment → labels, one folder, mark read/starred, auto-reply. They run in order; on conflicts the last action wins. [S3] | Paid plans: up to 250 active filters (the docs also say "unlimited"; plan for 250). [S3, S4] |
| **Sieve filters** | Full scripts: `fileinto` (labels *and* folders), `imap4flags` (star, read), `header`/`exists` on any header, `envelope`, `regex`, `date`, `variables`, `include`, `vacation`, and Proton's `expire` (≤ 730 days). [S5] | No access to message bodies. The regex has no `\d \w \b`, and using them fails silently. [S5] |
| **Categories** | Automatic Primary / Social / Promotions / Newsletters / Transactions / Updates tabs, based on metadata, which learn from your moves. Transactions and Updates are off by default. Older mail goes to Primary. [S8] | How they interact with filters is undocumented. |
| **Newsletters view** | Lists your subscriptions, with one-click unsubscribe and "apply to future messages" moves. [S16] | Web app. |
| **Snooze** | Hides a conversation until a chosen time. [S14] | Web/mobile only, needs conversation view, not via Bridge. |
| **Star** | Flag that filters can set (`addflag "\\Flagged"`). [S5] | The simplest cross-device "needs attention" marker. |
| **Auto-delete** | Empties Spam and Trash after 30 days. [S18] | Paid plans, off by default. |
| **Calendar** | Auto-adds invitations; booking mails offer "Add to Proton Calendar". [S20, S21] | No date detection in free text. |
| **Bridge (IMAP)** | Labels appear as `Labels/…`, folders as `Folders/…`. COPY to a label adds it. COPY or MOVE to a folder moves the message and keeps labels. MOVE out of `Labels/…` removes that label. [S10] | No filter management via Bridge. Bulk re-filing works, but no rate limits are published. |

## Principles

1. **Reduce at the source first.** Unsubscribing (Newsletters view) and
   tuning notification settings at the sender (e.g. GitHub watch settings)
   removes more noise than any filter, and it never misfiles.
2. **The inbox is the action queue.** Only mail that needs a human stays
   there. Everything else is filed on arrival, and handled mail leaves.
   [B2, B3, B4]
3. **Importance is decided by rules, not by sender alone.** The same company
   sends bills and promotions, so rules combine sender and subject pattern
   (and headers such as `List-Unsubscribe`). An important message gets a
   status label plus a star and **stays in the inbox** until it's done.
4. **Few, shallow "home" folders, filled automatically.** One home per
   message, by area of life or work, two levels (three only to split a very
   large stream, e.g. notifications per organisation). Heavy manual
   filing doesn't make mail easier to find than search does. [B1]
5. **Labels carry cross-cutting facts and state.** Use them for things a
   folder can't express: `Action`, `Waiting`, `Bill`, `Contract`, `Tax`,
   `Official`. Keep them flat, with names distinct from folders. Don't
   duplicate a folder as a label.
6. **A backstop for what never arrives.** A filter can't flag a missing
   statement. Expected recurring documents (monthly card statement, yearly
   utility bill, tax forms, renewal dates) get a calendar reminder or an
   automated "expected documents" check. [B6]
7. **Weekly review.** Go through starred, `Action` and `Waiting` mail; check
   the filters still match; unsubscribe from what you never read. [B2, B4]

## How a message flows

```
new mail ─▶ noise? (bulk, notifications)  ─▶ Newsletters / Notifications folder, not starred
        ├─▶ needs action? (rule: sender + subject)
        │       ─▶ stays in INBOX, labels Action + Bill/Contract/Tax/Official, starred
        └─▶ otherwise ─▶ its home folder (+ topic labels)

done    ─▶ Archive (one key; type labels stay, so search finds it)
          stars and Action on archived mail are cleared by a periodic, reviewed plan
```

## Naming conventions

- **One source of truth.** All sorting lives in the rules file and compiles to
  one generated filter. Hand-made filters are retired: switched off first,
  deleted after a quiet week or two. The generated filter's name says it is
  generated and must not be edited in the web app.
- **Rules:** `<area>: <what> (<who>)`. The area is the purpose, e.g. `Bill`,
  `Tax`, `Security`, `Kids`, `Home`, `Unverified`; the parentheses name the
  senders, e.g. `Bill: card statement (Example Bank)`. Reasons, such as a weak
  DMARC policy, go in comments, not in the name.
- **Folders:** English category names, singular where natural (`Finance`,
  `Travel`, `Shopping`, `Accounts`). Proper names stay as written (an
  organisation, a school, a project). At most three levels. No folder per
  sender or vendor: a sender is a search, not a folder.
- **Labels:** one English word, capitalised, that says what kind of mail it
  is or what to do (`Action`, `Bill`, `Security`), never who sent it. A label
  never repeats a folder, and never shares its name with a top-level folder
  (the server refuses that).
- **Renames** only through the write gate: create the new folder or label,
  point the filter at it, move the mail, then delete the empty old one.
  Never rename something a live filter still names.

## Implementation notes

**Label and star without moving** (stays in the inbox):

```sieve
require ["fileinto", "imap4flags"];
if allof (address :domain "from" "examplebank.de",
          header :contains "subject" "Rechnung") {
    fileinto "Action";          # label
    fileinto "Bill";            # label
    addflag "\\Flagged";        # star
}
```

**Move and label**: one `fileinto` per label plus one for the folder. Write
nested folders as paths, e.g. `fileinto "Work/Project";`. Stop further
filters with `stop;` only once routing is final. [S5]

**Notification mail with reason codes** (e.g. GitHub puts the reason in the
recipient's local part). Route on the reason, not just the sender:

```sieve
if address :is "from" "notifications@github.com" {
    if address :matches :localpart ["to", "cc"]
         ["review_requested*", "mention*", "team_mention*", "assign*", "security_alert*"] {
        fileinto "Action";
        addflag "\\Flagged";
    } else {
        fileinto "Notifications/GitHub";
    }
}
```

**Re-filing existing mail via Bridge**:
- COPY into `Labels/X` to add a label.
- MOVE between folders; labels are kept.
- Never MOVE out of `Labels/X` unless you mean to remove the label.
- Turn on "Keep messages in Sent/Drafts" before moving threads that contain
  sent mail. [S6]
- Work in small batches and compare counts with the web app.
- In this repo, every such change goes through the [write gate](write-gate.md).

## Open points (unverified)

- How Categories interact with filters, labels and Bridge.
- Behavior of the web app's "Apply to existing messages" at scale *(code)*.
- Which header carries a Proton Pass alias (To or X-Original-To). Check with
  "View headers" before writing recipient-based rules.
- Whether filters run on sent mail.

## Sources

Proton support and blog:
- [S1] https://proton.me/support/using-folders-labels
- [S2] https://proton.me/support/troubleshooting-easy-switch
- [S3] https://proton.me/support/email-inbox-filters
- [S4] https://proton.me/support/proton-plans
- [S5] https://proton.me/support/sieve-advanced-custom-filters
- [S6] https://proton.me/support/include-moved-messages
- [S8] https://proton.me/support/mail-categories
- [S10] https://proton.me/support/labels-in-bridge
- [S14] https://proton.me/support/snooze-emails
- [S16] https://proton.me/support/mail-newsletters-view
- [S18] https://proton.me/support/auto-delete-unwanted-messages
- [S20] https://proton.me/support/auto-add-invites
- [S21] https://proton.me/support/add-event-from-inbox

Proton open-source code *(code)*:
- https://github.com/ProtonMail/WebClients (packages/sieve, containers/filters, shared/lib/constants.ts)
- https://github.com/ProtonMail/proton-bridge (internal/services/imapservice/connector.go)

Email-management practice:
- [B1] Whittaker et al., "Am I wasting my time organizing email?", CHI 2011 — https://research.ibm.com/publications/am-i-wasting-my-time-organizing-email-a-study-of-email-refinding
- [B2] David Allen Co., "Getting Your Inbox to Zero" — https://gettingthingsdone.com/wp-content/uploads/2014/10/2017-Getting-Your-Inbox-to-Zero.pdf
- [B3] MIT Sloan, "Inbox Zero: Is It Worth the Effort?" — https://sloanreview.mit.edu/article/inbox-zero-is-it-worth-the-effort
- [B4] Proton, "Inbox zero" — https://proton.me/blog/inbox-zero
- [B6] CFPB, missing credit card bill — https://www.consumerfinance.gov/ask-cfpb/what-can-i-do-if-i-dont-receive-my-credit-card-bill-en-43/
