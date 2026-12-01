'use client';

import Link from 'next/link';
import { useRef, useState } from 'react';

export default function ForYouPage() {
  const [results, setResults] = useState([]); const [message, setMessage] = useState('');
  const [error, setError] = useState(''); const [busy, setBusy] = useState(false);
  const requestVersion = useRef(0);
  async function discover() {
    if (busy) return;
    const version = ++requestVersion.current;
    setBusy(true); setError(''); setMessage(''); setResults([]);
    try {
      const profileId = window.localStorage.getItem('cinesense-browser-profile');
      if (!profileId) throw new Error('No browser-local likes or saves are available yet. Start a discovery and like or save a movie first.');
      const response = await fetch(`/api/v1/catalog/for-you/${profileId}?limit=10`, { cache: 'no-store' });
      const value = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(value.message || value.detail || 'Feedback-based discovery is unavailable.');
      if (version !== requestVersion.current) return;
      setResults(value.results || []);
      setMessage(`Based on ${value.preference_movie_count} liked or saved catalog movie${value.preference_movie_count === 1 ? '' : 's'} stored for this browser.`);
    } catch (reason) { if (version === requestVersion.current) setError(reason.message); } finally { if (version === requestVersion.current) setBusy(false); }
  }
  return <main className="shell eval-shell discovery-tool-page">
    <nav className="topbar" aria-label="Main navigation"><Link className="brand" href="/"><span className="brand-mark">C</span>CineSense</Link><div className="nav-links"><Link href="/">Describe a feeling</Link><Link href="/similar">Find something like this</Link><Link href="/for-you" aria-current="page">Discover based on me</Link></div></nav>
    <header className="eval-heading"><p className="eyebrow">BROWSER-LOCAL MOVIE FEEDBACK</p><h1>Discover from<br/><em>what you like.</em></h1><p>CineSense uses only movies you explicitly liked or saved in this browser. Disliked and dismissed titles are excluded. This is anonymous browser-scoped feedback, not an account or cross-device profile.</p><button type="button" className="primary-action" onClick={discover} disabled={busy}>{busy ? 'Finding discoveries…' : 'Find movies based on my feedback'}</button></header>
    {error && <p role="alert" className="eval-notice">{error}</p>}{message && <p role="status" className="eval-notice">{message}</p>}
    {message && results.length === 0 && <p role="status" className="eval-empty">No eligible recommendations are available from the movies liked or saved in this browser yet.</p>}
    {results.length > 0 && <section className="eval-list-panel">{results.map(movie => <article className="eval-movie" key={movie.movie_id}><div><span>#{movie.hybrid_rank}</span><h3>{movie.title} {movie.release_year || 'Year unknown'}</h3><p>{movie.explanations?.[0]?.text}</p><details><summary>Supporting evidence ({movie.evidence?.length || 0})</summary><ul>{(movie.evidence || []).map(item => <li key={item.evidence_id}>{item.source_key} · {item.evidence_key}</li>)}</ul></details></div></article>)}</section>}
    <p className="quiet-copy">You can update this browser’s feedback from movie cards on the <Link href="/">discovery page</Link>. Feedback changes do not create or infer catalog facts.</p>
  </main>;
}
