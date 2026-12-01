'use client';

import Link from 'next/link';
import { useEffect, useState } from 'react';

async function get(path) {
  const response = await fetch(path, { cache: 'no-store' });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.message || body.detail || 'Technical evaluation is unavailable.');
  return body;
}

export default function ModelPerformancePage() {
  const [summary, setSummary] = useState([]);
  const [runs, setRuns] = useState([]);
  const [experiments, setExperiments] = useState([]);
  const [candidate, setCandidate] = useState('');
  const [baseline, setBaseline] = useState('');
  const [comparison, setComparison] = useState(null);
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    Promise.all([
      get('/api/v1/evaluation/models/technical-summary'),
      get('/api/v1/evaluation/models/technical-runs?limit=50'),
      get('/api/v1/evaluation/experiments'),
    ]).then(([s, r, e]) => {
      if (!active) return;
      setSummary(s); setRuns(r); setExperiments(e);
      setCandidate(e[0]?.id || ''); setBaseline(e[1]?.id || '');
    }).catch((failure) => { if (active) setError(failure.message); });
    return () => { active = false; };
  }, []);

  async function compare() {
    setError(''); setComparison(null);
    try {
      const result = await get(`/api/v1/evaluation/experiments/${candidate}/technical-compare/${baseline}`);
      setComparison(result);
    } catch (failure) { setError(failure.message); }
  }
  const value = (number) => typeof number === 'number' ? `${(number * 100).toFixed(1)}%` : 'Not recorded';
  const latency = (number) => typeof number === 'number' ? `${number.toFixed(1)} ms` : 'Not recorded';

  return <main className="shell eval-shell">
    <nav className="topbar" aria-label="Evaluation navigation"><Link className="brand" href="/"><span className="brand-mark">C</span>CineSense</Link><div className="nav-links"><Link href="/evaluation">Benchmark</Link><Link href="/evaluation/live">Live query</Link><Link href="/improvements">Improvements</Link><Link href="/models" aria-current="page">Model performance</Link></div></nav>
    <header className="eval-heading"><p className="eyebrow">TECHNICAL MODEL EVALUATION</p><h1>Measure the run.<br/><em>Keep the judgment human.</em></h1><p>These traces report schema, evidence-span, deterministic-gate, failure, and latency behavior. They do not measure whether a model understood a person or whether recommendations were relevant.</p></header>
    {error && <p className="eval-notice" role="alert">{error}</p>}
    <section className="eval-list-panel"><h2>Technical run groups</h2>{summary.length ? <div className="metric-table"><table><thead><tr><th>Provider / model</th><th>Revision</th><th>Prompt</th><th>Dataset</th><th>Runs / failures</th><th>Schema valid</th><th>Evidence valid</th><th>Gate passed</th><th>Inference / load / query embedding</th></tr></thead><tbody>{summary.map((row, index) => <tr key={`${row.model_id}-${row.dataset_version}-${index}`}><td>{row.provider}<br/>{row.model_id || 'Deterministic parser'}</td><td>{row.model_revision || '—'}</td><td>{row.prompt_version || '—'}</td><td>{row.dataset_version}</td><td>{row.run_count} / {row.failures}</td><td>{value(row.schema_valid_rate)}</td><td>{value(row.evidence_span_valid_rate)}</td><td>{value(row.deterministic_gate_pass_rate)}</td><td>{latency(row.mean_inference_latency_ms)} / {latency(row.mean_model_load_latency_ms)} / {latency(row.mean_query_embedding_latency_ms)}</td></tr>)}</tbody></table></div> : <p>No explicit benchmark technical traces have been recorded yet.</p>}</section>
    <section className="eval-list-panel"><h2>Compare technical runs</h2><p>Runs are paired only for the same query and dataset version. Comparison does not calculate human accuracy or recommendation relevance.</p><div className="experiment-form"><label>Candidate experiment<select value={candidate} onChange={(event) => setCandidate(event.target.value)}><option value="">Choose</option>{experiments.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label><label>Baseline experiment<select value={baseline} onChange={(event) => setBaseline(event.target.value)}><option value="">Choose</option>{experiments.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label><button type="button" disabled={!candidate || !baseline || candidate === baseline} onClick={compare}>Compare technical traces</button></div>
      {comparison && <><p>{comparison.paired_technical_runs} paired technical runs. {comparison.semantics}</p><div className="metric-table"><table><thead><tr><th>Case</th><th>Candidate schema/evidence/gate</th><th>Baseline schema/evidence/gate</th><th>Candidate latency (inference / model load / query embedding)</th><th>Baseline latency</th><th>Failures</th></tr></thead><tbody>{comparison.comparisons.map((row) => <tr key={row.stable_key}><td>{row.stable_key}</td><td>{String(row.candidate.schema_valid)} / {String(row.candidate.evidence_span_valid)} / {String(row.candidate.gate_passed)}</td><td>{String(row.baseline.schema_valid)} / {String(row.baseline.evidence_span_valid)} / {String(row.baseline.gate_passed)}</td><td>{latency(row.candidate.inference_latency_ms)} / {latency(row.candidate.model_load_latency_ms)} / {latency(row.candidate.query_embedding_ms)}</td><td>{latency(row.baseline.inference_latency_ms)} / {latency(row.baseline.model_load_latency_ms)} / {latency(row.baseline.query_embedding_ms)}</td><td>{row.candidate.failure_category || 'None'} / {row.baseline.failure_category || 'None'}</td></tr>)}</tbody></table></div></>}
    </section>
    <section className="eval-list-panel"><h2>Recent technical evaluation runs</h2><p>Detailed raw output is retained only for versioned public benchmark runs. Explicit live evaluation runs retain validation and timing fields but omit raw model output.</p>{runs.map((run) => <details key={run.run_id}><summary>{run.stable_key || run.run_id} · {run.status} · {run.model_id || run.provider} · {run.started_at}</summary><pre>{JSON.stringify({ model_id: run.model_id, model_revision: run.model_revision, prompt_version: run.prompt_version, dataset_version: run.dataset_version, technical_trace: run.technical_trace, timings: run.timings }, null, 2)}</pre></details>)}</section>
    <section className="eval-list-panel"><h2>Human quality status</h2><p>Human understanding accuracy and recommendation relevance are separate from these technical metrics. This view does not create judgments, calculate human quality, or promote experiments.</p><Link href="/evaluation">Open human evaluation workspace</Link></section>
  </main>;
}
