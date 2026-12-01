'use client';

import Link from 'next/link';
import { useEffect, useMemo, useState } from 'react';

const RELEVANCE = [
  ['HIGHLY_RELEVANT', 'Highly relevant', 4],
  ['RELEVANT', 'Relevant', 3],
  ['PARTIALLY_RELEVANT', 'Partly relevant', 2],
  ['NOT_RELEVANT', 'Not relevant', 0],
  ['CANNOT_DETERMINE', 'Cannot determine', null],
];
const CONSTRAINTS = [
  ['ACCURATE', 'Accurate', 4],
  ['PARTIALLY_ACCURATE', 'Partly accurate', 2],
  ['INCORRECT', 'Incorrect', 0],
  ['NOT_APPLICABLE', 'Not applicable', null],
];

async function api(path, body, method = body ? 'POST' : 'GET') {
  const response = await fetch(path, { method, headers: { 'content-type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined, cache: 'no-store' });
  const value = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(value.message || value.detail || 'Evaluation service is unavailable.');
  return value;
}

export default function EvaluationPage() {
  const [queries, setQueries] = useState([]);
  const [experiments, setExperiments] = useState([]);
  const [filter, setFilter] = useState('PENDING');
  const [active, setActive] = useState(null);
  const [runs, setRuns] = useState([]);
  const [selectedExperiment, setSelectedExperiment] = useState('');
  const [run, setRun] = useState(null);
  const [reviewer, setReviewer] = useState('');
  const [drafts, setDrafts] = useState({});
  const [constraintDraft, setConstraintDraft] = useState({ category: '', reason: '' });
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);

  async function reload() {
    const [queryRows, experimentRows] = await Promise.all([
      api('/api/v1/evaluation/queries?origin=BENCHMARK'),
      api('/api/v1/evaluation/experiments'),
    ]);
    setQueries(queryRows);
    setExperiments(experimentRows);
    setSelectedExperiment((current) => current || experimentRows[0]?.id || '');
  }

  useEffect(() => {
    let live = true;
    Promise.all([
      api('/api/v1/evaluation/queries?origin=BENCHMARK'),
      api('/api/v1/evaluation/experiments'),
    ]).then(([queryRows, experimentRows]) => {
      if (live) {
        setQueries(queryRows);
        setExperiments(experimentRows);
        setSelectedExperiment(experimentRows[0]?.id || '');
      }
    }).catch((reason) => { if (live) setError(reason.message); });
    Promise.resolve().then(() => {
      if (!live) return;
      try { setReviewer(window.localStorage.getItem('cinesense-evaluation-reviewer') || ''); } catch { /* local storage can be disabled */ }
    });
    return () => { live = false; };
  }, []);

  async function loadRun(runId) {
    setBusy(true); setError(''); setNotice('');
    try {
      const value = await api(`/api/v1/evaluation/runs/${runId}`);
      setRun(value);
      const currentDrafts = {};
      for (const judgment of value.judgments || []) {
        currentDrafts[judgment.movie_id] = { category: judgment.category, reason: judgment.reason || '', notes: judgment.notes || '', saved: true };
      }
      setDrafts(currentDrafts);
      const constraint = value.constraint_judgment;
      setConstraintDraft(constraint ? { category: constraint.category, reason: constraint.reason || '' } : { category: '', reason: '' });
    } catch (reason) { setError(reason.message); }
    finally { setBusy(false); }
  }

  async function selectQuery(query) {
    setBusy(true); setError(''); setNotice(''); setActive(query); setRun(null); setRuns([]); setDrafts({});
    try {
      const history = await api(`/api/v1/evaluation/queries/${query.id}/runs`);
      setRuns(history);
      const latest = history.find((item) => item.status === 'COMPLETED');
      if (latest) await loadRun(latest.run_id);
      else setNotice('This query has no completed retrieval run yet. Create one to begin reviewing results.');
    } catch (reason) { setError(reason.message); }
    finally { setBusy(false); }
  }

  async function createRun() {
    if (!active || !selectedExperiment) return;
    setBusy(true); setError(''); setNotice('');
    try {
      const created = await api(`/api/v1/evaluation/queries/${active.id}/runs`, { experimentId: selectedExperiment });
      await reload();
      const history = await api(`/api/v1/evaluation/queries/${active.id}/runs`);
      setRuns(history);
      await loadRun(created.run_id);
      setNotice('Run saved. Review the query interpretation, then judge every returned movie using the catalog evidence.');
    } catch (reason) { setError(reason.message); }
    finally { setBusy(false); }
  }

  function chooseCategory(movieId, category) {
    setDrafts((current) => ({ ...current, [movieId]: { ...(current[movieId] || {}), category, saved: false } }));
  }

  async function saveJudgment(movie) {
    const draft = drafts[movie.movie_id];
    if (!run || reviewer.trim().length < 2 || !draft?.category || draft.reason?.trim().length < 5) {
      setError('Enter your reviewer name, choose a relevance label, and provide a rationale of at least five characters.');
      return;
    }
    const [, , score] = RELEVANCE.find(([key]) => key === draft.category);
    setBusy(true); setError(''); setNotice('');
    try {
      window.localStorage.setItem('cinesense-evaluation-reviewer', reviewer.trim());
      await api(`/api/v1/evaluation/runs/${run.id}/judgments`, {
        movie_id: movie.movie_id, category: draft.category, score, reviewer: reviewer.trim(),
        reason: draft.reason.trim(), notes: draft.notes || '', needs_review: draft.category === 'CANNOT_DETERMINE',
      });
      setDrafts((current) => ({ ...current, [movie.movie_id]: { ...current[movie.movie_id], saved: true } }));
      const refreshed = await api(`/api/v1/evaluation/runs/${run.id}`);
      setRun(refreshed);
      await reload();
      setNotice('Judgment saved with reviewer, rationale, and append-only history.');
    } catch (reason) { setError(reason.message); }
    finally { setBusy(false); }
  }

  async function saveConstraintJudgment() {
    if (!run || !constraintDraft.category || reviewer.trim().length < 2 || constraintDraft.reason.trim().length < 5) {
      setError('Choose an intent-accuracy label and provide a rationale of at least five characters.');
      return;
    }
    const [, , score] = CONSTRAINTS.find(([key]) => key === constraintDraft.category);
    setBusy(true); setError(''); setNotice('');
    try {
      window.localStorage.setItem('cinesense-evaluation-reviewer', reviewer.trim());
      await api(`/api/v1/evaluation/runs/${run.id}/constraint-judgment`, {
        category: constraintDraft.category, score, reviewer: reviewer.trim(), reason: constraintDraft.reason.trim(),
      });
      await loadRun(run.id);
      setNotice('Intent-accuracy judgment saved with its review history.');
    } catch (reason) { setError(reason.message); }
    finally { setBusy(false); }
  }

  const results = run?.result?.results || [];
  const judgedCount = useMemo(() => (run?.judgments || []).length, [run]);
  const visible = queries.filter((query) => filter === 'ALL' || query.status === filter);

  return <main className="shell eval-shell">
    <nav className="topbar" aria-label="Evaluation navigation"><Link className="brand" href="/"><span className="brand-mark">C</span>CineSense</Link><div className="nav-links"><Link href="/evaluation" aria-current="page">Benchmark</Link><Link href="/evaluation/live">Live query</Link><Link href="/improvements">Improvements</Link></div></nav>
    <header className="eval-heading"><p className="eyebrow">HUMAN REVIEW · FIXED DATASET</p><h1>Evaluation<br/><em>workbench.</em></h1><p>Use the same relevance scale for each result. Judge only what the description and evidence support; an unsure label stays out of the metrics until resolved.</p></header>
    <section className="judgment-scale" aria-labelledby="scale-title"><h2 id="scale-title">Judgment scale</h2><p><strong>Highly relevant (4)</strong> fits the request very well. <strong>Relevant (3)</strong> is a clear match. <strong>Partly relevant (2)</strong> matches only some aspects. <strong>Not relevant (0)</strong> does not fit. <strong>Cannot determine</strong> needs review and is excluded from metrics.</p><p>Intent accuracy is rated separately as accurate (4), partly accurate (2), incorrect (0), or not applicable. Every decision needs a human rationale.</p></section>
    {error && <p className="eval-notice" role="alert">{error}</p>}
    {notice && <p className="eval-notice" role="status">{notice}</p>}
    <section className="eval-layout">
      <div className="eval-list-panel"><div className="eval-toolbar"><h2>Benchmark queries <small>{queries.length}</small></h2><label>Status <select value={filter} onChange={(event) => setFilter(event.target.value)}><option value="ALL">All</option><option value="PENDING">Pending</option><option value="IN_PROGRESS">In progress</option><option value="NEEDS_REVIEW">Needs review</option><option value="COMPLETED">Completed</option></select></label></div>
        <ol className="query-list">{visible.map((query) => <li key={query.id}><button type="button" className={active?.id === query.id ? 'query-row selected' : 'query-row'} onClick={() => selectQuery(query)} disabled={busy} aria-pressed={active?.id === query.id}>
          <span><b>{query.stable_key || 'LIVE'}</b><strong>{query.query_text}</strong><small>{query.category} · {query.judgments} saved judgments · {query.run_count} runs</small></span><em>{query.status}</em></button></li>)}</ol>
      </div>
      <div className="eval-review-panel" aria-live="polite">
        <h2>{busy ? 'Loading evaluation…' : active ? active.stable_key : 'Choose a query'}</h2>
        {active && <>
          <blockquote>{active.query_text}</blockquote>
          <label className="eval-field" htmlFor="reviewer-name">Reviewer name<input id="reviewer-name" value={reviewer} onChange={(event) => setReviewer(event.target.value)} maxLength={120} minLength={2} autoComplete="name" required/></label>
          <div className="run-toolbar">
            <label htmlFor="experiment-select">Evaluation experiment</label>
            <select id="experiment-select" value={selectedExperiment} onChange={(event) => setSelectedExperiment(event.target.value)}>{experiments.map((experiment) => <option key={experiment.id} value={experiment.id}>{experiment.name}</option>)}</select>
            <button type="button" onClick={createRun} disabled={busy || !selectedExperiment}>Run this query</button>
          </div>
          {runs.length > 0 && <label className="eval-field" htmlFor="run-select">Resume a saved run
            <select id="run-select" value={run?.id || ''} onChange={(event) => event.target.value && loadRun(event.target.value)}>{runs.map((item) => <option key={item.run_id} value={item.run_id}>{item.status} · {item.judged_count}/{item.result_count} judged · {new Date(item.started_at).toLocaleString()}</option>)}</select>
          </label>}
          {run?.intent && <details><summary>Interpreted query · {run.provider || run.intent.interpretation?.provider || 'deterministic'}</summary><pre>{JSON.stringify({ required: run.intent.required_constraints, preferred: run.intent.preferred_attributes, excluded: run.intent.excluded_attributes, uncertainty: run.intent.uncertainty }, null, 2)}</pre></details>}
          {run && <p className="review-progress" role="status">{judgedCount} of {results.length} results have saved labels. Metrics require every result to be judged without an unresolved “cannot determine” label.</p>}
          {results.length ? results.map((movie) => {
            const draft = drafts[movie.movie_id] || {};
            const saved = (run.judgments || []).find((judgment) => judgment.movie_id === movie.movie_id);
            const history = (run.judgment_history || []).filter((entry) => entry.previous_value?.movie_id === movie.movie_id || entry.new_value?.movie_id === movie.movie_id);
            return <article className="eval-movie" key={movie.movie_id}>
              <div><span>#{movie.final_rank || movie.hybrid_rank}</span><h3>{movie.title} {movie.release_year || 'Year unknown'}</h3><p>{movie.ranking_explanation || movie.explanations?.[0]?.text}</p><details><summary>Evidence ({movie.evidence?.length || 0})</summary><ul>{(movie.evidence || []).map((evidence) => <li key={evidence.evidence_id}>{evidence.source_key} · {evidence.evidence_key}</li>)}</ul></details>
                {saved && <p className="saved-judgment">Saved: {saved.category.replaceAll('_', ' ').toLowerCase()} · reviewer {saved.reviewer}</p>}
                {history.length > 0 && <details><summary>Review history ({history.length} events)</summary><ol>{history.map((entry) => <li key={entry.id}>{entry.action} · {entry.reviewer} · {new Date(entry.created_at).toLocaleString()}</li>)}</ol></details>}
              </div>
              <fieldset className="judgment-form"><legend>How relevant is this movie?</legend><div className="judgment-buttons">{RELEVANCE.map(([key, label]) => <button type="button" key={key} aria-pressed={draft.category === key} className={draft.category === key ? 'selected' : ''} onClick={() => chooseCategory(movie.movie_id, key)}>{label}</button>)}</div>
                <label>Rationale<textarea value={draft.reason || ''} onChange={(event) => setDrafts((current) => ({ ...current, [movie.movie_id]: { ...current[movie.movie_id], reason: event.target.value, saved: false } }))} maxLength={1000} minLength={5} rows={2} placeholder="Explain the match or mismatch using the query and catalog evidence." required/></label>
                <label>Optional notes<input value={draft.notes || ''} onChange={(event) => setDrafts((current) => ({ ...current, [movie.movie_id]: { ...current[movie.movie_id], notes: event.target.value, saved: false } }))} maxLength={1000}/></label>
                <button type="button" onClick={() => saveJudgment(movie)} disabled={busy || !draft.category || draft.reason?.trim().length < 5}>{draft.saved ? 'Judgment saved' : 'Save judgment'}</button>
              </fieldset>
            </article>;
          }) : run && <p className="eval-empty">This run returned no evidence-supported movies. It cannot contribute a relevance metric.</p>}
          {run && results.length > 0 && <section className="constraint-judgment" aria-labelledby="constraint-heading"><h3 id="constraint-heading">Did the interpreted intent preserve the request?</h3><p>Compare the original wording with required, preferred, and excluded fields above. This is a separate human assessment of constraint extraction.</p><fieldset><legend>Intent accuracy</legend><div className="judgment-buttons">{CONSTRAINTS.map(([key, label]) => <button type="button" key={key} aria-pressed={constraintDraft.category === key} className={constraintDraft.category === key ? 'selected' : ''} onClick={() => setConstraintDraft((current) => ({ ...current, category: key }))}>{label}</button>)}</div><label>Rationale<textarea value={constraintDraft.reason} onChange={(event) => setConstraintDraft((current) => ({ ...current, reason: event.target.value }))} maxLength={1000} rows={2} placeholder="Note which explicit conditions were preserved or missed." required/></label><button type="button" onClick={saveConstraintJudgment} disabled={busy || !constraintDraft.category || constraintDraft.reason.trim().length < 5}>Save intent judgment</button></fieldset>
            {(run.constraint_judgment_history || []).length > 0 && <details><summary>Intent-review history ({run.constraint_judgment_history.length} events)</summary><ol>{run.constraint_judgment_history.map((item) => <li key={item.id}>{item.action} · {item.reviewer} · {new Date(item.created_at).toLocaleString()}</li>)}</ol></details>}
          </section>}
        </>}
      </div>
    </section>
  </main>;
}
