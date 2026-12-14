# Existing POS customer portal activation proposal

**Approval pending.** Implementation depends on approval of the ownership verification policy.

POS sales, loyalty transactions, and claimed guest purchases are associated with a customer ID. Portal registration creates a new customer record for a new phone number and blocks self-service registration against any existing normalized phone number. The portal has no staff-assisted activation flow today. The receipt QR flow claims an individual guest purchase through an authenticated portal account.

## Proposed staff-assisted flow

1. The customer starts a short-lived HTTPS activation session on their own device during a store visit. The browser displays a pairing code for the manager. BMS keeps a separate redemption secret in the customer session, outside staff screens, URLs and logs. Limit code issuance and attempts.
2. An authorized manager verifies the customer in person using evidence linked to the existing customer record. Require evidence already tied to that customer, such as an in-person identity check against an identity previously verified on the account, plus corroboration of a prior purchase linked to that customer. A phone number, matching name, knowledge of a purchase, or a guest receipt or QR code alone is insufficient. If records lack qualifying evidence or ownership is disputed, leave the account protected and escalate for review.
3. The manager pairs the verified customer ID with the customer's session using the pairing code. Approval binds to that one customer ID and expires quickly. Revoke any earlier unused approval for that customer. Record the approving staff actor, customer ID, evidence category, timestamp and outcome. Exclude copies of identity documents, codes and passwords from the audit trail.
4. The customer chooses their password privately on the same device. The application atomically consumes the approval and writes a password hash to the existing customer record only if it is still eligible and its identity details have not changed. Staff can see the activation status. Existing active portal accounts follow a separately verified recovery policy.
5. Keep the existing customer ID, sales, loyalty ledger and guest-claim relationships. Existing unclaimed guest purchases continue through their separate QR claim flow. Audit successful and failed activation events.

Approval must establish acceptable evidence for legacy records, who can approve or independently review a request, and how to handle insufficient evidence, disputed ownership and recovery. The proposed flow uses in-person delivery and existing BMS infrastructure.
