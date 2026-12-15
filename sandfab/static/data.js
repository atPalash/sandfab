import { api } from "./shared.js";

let current = { pipelines: [], kpis: { total: 0, running: 0, paused: 0, failed: 0, passed: 0, idle: 0 } };
export function dashboard() { return current; }
export function findPipeline(name) { return current.pipelines.find(p => p.name === name); }

export function acceptSnapshot(snapshot) {
  current = snapshot;
}

export async function fetchPipelines() {
  const before = current;
  const response = await api("/api/pipelines");
  // A newer event may have arrived while this request was in flight.
  if (response.ok && response.data && before === current) acceptSnapshot(response.data);
}
