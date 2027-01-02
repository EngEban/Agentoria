// Agent tool approval sequencing (Checkpoint B).
//
// The frontend only *requests* a decision through the native proxy;
// the exact action is shown and confirmed in the native dialog, and
// the backend revalidates the persisted approval on decide and on
// resume. This module pins the client-side sequence so it can be
// tested without a DOM: resume is sent only after a successful
// decision, and one in-flight action per key blocks double-submits.

export type CpFn = (method: string, path: string, body?: unknown) => Promise<unknown>;

/**
 * Approve/reject, then resume. If the decision request fails (native
 * confirmation declined, stale/expired/consumed approval, backend
 * error), resume is never sent. Reject still resumes so the backend
 * terminates the run as approval_rejected without executing the tool.
 */
export async function decideAndResume(
  cp: CpFn,
  runId: string,
  approvalId: string,
  decision: 'approve' | 'reject',
): Promise<void> {
  const run = encodeURIComponent(runId);
  const approval = encodeURIComponent(approvalId);
  await cp('POST', `/api/v1/agent-runs/${run}/approvals/${approval}/${decision}`, {
    reason: '',
  });
  await cp('POST', `/api/v1/agent-runs/${run}/resume`, { approval_id: approvalId });
}

/** Synchronous single-flight guard: React state alone lets a
 * double-click through before the re-render disables the button. */
export function createSingleFlight() {
  const inFlight = new Set<string>();
  return {
    tryAcquire(key: string): boolean {
      if (inFlight.has(key)) return false;
      inFlight.add(key);
      return true;
    },
    release(key: string): void {
      inFlight.delete(key);
    },
    has(key: string): boolean {
      return inFlight.has(key);
    },
  };
}
