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
type Approval = { id: string; action: string; status: string };
type AgentRun = { id: string; status: string; provider: string; model: string };
type Execution = { id: string; operation: string; status: string; task_id: string };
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
  const [name, setName] = useState('');
  const [selected, setSelected] = useState('');
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set());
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
      cp<{ items: Project[] }>('GET', '/api/v1/projects'),
      cp<{ items: Approval[] }>('GET', '/api/v1/approvals?status=pending'),
      cp<{ items: Activity[] }>('GET', '/api/v1/activity'),
      cp<{ items: Execution[] }>('GET', '/api/v1/executions'),
      cp<{ items: AgentRun[] }>('GET', '/api/v1/agent-runs'),
    ]);
    if (!mounted.current || seq !== refreshSeq.current) return; // stale
    const [p, a, act, ex, ar] = results;
    if (p.status === 'fulfilled') setProjects(p.value.items ?? []);
    if (a.status === 'fulfilled') setApprovals(a.value.items ?? []);
    if (act.status === 'fulfilled') setActivity(act.value.items ?? []);
    if (ex.status === 'fulfilled') setExecutions(ex.value.items ?? []);
    if (ar.status === 'fulfilled') setRuns(ar.value.items ?? []);
    const failed = results.find((r) => r.status === 'rejected');
    setError(
      failed && failed.status === 'rejected'
        ? `Some Control Plane data could not be loaded: ${errorText(failed.reason)}`
        : '',
    );
  }, []);

  useEffect(() => {
    void refresh();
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
      if (busy.has(key)) return;
      setBusy((prev) => new Set(prev).add(key));
      try {
        await run();
        if (mounted.current) setError('');
        await refresh();
      } catch (err) {
        if (mounted.current) setError(errorText(err));
      } finally {
        if (mounted.current) {
          setBusy((prev) => {
            const next = new Set(prev);
            next.delete(key);
            return next;
          });
        }
      }
    },
    [busy, refresh],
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
            {a.action}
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
          </li>
        ))}
      </ul>
      <h3>Agent runs</h3>
      {runs.length === 0 && !error && <p>No agent runs yet.</p>}
      <ul>
        {runs.map((r) => (
          <li key={r.id}>
            {r.provider}/{r.model} — {r.status}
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
