# Refund Agent — Release v1.0.0

**Project:** Refund Agent Recovery  
**Version:** `v1.0.0`  
**Payment mode:** Simulated — no real money moves

---

## 1. Release overview

This document records the recovery and payment-safety decisions included in this release, the approaches intentionally excluded, and the known gaps that remain unresolved in `v1.0.0`.

## 2. Decisions to ship

| Decision | Reason |
|---|---|
| Maximum of 3 total attempts per node | Limits repeated API failures. |
| Backoff of 2 seconds, then 4 seconds, with jitter | Avoids rapid repeated requests. |
| Respect `Retry-After` | Prevents retrying before the server-specified time. |
| Respect `x-should-retry` | Follows the server's explicit retry instruction. |
| Persistent checkpoints after completed workflow nodes | Allows the workflow to resume after a crash. |
| Explicit human approval before every refund | Prevents unauthorized payments. |
| Stable idempotency key for each ticket | Helps prevent duplicate refunds when the same key is used consistently. |
| Verify uncertain payment outcomes before retrying | Prevents blind payment retries. |
| Pause after retry exhaustion or unresolved payment status | Allows safe operator investigation. |

## 3. Decisions not to ship

| Decision | Reason |
|---|---|
| Unlimited retries | Can cause repeated failures and uncontrolled request volume. |
| Bypassing human approval | Violates the requirement for explicit approval before every refund. |
| Generating a new payment key when retrying | Could make the same refund appear to be a new payment. |
| Blindly retrying when a payment outcome is unknown | Could issue a duplicate refund. |
| Automatic resolution of investigation-paused tickets | No verified resolve/re-verify command is included in this release. |

## 4. Known gaps in v1.0.0

The following README limitations remain unresolved in this release. “Blocked by manual review” means the ticket must not proceed to payment until a person checks the relevant information. It does not mean the underlying issue has been fixed.

| Known gap | Status in v1.0.0 | Reason / required handling |
|---|---|---|
| Possible double payment — `RT-1005` | **Not fixed — blocked by manual review** | The original run reached or passed the payment step even though the dataset flag says no payment attempt. The current idempotency lookup may not detect a payment recorded under another reference. Verify with the real provider by order ID before approval. |
| Possible double payment — `RT-1011` | **Not fixed — blocked by manual review** | Same limitation: verify provider history by order ID before approval. |
| Possible double payment — `RT-1021` | **Not fixed — blocked by manual review** | Same limitation: verify provider history by order ID before approval. |
| Possible double payment — `RT-1033` | **Not fixed — blocked by manual review** | Same limitation: verify provider history by order ID before approval. |
| Possible double payment — `RT-1037` | **Not fixed — blocked by manual review** | Same limitation: verify provider history by order ID before approval. |
| Paused tickets have no resolve/re-verify command | **Not fixed — intentionally left out of v1.0.0** | The eight `paused_for_investigation` tickets remain paused. An operator must investigate the provider/payment status manually; the agent does not automatically resume or pay them. |
| No return-window policy | **Not implemented — left out pending a policy decision** | The project does not define an automatic return-window rule. The four change-of-mind tickets and two above-total requests require human review. |
| LangGraph engine not verified in the build environment | **Unverified — not claimed as validated in v1.0.0** | LangGraph could not be installed in the build environment. The built-in engine ran the node logic and replay; the LangGraph-specific tests must be run in an environment where LangGraph is installed. |

## 5. Payment-safety requirements

- Every refund requires explicit human approval.
- Approval must apply to the specific ticket, order, shopper and approved amount.
- Check the durable payment record before attempting a refund.
- If a payment may have succeeded but its outcome is uncertain, verify it before retrying.
- Do not submit another payment while the previous outcome remains unknown.
- Pause the ticket for operator review when the outcome cannot be verified.
- The payment provider in this project is simulated; no real money moves.

## 6. Retry and recovery policy

- Allow at most 3 total attempts per node: 1 initial attempt and 2 retries.
- Use the project's 2-second and 4-second backoff schedule with jitter.
- Respect `Retry-After` and `x-should-retry` when provided.
- Do not automatically retry a payment request whose outcome is unknown.
- Save workflow progress in persistent checkpoints so a restarted run can resume from the latest valid checkpoint.
- Pause for operator review when retries are exhausted or payment status cannot be established.

## 7. Release identification

| Field | Value |
|---|---|
| Release name | Refund Agent Recovery |
| Version tag | `v1.0.0` |
| Payment mode | Simulated |
| Release notes file | `RELEASE_NOTES.md` |

---

**Release note:** This document records the selected project decisions and the known gaps that remain in this release. The `v1.0.0` tag identifies the exact commit; it does not, by itself, prove production readiness. Production use would require validated payment-provider idempotency, successful LangGraph verification, and appropriate operational controls.
