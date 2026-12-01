'use client';

import Link from 'next/link';
import { ArrowUpRight, Film, LoaderCircle, RotateCcw, X } from 'lucide-react';
import { useEffect, useMemo, useRef, useState } from 'react';

const EXAMPLES = [
  'A psychological thriller about people manipulating each other',
  'A slow-burn mystery with an unreliable narrator, but no supernatural horror',
  'Two people who love each other but are forced to live separate lives',
];

const GROUPS = [
  { key: 'required_constraints', label: 'Required', tone: 'required' },
  { key: 'preferred_attributes', label: 'Preferred', tone: 'preferred' },
  { key: 'excluded_attributes', label: 'Avoid', tone: 'excluded' },
];

async function api(path, body, method = 'POST') {
  const response = await fetch(path, {
    method,
    headers: { 'content-type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
    cache: 'no-store',
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.message || payload.detail || 'CineSense could not complete that request. Try again.');
  return payload;
}

function intentItems(intent) {
  return GROUPS.flatMap((group) => (intent?.[group.key] || []).map((item) => ({ ...item, group })));
}

function DiscoveryChip({ item, onMove, onRemove }) {
  const disabledMove = item.source === 'inferred' && (item.group.key === 'required_constraints' || item.group.key === 'excluded_attributes');
  return (
    <article className={`intent-chip ${item.group.tone}`}>
      <div className="intent-chip-copy">
        <span className="intent-chip-label">{item.group.label}{item.source === 'inferred' ? ' · inferred' : ''}</span>
        <strong>{item.display_text}</strong>
      </div>
      <div className="intent-chip-actions" aria-label={`Change ${item.display_text}`}>
        {GROUPS.map((group) => (
          <button key={group.key} type="button" className={item.group.key === group.key ? 'selected' : ''}
            disabled={disabledMove && group.key !== 'preferred_attributes'} onClick={() => onMove(item, group.key)}>
            {group.label}
          </button>
        ))}
        <button type="button" className="remove-chip" aria-label={`Remove ${item.display_text}`} onClick={() => onRemove(item)}>
          <X size={14} aria-hidden="true" />
        </button>
      </div>
    </article>
  );
}

function MovieResult({ movie, onFeedback, feedbackSaved }) {
  return (
    <article className="movie-result">
      <div className="result-index" aria-hidden="true">{String(movie.hybrid_rank).padStart(2, '0')}</div>
      <div className="result-copy">
        <div className="result-title-row">
          <h3>{movie.title}</h3>
          {movie.release_year ? <span>{movie.release_year}</span> : <span className="unknown">Year unknown</span>}
        </div>
        <div className="match-signals" aria-label="Search signals">
          {(movie.match_signals || []).map((signal) => <span key={signal}>{signal.replaceAll('_', ' ')}</span>)}
        </div>
        <ul className="explanation-list">
          {(movie.explanations || []).map((reason, index) => <li key={`${reason.kind}-${index}`}>{reason.text}</li>)}
        </ul>
        {movie.evidence?.length > 0 && <details className="evidence-details">
          <summary>Evidence and sources</summary>
          <ul>{movie.evidence.map((evidence) => <li key={evidence.evidence_id}>{evidence.source_key} · {evidence.evidence_key}</li>)}</ul>
        </details>}
        <div className="movie-feedback" aria-label={`Your feedback for ${movie.title}`}>
          <button type="button" onClick={() => onFeedback(movie, 'LIKE')}>Like</button>
          <button type="button" onClick={() => onFeedback(movie, 'SAVE')}>Save</button>
          <button type="button" onClick={() => onFeedback(movie, 'DISMISS')}>Show me fewer like this</button>
          {feedbackSaved && <span role="status">Feedback saved for this browser.</span>}
        </div>
      </div>
    </article>
  );
}

export default function HomePage() {
  const [query, setQuery] = useState('');
  const [sessionId, setSessionId] = useState(null);
  const [intent, setIntent] = useState(null);
  const [results, setResults] = useState(null);
  const [refinement, setRefinement] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [profileId, setProfileId] = useState('');
  const [feedbackIds, setFeedbackIds] = useState([]);
  const requestVersion = useRef(0);

  useEffect(() => {
    let live = true;
    Promise.resolve().then(() => {
      if (!live) return;
      try {
        let id = window.localStorage.getItem('cinesense-browser-profile');
        if (!id) { id = window.crypto.randomUUID(); window.localStorage.setItem('cinesense-browser-profile', id); }
        setProfileId(id);
      } catch { setNotice('Browser storage is unavailable; feedback-based discovery will not persist on this device.'); }
    });
    return () => { live = false; };
  }, []);

  const groupedItems = useMemo(() => intentItems(intent), [intent]);
  const clarification = intent?.clarification_needs?.[0];

  function moveItem(item, destination) {
    setIntent((current) => {
      const next = { ...current };
      for (const group of GROUPS) next[group.key] = [...(next[group.key] || [])].filter((entry) => entry.id !== item.id);
      const cleanItem = { ...item };
      delete cleanItem.group;
      next[destination] = [...(next[destination] || []), cleanItem];
      return next;
    });
  }

  function removeItem(item) {
    setIntent((current) => {
      const next = { ...current };
      for (const group of GROUPS) next[group.key] = [...(next[group.key] || [])].filter((entry) => entry.id !== item.id);
      return next;
    });
  }

  async function interpret(text = query) {
    if (loading) return;
    const version = ++requestVersion.current;
    setLoading(true); setError(''); setNotice(''); setResults(null);
    try {
      const response = await api('/api/v1/discovery/sessions', { query: text });
      if (version !== requestVersion.current) return;
      setSessionId(response.session_id);
      setIntent(response.intent);
      setQuery(text);
    } catch (reason) {
      if (version === requestVersion.current) setError(reason.message);
    } finally { if (version === requestVersion.current) setLoading(false); }
  }

  async function search() {
    if (loading || !sessionId || !intent) return;
    const version = ++requestVersion.current;
    setLoading(true); setError(''); setNotice(''); setResults(null);
    try {
      const saved = await api(`/api/v1/discovery/sessions/${sessionId}/intent`, { intent }, 'PUT');
      if (version !== requestVersion.current) return;
      setIntent(saved.intent);
      const response = await api(`/api/v1/discovery/sessions/${sessionId}/search`, { intent: saved.intent, limit: 10 });
      if (version !== requestVersion.current) return;
      setIntent(saved.intent);
      setResults(response);
    } catch (reason) {
      if (version === requestVersion.current) setError(reason.message);
    } finally { if (version === requestVersion.current) setLoading(false); }
  }

  async function saveFeedback(movie, feedbackType) {
    if (!profileId) { setError('Browser-local preference storage is not available.'); return; }
    try {
      await api(`/api/v1/catalog/movies/${movie.movie_id}/feedback`, { profileId, feedbackType }, 'PUT');
      setFeedbackIds((current) => [...new Set([...current, movie.movie_id])]);
      setNotice('Saved. You can view discoveries based on movies you liked or saved in this browser.');
    } catch (reason) { setError(reason.message); }
  }

  async function resolve(answer) {
    if (loading || !sessionId || !clarification) return;
    const version = ++requestVersion.current;
    setLoading(true); setError(''); setNotice('');
    try {
      const response = await api(`/api/v1/discovery/sessions/${sessionId}/clarifications`, {
        clarificationId: clarification.id, answer,
      });
      if (version !== requestVersion.current) return;
      setIntent(response.intent);
    } catch (reason) { if (version === requestVersion.current) setError(reason.message); }
    finally { if (version === requestVersion.current) setLoading(false); }
  }

  async function refine(event) {
    event.preventDefault();
    if (loading || !sessionId || !refinement.trim()) return;
    const version = ++requestVersion.current;
    setLoading(true); setError(''); setNotice(''); setResults(null);
    try {
      const response = await api(`/api/v1/discovery/sessions/${sessionId}/refine`, { query: refinement.trim() });
      if (version !== requestVersion.current) return;
      setIntent(response.intent);
      setQuery(refinement.trim());
      setRefinement('');
    } catch (reason) { if (version === requestVersion.current) setError(reason.message); }
    finally { if (version === requestVersion.current) setLoading(false); }
  }

  function reset() {
    requestVersion.current += 1;
    setLoading(false); setQuery(''); setSessionId(null); setIntent(null); setResults(null); setRefinement(''); setError(''); setNotice('');
  }

  return (
    <main className="shell min-h-screen bg-cine-paper text-cine-ink">
      <nav className="topbar" aria-label="Main navigation">
        <Link className="brand" href="/" aria-label="CineSense home"><span className="brand-mark">C</span>CineSense</Link>
        <div className="nav-links"><a href="#discover">Discover</a><Link href="/similar">Like this</Link><Link href="/for-you">Based on me</Link><a href="#how-it-works">How it works</a><Link href="/evaluation">Evaluate</Link></div>
        <a className="nav-action" href="#discover">Find a film <span aria-hidden="true"><ArrowUpRight size={15} /></span></a>
      </nav>

      <section className="hero discovery-hero" id="discover">
        <div className="hero-copy">
          <p className="eyebrow"><span className="status-dot" /> STORY-FIRST MOVIE DISCOVERY</p>
          <h1>Describe the<br />feeling.<br /><em>Discover the</em><br /><em>film.</em></h1>
          <p className="intro">Tell CineSense the story, mood, or memory you’re looking for. Shape the search before it looks for a match.</p>
          <form className="prompt active-prompt" onSubmit={(event) => { event.preventDefault(); if (query.trim()) interpret(); }}>
            <label className="sr-only" htmlFor="mood">Describe the movie you want to discover</label>
            <textarea id="mood" name="mood" value={query} onChange={(event) => setQuery(event.target.value)}
              placeholder="A slow-burn mystery with an unreliable narrator…" maxLength={500} rows={2} />
            <button type="submit" aria-label="Interpret your movie request" disabled={loading || query.trim().length < 2}>
              {loading ? <LoaderCircle className="spin" size={19} aria-hidden="true" /> : <ArrowUpRight size={20} aria-hidden="true" />}
            </button>
          </form>
          <p className="prompt-hint">Be as specific or as feeling-led as you like. You can edit what CineSense understands.</p>
          <div className="quick-picks" aria-label="Example searches">
            <span>TRY A SEARCH</span>{EXAMPLES.map((example) => <button type="button" key={example} className="suggestion" onClick={() => setQuery(example)}>{example}</button>)}
          </div>
        </div>
        <div className="hero-art" role="img" aria-label="Abstract cinematic twilight landscape">
          <div className="art-orbit orbit-one" /><div className="art-orbit orbit-two" /><div className="art-sun" />
          <div className="art-caption"><span>STORIES, FOUND</span><span>01 / CINESENSE</span></div><div className="art-title">Stories<br />that stay.</div>
        </div>
      </section>

      {error && <section className="notice error-notice" role="alert"><span>{error}</span><button type="button" onClick={() => interpret()} disabled={loading}>Retry</button></section>}
      {notice && <p className="notice" role="status">{notice}</p>}

      {intent && <section className="discovery-panel" aria-labelledby="intent-heading">
        <div className="section-heading">
          <div><p className="eyebrow">YOUR SEARCH, MADE CLEAR</p><h2 id="intent-heading">Searching for</h2></div>
          <span className="turn-label">Turn {intent.turn} · {intent.schema_version}</span>
        </div>
        <p className="original-query">“{intent.original_query}”</p>
        {groupedItems.length === 0 ? <p className="quiet-copy">No specific conditions were inferred. Your request remains open to interpretation.</p> :
          <div className="intent-list">{groupedItems.map((item) => <DiscoveryChip key={item.id} item={item} onMove={moveItem} onRemove={removeItem} />)}</div>}
        {intent.reference_movies?.length > 0 && <section className="reference-movies" aria-labelledby="reference-movies-heading">
          <p className="eyebrow" id="reference-movies-heading">REFERENCE FILMS</p>
          <ul>{intent.reference_movies.map((movie) => <li key={movie.id}>{movie.display_text}</li>)}</ul>
          <p className="quiet-copy">These titles guide similarity; they are not verified catalog matches.</p>
        </section>}
        {clarification && <div className="clarification" role="group" aria-labelledby="clarification-title">
          <p className="eyebrow">ONE QUICK CLARIFICATION</p><h3 id="clarification-title">{clarification.question}</h3>
          <div className="clarification-actions">
            <button type="button" onClick={() => resolve('strict_exclusion')} disabled={loading}>Strictly avoid it</button>
            <button type="button" onClick={() => resolve('soft_preference')} disabled={loading}>Treat it as a preference</button>
          </div>
        </div>}
        <div className="intent-footer">
          <p>Only explicit or confirmed requirements become hard filters. Missing catalog evidence stays unknown.</p>
          <button type="button" className="primary-action" onClick={search} disabled={loading || Boolean(clarification)}>
            {loading ? 'Working…' : 'Confirm and find films'} <ArrowUpRight size={17} aria-hidden="true" />
          </button>
        </div>
      </section>}

      {results && <section className="results-panel" aria-labelledby="results-heading" aria-live="polite">
        <div className="section-heading">
          <div><p className="eyebrow">A SHORTLIST, WITH ITS LIMITS</p><h2 id="results-heading">{results.results?.length ? 'Your discoveries' : 'No verified matches yet'}</h2></div>
          <span className="turn-label">{results.retrieval_mode} · {results.latency_ms} ms</span>
        </div>
        {results.results?.length ? <div className="movie-results">{results.results.map((movie) => <MovieResult key={movie.movie_id} movie={movie} onFeedback={saveFeedback} feedbackSaved={feedbackIds.includes(movie.movie_id)} />)}</div> :
          <div className="empty-state">
            <div className="empty-icon"><Film size={22} aria-hidden="true" /></div>
            <h3>{results.message || 'The current catalog cannot support a verified match for this request.'}</h3>
            <p>We won’t fill the gap with invented titles or treat missing information as a negative fact. Adjust the request or revisit after more source-permitted catalog evidence is available.</p>
          </div>}
        {intent && <form className="refine-form" onSubmit={refine}>
          <label htmlFor="refine">Refine this search</label>
          <div><input id="refine" value={refinement} onChange={(event) => setRefinement(event.target.value)} maxLength={500}
            placeholder="Keep the mystery, remove the romance…" />
            <button type="submit" disabled={loading || refinement.trim().length < 2} aria-label="Apply refinement"><ArrowUpRight size={18} aria-hidden="true" /></button></div>
        </form>}
      </section>}

      {intent && <div className="reset-row"><button type="button" onClick={reset}><RotateCcw size={14} aria-hidden="true" /> Start a new search</button></div>}

      <section className="how" id="how-it-works"><div><p className="eyebrow">A BETTER WAY TO CHOOSE</p><h2>Start with a feeling.</h2></div><p>See what is required, what is only preferred, and what the catalog can actually support. Then refine the shortlist in your own words.</p></section>
      <footer><Link className="brand" href="/"><span className="brand-mark">C</span>CineSense</Link><span>Made for the love of a good story.</span><small>Movie matches are based on source-permitted catalog evidence. Availability and ratings are not provided.</small></footer>
    </main>
  );
}
