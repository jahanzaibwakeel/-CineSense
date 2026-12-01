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


@dataclass(frozen=True)
class WikidataMovieClaim:
    property_id: str
    value: str
    value_qid: str | None
    value_label: str | None
    statement_uri: str
    reference_uris: tuple[str, ...]
    time_precision: int | None = None
    iso_code: str | None = None
    quantity_amount: str | None = None
    quantity_unit: str | None = None


class WikidataClient:
    """Narrow, rate-limited exact P646 resolver; it does not retrieve prose."""

    def __init__(self, client: httpx.Client | None = None, *, timeout: float = 20.0):
        self.client = client or httpx.Client(timeout=timeout, headers={
            "User-Agent": "CineSense/0.1 (https://github.com/jahanzaibwakeel/-CineSense; contact via repository issues)",
            "Accept": "application/sparql-results+json",
        })
        self._owns_client = client is None

    def exact_freebase_matches(self, freebase_ids: list[str], *, batch_size: int = 50) -> dict[str, list[FreebaseMatch]]:
        if not 1 <= batch_size <= 100:
            raise ValueError("Wikidata exact-ID batch size must be between 1 and 100.")
        ids = sorted({value for value in freebase_ids if FREEBASE_ID.fullmatch(value)})
        results: dict[str, list[FreebaseMatch]] = {value: [] for value in ids}
        if not ids:
            return results
        batches = [ids[offset:offset + batch_size] for offset in range(0, len(ids), batch_size)]
        for batch_index, batch in enumerate(batches):
            if batch_index:
                time.sleep(1.0)
            values = " ".join(f'"{value}"' for value in batch)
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

    def structured_movie_claims(self, qids: list[str], *, batch_size: int = 50) -> dict[str, dict[str, object]]:
        """Fetch only schema-supported structured claims for exact Wikidata QIDs.

        Values remain source facts with statement/reference URIs; this method
        does not infer missing facts or perform title-based identity matching.
        """
        if not 1 <= batch_size <= 50:
            raise ValueError("Wikidata structured-claim batch size must be between 1 and 50.")
        valid = sorted({qid for qid in qids if re.fullmatch(r"Q[1-9][0-9]*", qid)})
        results: dict[str, dict[str, object]] = {qid: {"modified_at": None, "claims": []} for qid in valid}
        properties = {"P577", "P495", "P364", "P136", "P57", "P161", "P2047"}
        for batch_index, start in enumerate(range(0, len(valid), batch_size)):
            if batch_index:
                time.sleep(1.0)
            batch = valid[start:start + batch_size]
            values = " ".join(f"wd:{qid}" for qid in batch)
            property_values = " ".join(f"wd:{prop}" for prop in sorted(properties))
            query = f"""SELECT ?item ?modified ?property ?statement ?value ?valueLabel ?reference
                ?timePrecision ?isoCountry ?isoLanguage ?quantityAmount ?quantityUnit WHERE {{
              VALUES ?item {{ {values} }}
              VALUES ?property {{ {property_values} }}
              ?item schema:dateModified ?modified ; ?claim ?statement .
              ?property wikibase:claim ?claim ; wikibase:statementProperty ?statementProperty .
              ?statement ?statementProperty ?value ; wikibase:rank ?rank .
              FILTER(?rank != wikibase:DeprecatedRank)
              OPTIONAL {{ ?statement prov:wasDerivedFrom ?reference . }}
              OPTIONAL {{ ?value rdfs:label ?valueLabel . FILTER(LANG(?valueLabel) = "en") }}
              OPTIONAL {{ ?statement psv:P577 ?timeValue . ?timeValue wikibase:timePrecision ?timePrecision . }}
              OPTIONAL {{ ?value wdt:P297 ?isoCountry . }}
              OPTIONAL {{ ?value wdt:P218 ?isoLanguage . }}
              OPTIONAL {{ ?statement psv:P2047 ?quantity .
                         ?quantity wikibase:quantityAmount ?quantityAmount ; wikibase:quantityUnit ?quantityUnit . }}
            }} ORDER BY ?item ?property ?statement ?reference"""
            payload = self._request(query).json()
            for binding in payload.get("results", {}).get("bindings", []):
                item_uri = binding.get("item", {}).get("value", "")
                qid = item_uri.rsplit("/", 1)[-1]
                if qid not in results:
                    continue
                modified = binding.get("modified", {}).get("value")
                if modified and (results[qid]["modified_at"] is None or modified > results[qid]["modified_at"]):
                    results[qid]["modified_at"] = modified
                prop_uri = binding.get("property", {}).get("value", "")
                prop = prop_uri.rsplit("/", 1)[-1]
                statement = binding.get("statement", {}).get("value", "")
                if prop not in properties or not statement.startswith(("https://", "http://")):
                    continue
                value = binding.get("value", {}).get("value", "")
                value_uri = binding.get("value", {}).get("type") == "uri"
                value_qid = value.rsplit("/", 1)[-1] if value_uri else None
                if value_qid and not re.fullmatch(r"Q[1-9][0-9]*", value_qid):
                    value_qid = None
                claim = WikidataMovieClaim(
                    property_id=prop, value=value,
                    value_qid=value_qid,
                    value_label=binding.get("valueLabel", {}).get("value"),
                    statement_uri=statement,
                    reference_uris=tuple([binding["reference"]["value"]] if binding.get("reference", {}).get("value") else []),
                    time_precision=int(binding["timePrecision"]["value"]) if binding.get("timePrecision", {}).get("value", "").isdigit() else None,
                    iso_code=(binding.get("isoCountry", {}).get("value") or binding.get("isoLanguage", {}).get("value")) or None,
                    quantity_amount=binding.get("quantityAmount", {}).get("value"),
                    quantity_unit=binding.get("quantityUnit", {}).get("value"),
                )
                claims: list[WikidataMovieClaim] = results[qid]["claims"]  # type: ignore[assignment]
                for index, prior in enumerate(claims):
                    if (prior.property_id, prior.value, prior.statement_uri) == (claim.property_id, claim.value, claim.statement_uri):
                        refs = tuple(sorted(set(prior.reference_uris + claim.reference_uris)))
                        claims[index] = WikidataMovieClaim(**{**prior.__dict__, "reference_uris": refs})
                        break
                else:
                    claims.append(claim)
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
