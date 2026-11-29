from __future__ import annotations

import time
import re
from dataclasses import dataclass

import httpx

SPARQL_ENDPOINT = "https://query.wikidata.org/sparql"
WIKIDATA_ENTITY_BASE = "https://www.wikidata.org/entity/"
FREEBASE_ID = re.compile(r"^/m/[A-Za-z0-9_]+$")


@dataclass(frozen=True)
class FreebaseMatch:
    freebase_id: str
    qid: str
    statement_uri: str
    reference_uri: str | None


class WikidataClient:
    """Narrow, rate-limited exact P646 resolver; it does not retrieve prose."""

    def __init__(self, client: httpx.Client | None = None, *, timeout: float = 20.0):
        self.client = client or httpx.Client(timeout=timeout, headers={
            "User-Agent": "CineSense/0.1 (https://github.com/jahanzaibwakeel/-CineSense; contact via repository issues)",
            "Accept": "application/sparql-results+json",
        })
        self._owns_client = client is None

    def exact_freebase_matches(self, freebase_ids: list[str]) -> dict[str, list[FreebaseMatch]]:
        ids = sorted({value for value in freebase_ids if FREEBASE_ID.fullmatch(value)})
        results: dict[str, list[FreebaseMatch]] = {value: [] for value in ids}
        if not ids:
            return results
        values = " ".join(f'"{value}"' for value in ids)
        query = f"""SELECT ?freebaseId ?item ?statement ?reference WHERE {{
          VALUES ?freebaseId {{ {values} }}
          ?item p:P646 ?statement . ?statement ps:P646 ?freebaseId .
          OPTIONAL {{ ?statement prov:wasDerivedFrom ?reference . }}
        }} ORDER BY ?freebaseId ?item ?reference"""
        response = self._request(query)
        payload = response.json()
        for binding in payload.get("results", {}).get("bindings", []):
            freebase = binding.get("freebaseId", {}).get("value")
            item_uri = binding.get("item", {}).get("value", "")
            statement = binding.get("statement", {}).get("value", "")
            reference = binding.get("reference", {}).get("value")
            qid = item_uri.rsplit("/", 1)[-1] if item_uri.startswith((WIKIDATA_ENTITY_BASE, "http://www.wikidata.org/entity/")) else ""
            if freebase in results and qid.startswith("Q") and qid[1:].isdigit() and statement:
                match = FreebaseMatch(freebase, qid, statement, reference)
                if match not in results[freebase]:
                    results[freebase].append(match)
        for matches in results.values():
            matches.sort(key=lambda item: (item.qid, item.statement_uri, item.reference_uri or ""))
        return results

    def _request(self, query: str) -> httpx.Response:
        for attempt in range(4):
            response = self.client.get(SPARQL_ENDPOINT, params={"query": query, "format": "json"})
            if response.status_code == 429 or response.status_code == 503:
                if attempt == 3:
                    response.raise_for_status()
                delay = response.headers.get("Retry-After", "2")
                try:
                    time.sleep(min(30, max(1, float(delay))))
                except ValueError:
                    time.sleep(2)
                continue
            response.raise_for_status()
            return response
        raise RuntimeError("Wikidata SPARQL retry limit reached.")

    def close(self) -> None:
        if self._owns_client:
            self.client.close()


def match_status(matches: list[FreebaseMatch]) -> str:
    qids = {match.qid for match in matches}
    return "MATCHED" if len(qids) == 1 else "AMBIGUOUS" if len(qids) > 1 else "UNMATCHED"
