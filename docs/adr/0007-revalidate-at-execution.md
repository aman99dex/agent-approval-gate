# 0007. Re-check the invoice when the approved action runs

## Context
A human may answer days after the request. In that time the customer may pay, or
another credit may lower the balance. An approval says "yes, given what you showed me";
it should not override what is true now.

## Decision
Each risky tool re-reads the invoice inside the same `BEGIN IMMEDIATE` transaction that
inserts the side effect. Email: refuse unless the invoice is `open` with a balance above
zero. Credit: refuse unless it is `open` and the credit fits in the balance. A refusal
writes `side_effect_refused` to the audit chain and returns a tool message that says what
changed, so the model can tell the user.

## Alternatives rejected
- **Check in the approval node, before asking.** Catches nothing that happens while the
  request waits, which is the window that matters.
- **Check when the decision is recorded, then execute later.** There is still a gap
  between that check and the insert. Same transaction means no gap.
- **Cancel the pending approval when a payment lands.** Needs a hook in the payments
  system; the execution-time check is still required as the last line.

## Consequences
- A replay after a crash checks the idempotency key before re-validating, so an email
  that was really sent is reported as sent, even if the invoice was paid since
  (see WHAT_BROKE.md #3).
- The approver may see a request in Slack that turns into "refused" after they approve.
  The message in Slack still says "Approved by"; the refusal shows in the audit trail
  and in the agent's final answer.
