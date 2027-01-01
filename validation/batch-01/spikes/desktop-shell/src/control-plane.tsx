import React, { useCallback, useEffect, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';

// Control Plane views (Batch 02). All data flows through the native proxy
// command; the backend secret never reaches the WebView. When the native
// command is unavailable (browser preview), views show an honest empty state.
type Project = { id: string; name: string; status: string; version: number };
type Task = { id: string; title: string; status: string; priority: string; version: number };
type Approval = { id: string; action: string; status: string };
type Execution = { id: string; operation: string; status: string; task_id: string };
type Activity = { id: string; event_type: string; actor: string; created_at: string };

async function cp<T>(method: string, path: string, body?: unknown): Promise<T> {
  return invoke<T>('control_plane_request', { method, path, body: body ?? null });
}

export function ControlPlane() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [activity, setActivity] = useState<Activity[]>([]);
  const [executions, setExecutions] = useState<Execution[]>([]);
  const [error, setError] = useState('');
  const [name, setName] = useState('');
  const [selected, setSelected] = useState('');

  const refresh = useCallback(async () => {
    try {
      const p = await cp<{ items: Project[] }>('GET', '/api/v1/projects');
      setProjects(p.items);
      const a = await cp<{ items: Approval[] }>('GET', '/api/v1/approvals?status=pending');
      setApprovals(a.items);
      const act = await cp<{ items: Activity[] }>('GET', '/api/v1/activity');
      setActivity(act.items);
      const ex = await cp<{ items: Execution[] }>('GET', '/api/v1/executions');
      setExecutions(ex.items);
      setError('');
    } catch {
      setError('Control Plane unavailable in this runtime.');
    }
  }, []);

  useEffect(() => { void refresh(); }, [refresh]);

  useEffect(() => {
    if (!selected) { setTasks([]); return; }
    cp<{ items: Task[] }>('GET', `/api/v1/projects/${selected}/tasks`)
      .then((r) => setTasks(r.items)).catch(() => setTasks([]));
  }, [selected, projects]);

  return (
    <section>
      <h2>Control Plane</h2>
      {error && <p role="alert">{error}</p>}
      <h3>Projects</h3>
      {projects.length === 0 && !error && <p>No projects yet.</p>}
      <ul>
        {projects.map((p) => (
          <li key={p.id}>
            <button onClick={() => setSelected(p.id)}>{p.name}</button> ({p.status})
          </li>
        ))}
      </ul>
      <input value={name} onChange={(e) => setName(e.target.value)} placeholder="Project name" />
      <button onClick={async () => {
        await cp('POST', '/api/v1/projects', { name }); setName(''); void refresh();
      }}>Create project</button>
      <h3>Tasks</h3>
      <ul>{tasks.map((t) => <li key={t.id}>{t.title} — {t.status} ({t.priority})</li>)}</ul>
      <h3>Pending approvals</h3>
      <ul>
        {approvals.map((a) => (
          <li key={a.id}>{a.action}
            <button onClick={async () => {
              await cp('POST', `/api/v1/approvals/${a.id}/approve`, { reason: '' }); void refresh();
            }}>Approve</button>
            <button onClick={async () => {
              await cp('POST', `/api/v1/approvals/${a.id}/reject`, { reason: '' }); void refresh();
            }}>Reject</button>
          </li>
        ))}
      </ul>
      <h3>Executions</h3>
      {executions.length === 0 && !error && <p>No executions yet.</p>}
      <ul>
        {executions.map((e) => (
          <li key={e.id}>{e.operation} — {e.status}
            {(e.status === 'running' || e.status === 'authorized') && (
              <button onClick={async () => {
                await cp('POST', `/api/v1/executions/${e.id}/cancel`, {}); void refresh();
              }}>Cancel</button>
            )}
          </li>
        ))}
      </ul>
      <h3>Activity</h3>
      <ul>{activity.map((a) => <li key={a.id}>{a.event_type} by {a.actor}</li>)}</ul>
    </section>
  );
}
