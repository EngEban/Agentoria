// Logic tests for the approval sequence (no DOM/component harness in
// this spike; the native dialog and backend checks are covered by the
// Rust and Python suites). Run: npm test
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createSingleFlight, decideAndResume } from '../src/approval-flow.ts';

function recordingCp(failOn) {
  const calls = [];
  const cp = async (method, path, body) => {
    calls.push({ method, path, body });
    if (failOn && path.includes(failOn)) throw new Error('decision refused');
    return {};
  };
  return { calls, cp };
}

test('approve then resume, in order, bound to the same approval', async () => {
  const { calls, cp } = recordingCp(null);
  await decideAndResume(cp, 'run-1', 'appr-1', 'approve');
  assert.deepEqual(
    calls.map((c) => c.path),
    ['/api/v1/agent-runs/run-1/approvals/appr-1/approve', '/api/v1/agent-runs/run-1/resume'],
  );
  assert.deepEqual(calls[1].body, { approval_id: 'appr-1' });
});

test('reject then resume so the run terminates without executing', async () => {
  const { calls, cp } = recordingCp(null);
  await decideAndResume(cp, 'run-1', 'appr-1', 'reject');
  assert.deepEqual(
    calls.map((c) => c.path),
    ['/api/v1/agent-runs/run-1/approvals/appr-1/reject', '/api/v1/agent-runs/run-1/resume'],
  );
});

test('failed approval never resumes', async () => {
  const { calls, cp } = recordingCp('/approve');
  await assert.rejects(decideAndResume(cp, 'run-1', 'appr-1', 'approve'));
  assert.equal(calls.length, 1);
  assert.ok(!calls.some((c) => c.path.endsWith('/resume')));
});

test('failed reject never resumes', async () => {
  const { calls, cp } = recordingCp('/reject');
  await assert.rejects(decideAndResume(cp, 'run-1', 'appr-1', 'reject'));
  assert.equal(calls.length, 1);
});

test('single-flight blocks duplicate confirmation submits', () => {
  const flight = createSingleFlight();
  assert.equal(flight.tryAcquire('agent-approval-run-1'), true);
  assert.equal(flight.tryAcquire('agent-approval-run-1'), false);
  assert.equal(flight.tryAcquire('other'), true);
  flight.release('agent-approval-run-1');
  assert.equal(flight.tryAcquire('agent-approval-run-1'), true);
});
