'use client';

import Link from 'next/link';
import { useRef, useState } from 'react';

async function api(path, body) {
  const response = await fetch(path, { method: body ? 'POST' : 'GET', headers: { 'content-type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined, cache: 'no-store' });
  const value = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(value.message || value.detail || 'Movie discovery is unavailable.');
  return value;
}

export default function SimilarMoviesPage() {
  const [query, setQuery] = useState(''); const [matches, setMatches] = useState([]);
  const [selected, setSelected] = useState(null); const [results, setResults] = useState([]);
  const [busy, setBusy] = useState(false); const [error, setError] = useState(''); const [searchComplete, setSearchComplete] = useState(false);
  const requestVersion = useRef(0);

  async function search(event) {
    event.preventDefault(); if (busy) return; const version = ++requestVersion.current;
    setBusy(true); setError(''); setMatches([]); setSelected(null); setResults([]); setSearchComplete(false);
    try { const value = await api(`/api/v1/catalog/movies?query=${encodeURIComponent(query.trim())}&limit=10`); if (version === requestVersion.current) { setMatches(value.results || []); setSearchComplete(true); } }
    catch (reason) { if (version === requestVersion.current) setError(reason.message); } finally { if (version === requestVersion.current) setBusy(false); }
  }
  async function choose(movie) {
    if (busy) return; const version = ++requestVersion.current;
    setSelected(movie); setBusy(true); setError(''); setResults([]);
    try { const value = await api(`/api/v1/catalog/movies/${movie.movie_id}/similar?limit=10`); if (version === requestVersion.current) setResults(value.results || []); }
    catch (reason) { if (version === requestVersion.current) setError(reason.message); } finally { if (version === requestVersion.current) setBusy(false); }
  }

  return <main className="shell eval-shell discovery-tool-page">
    <nav className="topbar" aria-label="Main navigation"><Link className="brand" href="/"><span className="brand-mark">C</span>CineSense</Link><div className="nav-links"><Link href="/">Describe a feeling</Link><Link href="/similar" aria-current="page">Find something like this</Link><Link href="/for-you">Discover based on me</Link></div></nav>
    <header className="eval-heading"><p className="eyebrow">MOVIE-TO-MOVIE DISCOVERY</p><h1>Start with a<br/><em>film you know.</em></h1><p>Choose a title from the source-permitted catalog. Similarity is a retrieval signal, not a claim that two films share specific plot facts.</p></header>
    <form className="live-query-form" onSubmit={search}><label htmlFor="catalog-title">Search catalog titles</label><input id="catalog-title" value={query} onChange={event => { setQuery(event.target.value); setMatches([]); setSelected(null); setResults([]); setSearchComplete(false); }} minLength={2} maxLength={200} required placeholder="Search for a movie title"/><button disabled={busy || query.trim().length < 2}>{busy ? 'Searching…' : 'Search titles'}</button></form>
    {error && <p role="alert" className="eval-notice">{error}</p>}
    {matches.length > 0 && <section className="eval-list-panel"><h2>Choose the reference movie</h2><div className="catalog-title-results">{matches.map(movie => <button type="button" key={movie.movie_id} onClick={() => choose(movie)} disabled={busy}><strong>{movie.title}</strong><span>{movie.release_year || 'Release year unknown'}</span></button>)}</div></section>}
    {searchComplete && matches.length === 0 && <p role="status" className="eval-notice">No eligible catalog titles matched that search. Try a shorter title or a spelling variant.</p>}
    {selected && <section className="eval-list-panel"><p className="eyebrow">REFERENCE FILM</p><h2>{selected.title} <small>{selected.release_year || 'Year unknown'}</small></h2>{busy && <p role="status">Finding similar catalog movies…</p>}{!busy && results.length === 0 && <p>No eligible similar results were found. The reference movie remains selected; try another catalog title.</p>}{results.map(movie => <article className="eval-movie" key={movie.movie_id}><div><span>#{movie.hybrid_rank}</span><h3>{movie.title} {movie.release_year || 'Year unknown'}</h3><p>{movie.explanations?.[0]?.text}</p><details><summary>Supporting evidence ({movie.evidence?.length || 0})</summary><ul>{(movie.evidence || []).map(item => <li key={item.evidence_id}>{item.source_key} · {item.evidence_key}</li>)}</ul></details></div></article>)}</section>}
  </main>;
}
