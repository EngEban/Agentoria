import React, { useCallback, useEffect, useRef, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';

// Control Plane views (Batch 02). All data flows through the native proxy
// command; the backend secret never reaches the WebView. Approval
// decisions additionally require native owner confirmation outside the
// WebView (enforced in Rust); a declined confirmation surfaces as an
// error here. When the native command is unavailable (browser preview),
// views show an honest empty state.
type Project = { id: string; name: string; status: string; version: number };
type Task = { id: string; title: string; status: string; priority: string; version: number };
type Approval = {
  id: string;
  action: string;
  status: string;
  target_type: string;
  target_id: string;
  target_name: string | null;
  requested_by: string;
  reason: string | null;
  execution: { operation: string; input_text: string; timeout_seconds: number } | null;
};
type AgentRun = {
  id: string;
  status: string;
  provider: string;
  model: string;
  classification: string;
  cost_actual: number | null;
  cost_reserved: number;
  pending_approval_id: string | null;
};
type Execution = { id: string; operation: string; status: string; task_id: string; requested_by: string; timeout_seconds: number };
type Activity = { id: string; event_type: string; actor: string; created_at: string };

async function cp<T>(method: string, path: string, body?: unknown): Promise<T> {
  return invoke<T>('control_plane_request', { method, path, body: body ?? null });
}

function errorText(err: unknown): string {
  if (typeof err === 'string' && err.trim()) return err;
  if (err instanceof Error && err.message) return err.message;
  return 'Control Plane unavailable in this runtime.';
}

export function ControlPlane() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [activity, setActivity] = useState<Activity[]>([]);
  const [executions, setExecutions] = useState<Execution[]>([]);
  const [runs, setRuns] = useState<AgentRun[]>([]);
  const [error, setError] = useState('');
  const [truncated, setTruncated] = useState(false);
  const [name, setName] = useState('');
  const [selected, setSelected] = useState('');
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set());
  const busyRef = useRef<Set<string>>(new Set());
  // Monotonic request sequences: a slow earlier response must never
  // overwrite newer state (stale refresh / stale task list).
  const refreshSeq = useRef(0);
  const tasksSeq = useRef(0);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const refresh = useCallback(async () => {
    const seq = ++refreshSeq.current;
    const results = await Promise.allSettled([
      cp<{ items: Project[]; total?: number }>('GET', '/api/v1/projects?limit=100'),
      cp<{ items: Approval[]; total?: number }>('GET', '/api/v1/approvals?status=pending&limit=100'),
      cp<{ items: Activity[]; total?: number }>('GET', '/api/v1/activity?limit=100'),
      cp<{ items: Execution[]; total?: number }>('GET', '/api/v1/executions?limit=100'),
      cp<{ items: AgentRun[] }>('GET', '/api/v1/agent-runs?limit=100'),
    ]);
    if (!mounted.current || seq !== refreshSeq.current) return; // stale
    const [p, a, act, ex, ar] = results;
    if (p.status === 'fulfilled') setProjects(p.value.items ?? []);
    if (a.status === 'fulfilled') setApprovals(a.value.items ?? []);
    if (act.status === 'fulfilled') setActivity(act.value.items ?? []);
    if (ex.status === 'fulfilled') setExecutions(ex.value.items ?? []);
    if (ar.status === 'fulfilled') setRuns(ar.value.items ?? []);
    setTruncated(
      results.some(
        (r) =>
          r.status === 'fulfilled' &&
          typeof (r.value as { total?: number }).total === 'number' &&
          ((r.value as { total?: number }).total ?? 0) >
            ((r.value as { items?: unknown[] }).items?.length ?? 0),
      ),
    );
    const failed = results.find((r) => r.status === 'rejected');
    setError(
      failed && failed.status === 'rejected'
        ? `Some Control Plane data could not be loaded: ${errorText(failed.reason)}`
        : '',
    );
  }, []);

  useEffect(() => {
    // Backend may still be starting when the view mounts: retry with
    // bounded backoff until data loads or ~30s pass, instead of
    // showing a permanently empty Control Plane.
    let cancelled = false;
    let timer: number | undefined;
    let attempt = 0;
    const tryRefresh = async () => {
      await refresh();
      if (cancelled) return;
      attempt += 1;
      // refresh() sets error on failure; retry while it keeps failing.
      if (attempt < 15) {
        timer = window.setTimeout(() => void tryRefresh(), Math.min(500 * attempt, 3000));
      }
    };
    void tryRefresh();
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [refresh]);

  useEffect(() => {
    const seq = ++tasksSeq.current;
    if (!selected) {
      setTasks([]);
      return;
    }
    cp<{ items: Task[] }>('GET', `/api/v1/projects/${encodeURIComponent(selected)}/tasks`)
      .then((r) => {
        if (mounted.current && seq === tasksSeq.current) setTasks(r.items ?? []);
      })
      .catch((err) => {
        if (mounted.current && seq === tasksSeq.current) {
          setTasks([]);
          setError(`Tasks could not be loaded: ${errorText(err)}`);
        }
      });
  }, [selected]);

  // One in-flight action per key: double-clicks / double-submits are
  // ignored while busy, errors are shown (never unhandled rejections),
  // and the list refreshes only after a successful mutation.
  const act = useCallback(
    async (key: string, run: () => Promise<unknown>) => {
      // Synchronous ref guard: React state alone lets a double-click
      // through before the re-render disables the button.
      if (busyRef.current.has(key)) return;
      busyRef.current.add(key);
      setBusy((prev) => new Set(prev).add(key));
      try {
        await run();
        if (mounted.current) setError('');
        await refresh();
      } catch (err) {
        if (mounted.current) setError(errorText(err));
      } finally {
        busyRef.current.delete(key);
        if (mounted.current) {
          setBusy((prev) => {
            const next = new Set(prev);
            next.delete(key);
            return next;
          });
        }
      }
    },
    [refresh],
  );

  const createProject = () => {
    const trimmed = name.trim();
    if (!trimmed) {
      setError('Project name is required.');
      return;
    }
    void act('create-project', async () => {
      await cp('POST', '/api/v1/projects', { name: trimmed });
      if (mounted.current) setName('');
    });
  };

  return (
    <section>
      <h2>Control Plane</h2>
      {error && <p role="alert">{error}</p>}
      {truncated && <p>Showing the first 100 items; more exist.</p>}
      <button onClick={() => void refresh()} disabled={busy.size > 0}>
        Refresh
      </button>
      <h3>Projects</h3>
      {projects.length === 0 && !error && <p>No projects yet.</p>}
      <ul>
        {projects.map((p) => (
          <li key={p.id}>
            <button onClick={() => setSelected(p.id)}>{p.name}</button> ({p.status})
          </li>
        ))}
      </ul>
      <input
        value={name}
        onChange={(e) => setName(e.target.value)}
        placeholder="Project name"
        disabled={busy.has('create-project')}
      />
      <button onClick={createProject} disabled={busy.has('create-project') || !name.trim()}>
        {busy.has('create-project') ? 'Creating…' : 'Create project'}
      </button>
      <h3>Tasks</h3>
      <ul>
        {tasks.map((t) => (
          <li key={t.id}>
            {t.title} — {t.status} ({t.priority})
          </li>
        ))}
      </ul>
      <h3>Pending approvals</h3>
      <ul>
        {approvals.map((a) => (
          <li key={a.id}>
            {a.action} on {a.target_type} {a.target_name ?? a.target_id} — requested by{' '}
            {a.requested_by}
            {a.execution &&
              ` (operation ${a.execution.operation}, timeout ${a.execution.timeout_seconds}s, input ${JSON.stringify(a.execution.input_text)})`}
            {a.reason ? ` — ${a.reason}` : ''}
            <button
              disabled={busy.has(`approval-${a.id}`)}
              onClick={() =>
                void act(`approval-${a.id}`, () =>
                  cp('POST', `/api/v1/approvals/${encodeURIComponent(a.id)}/approve`, {
                    reason: '',
                  }),
                )
              }
            >
              Approve
            </button>
            <button
              disabled={busy.has(`approval-${a.id}`)}
              onClick={() =>
                void act(`approval-${a.id}`, () =>
                  cp('POST', `/api/v1/approvals/${encodeURIComponent(a.id)}/reject`, {
                    reason: '',
                  }),
                )
              }
            >
              Reject
            </button>
          </li>
        ))}
      </ul>
      <h3>Executions</h3>
      {executions.length === 0 && !error && <p>No executions yet.</p>}
      <ul>
        {executions.map((e) => (
          <li key={e.id}>
            {e.operation} — {e.status}
            {(e.status === 'running' || e.status === 'authorized') && (
              <button
                disabled={busy.has(`cancel-${e.id}`)}
                onClick={() =>
                  void act(`cancel-${e.id}`, () =>
                    cp('POST', `/api/v1/executions/${encodeURIComponent(e.id)}/cancel`, {}),
                  )
                }
              >
                Cancel
              </button>
            )}
            {e.status === 'awaiting_review' && (
              <>
                <button
                  disabled={busy.has(`review-${e.id}`)}
                  onClick={() =>
                    void act(`review-${e.id}`, () =>
                      cp('POST', `/api/v1/executions/${encodeURIComponent(e.id)}/review`, {
                        decision: 'succeeded',
                      }),
                    )
                  }
                >
                  Accept result
                </button>
                <button
                  disabled={busy.has(`review-${e.id}`)}
                  onClick={() =>
                    void act(`review-${e.id}`, () =>
                      cp('POST', `/api/v1/executions/${encodeURIComponent(e.id)}/review`, {
                        decision: 'failed',
                      }),
                    )
                  }
                >
                  Reject result
                </button>
              </>
            )}
            {(e.status === 'failed' || e.status === 'interrupted' || e.status === 'unknown') && (
              <button
                disabled={busy.has(`retry-${e.id}`)}
                onClick={() =>
                  void act(`retry-${e.id}`, () =>
                    cp('POST', `/api/v1/executions/${encodeURIComponent(e.id)}/retry`, {
                      confirm_unknown_risk: e.status === 'unknown',
                    }),
                  )
                }
              >
                Retry
              </button>
            )}
          </li>
        ))}
      </ul>
      <h3>Agent runs</h3>
      {runs.length === 0 && !error && <p>No agent runs yet.</p>}
      <ul>
        {runs.map((r) => (
          <li key={r.id}>
            {r.provider}/{r.model} — {r.status} ({r.classification}, cost{' '}
            {r.cost_actual === null ? 'unknown' : r.cost_actual})
            {r.status === 'awaiting_approval' && r.pending_approval_id && (
              <>
                <button
                  disabled={busy.has(`agent-approval-${r.id}`)}
                  onClick={() =>
                    void act(`agent-approval-${r.id}`, async () => {
                      await cp(
                        'POST',
                        `/api/v1/agent-runs/${encodeURIComponent(r.id)}/approvals/${encodeURIComponent(r.pending_approval_id!)}/approve`,
                        { reason: '' },
                      );
                      await cp('POST', `/api/v1/agent-runs/${encodeURIComponent(r.id)}/resume`, {
                        approval_id: r.pending_approval_id,
                      });
                    })
                  }
                >
                  Approve tool
                </button>
                <button
                  disabled={busy.has(`agent-approval-${r.id}`)}
                  onClick={() =>
                    void act(`agent-approval-${r.id}`, async () => {
                      await cp(
                        'POST',
                        `/api/v1/agent-runs/${encodeURIComponent(r.id)}/approvals/${encodeURIComponent(r.pending_approval_id!)}/reject`,
                        { reason: '' },
                      );
                      await cp('POST', `/api/v1/agent-runs/${encodeURIComponent(r.id)}/resume`, {
                        approval_id: r.pending_approval_id,
                      });
                    })
                  }
                >
                  Reject tool
                </button>
              </>
            )}
            {(r.status === 'queued' ||
              r.status === 'running' ||
              r.status === 'awaiting_approval') && (
              <button
                disabled={busy.has(`agent-cancel-${r.id}`)}
                onClick={() =>
                  void act(`agent-cancel-${r.id}`, () =>
                    cp('POST', `/api/v1/agent-runs/${encodeURIComponent(r.id)}/cancel`, {}),
                  )
                }
              >
                Cancel run
              </button>
            )}
          </li>
        ))}
      </ul>
      <h3>Activity</h3>
      <ul>
        {activity.map((a) => (
          <li key={a.id}>
            {a.event_type} by {a.actor}
          </li>
        ))}
      </ul>
    </section>
  );
}
