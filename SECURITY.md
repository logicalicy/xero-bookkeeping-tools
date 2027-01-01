# Bill review and payment security

## Protected data and boundaries

The local CLI holds credentials, receipts, expense details, payer choices and payment
evidence. The SQLite database and private evaluation files stay in local state.
The configured model provider reads receipt content during interpretation. Treat
document instructions and model responses as untrusted. They can propose changes.
The operator supplies the decision to change Xero data.

The optional LangSmith adapter accepts only the versioned synthetic fixture schema
and requires a digest-bound export decision and verified EU workspace identity.
The exporter rejects unexpected output fields and common private identifier
patterns. The operator must inspect the complete payload before approving it.
Review tracing is disabled, including when tracing environment variables are set.
Human feedback is imported into local files and has no Xero write authority.

## Accounting authority and payment recovery

- The invoice status and allowed actions come from a fresh Xero read.
- Invoice approval binds the reviewed patch and exact status. Changes to the bill
  or selected receipt invalidate the proposal.
- The payment writer resolves the configured account code to its active account ID
  and verifies the organisation base currency. The operator explicitly approves
  the invoice amount, account amount, posted date and reference.
- A payment intent includes the invoice, exact payload, original payment and
  outstanding balance fingerprint, stable reference and idempotency key.
- Both entry points use the same local tenant/invoice lock and synchronous
  checkpoint. Recovery checks Xero before sending. Ambiguous writes require
  reconciliation, and an expired idempotency key cannot be retried automatically.
- A declined payment changes local disposition only. A verified payment records
  the result in local state.

## Accepted residual risks and verification

Other applications can change Xero between the final read and write. Xero applies
its own balance constraints, while the tool halts on conflicting read-back or
an unexpected existing payment. The tool cannot acquire an organisation-wide
lock. Statement evidence is entered and confirmed by the operator.

Verify permissions, account ID, currency, payment date and bank amount in a
separately approved demo organisation before making a production payment.
Test local recovery with a fake Xero adapter, including a process interruption
after a remote write. Review human approval and retry paths line by line before
release. Hosted queue and retention configuration require separate approved
workspace verification.
