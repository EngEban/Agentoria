import React, { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { invoke } from '@tauri-apps/api/core';
import { ControlPlane } from './control-plane';

type Info = {
  name: string;
  version: string;
  platform: string;
  nativeRuntime: boolean;
  backendStatus: string;
};
type BackendStatus = { state: string; restarts: number; detail: string };

const fallback: Info = {
  name: 'Agentoria Validation',
  version: '0.1.0',
  platform: 'browser-preview',
  nativeRuntime: false,
  backendStatus: 'unavailable',
};
const fallbackStatus: BackendStatus = {
  state: 'unavailable',
  restarts: 0,
  detail: 'native runtime not available in preview',
};
// Bounded polling: the Rust host reports "ready" only after the backend
// sidecar passes its health + authenticated-status checks. The session
// secret and backend port never reach the WebView.
const MAX_POLLS = 100000; // status must stay live; ready is not terminal
const POLL_MS = 500;

function App() {
  const [info, setInfo] = useState(fallback);
  const [status, setStatus] = useState(fallbackStatus);
  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    invoke<Info>('app_info')
      .then((value) => {
        if (!cancelled) setInfo(value);
      })
      .catch(() => {
        if (!cancelled) setInfo(fallback);
      });
    let polls = 0;
    const poll = () => {
      polls += 1;
      invoke<BackendStatus>('backend_status')
        .then((value) => {
          if (cancelled) return;
          setStatus(value);
          const terminal = value.state === 'stopped';
          if (!terminal && polls < MAX_POLLS) {
            timer = window.setTimeout(poll, POLL_MS);
          }
        })
        .catch(() => {
          if (!cancelled && polls < MAX_POLLS) timer = window.setTimeout(poll, POLL_MS);
        });
    };
    poll();
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, []);
  return (
    <main style={{ fontFamily: 'system-ui', maxWidth: 720, margin: '48px auto', padding: 24 }}>
      <h1>{info.name}</h1>
      <dl>
        <dt>Version</dt>
        <dd>{info.version}</dd>
        <dt>Platform</dt>
        <dd>{info.platform}</dd>
        <dt>Native runtime</dt>
        <dd>{info.nativeRuntime ? 'available' : 'not available in preview'}</dd>
        <dt>Backend</dt>
        <dd>
          {status.state}
          {status.detail ? ` — ${status.detail}` : ''}
        </dd>
        <dt>Sidecar restarts</dt>
        <dd>{status.restarts}</dd>
      </dl>
      <ControlPlane />
    </main>
  );
}
createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);
