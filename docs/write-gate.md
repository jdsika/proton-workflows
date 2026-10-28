# Write gate

Reading for analysis is always allowed. **Every write to a live system must be
reviewed and explicitly approved before it runs.** This applies to Mail
(moves, labels, flags, folders, filters), Drive, Calendar and Pass alike.

## Steps

1. **Plan (read-only).** A dry run writes a plan file to `data/plans/`.
   It lists every single action: which message, from where, to where, and
   which rule caused it. It never contacts the server in write mode.
2. **Review.** A human-readable summary of the plan goes into the PR or chat:
   counts per rule, per source and per target, plus samples. Edge cases
   (personal mail, unread mail, mail from the last 30 days) are called out.
3. **Adversarial review.** An independent reviewer with fresh context (a
   separate agent or another person, not the plan's author) tries to break
   the plan: wrong matches, syntax the server rejects, conflicts with
   existing filters, spam or phishing that could be promoted, irreversible
   side effects. Each finding is fixed (which produces a new plan and a new
   review) or explicitly accepted. The review is stored next to the plan.
4. **Approve.** The account owner explicitly approves *that* plan,
   identified by its SHA-256, after reading the review. Approval never carries over to a different or regenerated plan.
5. **Apply.** The apply step refuses to run unless the plan file's hash
   matches the approved hash. Before each action it re-checks that the
   message is still where the plan expects it; mismatches are skipped and
   reported, never guessed. It works in small batches, stops at the first
   error and journals every completed action to `data/journal/`.
6. **Undo.** The journal can be replayed in reverse to restore the previous
   state.

## Hard limits

- No permanent deletion (expunging from a folder, emptying Trash) without its
  own separate, explicit approval.
- `Sent`, `Drafts`, `Spam` and `Trash` are not touched by sorting rules.
- Read-only code paths use `bridge.connect()` (read-only). Only the apply
  step may request `writable=True`.
