import httpx

from data_platform.cmu.wikidata import WikidataClient, match_status


def test_exact_freebase_resolution_preserves_statement_and_reference():
    def handler(request):
        assert "/m/exact" in request.url.params["query"]
        payload = {"results": {"bindings": [{
            "freebaseId": {"value": "/m/exact"},
            "item": {"value": "http://www.wikidata.org/entity/Q42"},
            "statement": {"value": "http://www.wikidata.org/entity/statement/Q42-abc"},
            "reference": {"value": "http://www.wikidata.org/reference/def"},
        }]}}
        return httpx.Response(200, json=payload)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = WikidataClient(http)
    rows = client.exact_freebase_matches(["/m/exact"])["/m/exact"]
    assert match_status(rows) == "MATCHED"
    assert rows[0].qid == "Q42"
    assert rows[0].statement_uri.endswith("Q42-abc")
    assert rows[0].reference_uri.endswith("def")
    client.close()
    http.close()


def test_ambiguous_qids_are_not_reported_as_a_match():
    from data_platform.cmu.wikidata import FreebaseMatch
    assert match_status([FreebaseMatch("/m/x", "Q1", "statement1", None),
                         FreebaseMatch("/m/x", "Q2", "statement2", None)]) == "AMBIGUOUS"


def test_exact_freebase_resolution_batches_large_id_sets(monkeypatch):
    from data_platform.cmu.wikidata import FreebaseMatch
    calls = []
    def handler(request):
        query = request.url.params["query"]
        calls.append(query)
        assert query.count('"/m/') == 1
        return httpx.Response(200, json={"results": {"bindings": []}})
    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = WikidataClient(http)
    monkeypatch.setattr("data_platform.cmu.wikidata.time.sleep", lambda _seconds: None)
    result = client.exact_freebase_matches([f"/m/id{i}" for i in range(3)], batch_size=1)
    assert len(calls) == 3
    assert len(result) == 3
    assert all(not rows for rows in result.values())
    client.close()
    http.close()


def test_structured_claim_fetch_preserves_property_statements_and_all_references():
    def handler(request):
        query=request.url.params["query"]
        assert "wd:Q42" in query and "wd:P577" in query and "wd:P495" in query
        base={"item":{"value":"http://www.wikidata.org/entity/Q42"},
              "modified":{"value":"2020-01-01T00:00:00Z"},
              "property":{"value":"http://www.wikidata.org/entity/P577"},
              "statement":{"value":"http://www.wikidata.org/entity/statement/Q42-abc"},
              "value":{"type":"literal","value":"2001-02-03T00:00:00Z"},
              "valueLabel":{"value":"2001-02-03"},"timePrecision":{"value":"11"}}
        first={**base,"reference":{"value":"https://www.wikidata.org/reference/ref-a"}}
        second={**base,"reference":{"value":"https://www.wikidata.org/reference/ref-b"}}
        return httpx.Response(200,json={"results":{"bindings":[first,second]}})

    http=httpx.Client(transport=httpx.MockTransport(handler))
    client=WikidataClient(http)
    result=client.structured_movie_claims(["Q42","bad"])
    claims=result["Q42"]["claims"]
    assert result["Q42"]["modified_at"] == "2020-01-01T00:00:00Z"
    assert len(claims) == 1
    assert claims[0].property_id == "P577"
    assert claims[0].time_precision == 11
    assert claims[0].reference_uris == (
        "https://www.wikidata.org/reference/ref-a",
        "https://www.wikidata.org/reference/ref-b",
    )
    client.close()
    http.close()


def test_structured_claim_fetch_rejects_invalid_batch_size():
    import pytest
    client=WikidataClient(httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(200))))
    with pytest.raises(ValueError,match="batch size"):
        client.structured_movie_claims(["Q42"],batch_size=51)
    client.close()


def test_ingestion_reconciliation_exposes_human_review_candidates(monkeypatch):
    from datetime import date
    from data_platform.cmu.corpus import CorpusRecord
    from data_platform.cmu import ingestion
    from data_platform.cmu.wikidata import FreebaseMatch

    record = CorpusRecord("123", "/m/x", "Review Film", date(2001, 1, 1), (), "text",
                          "a"*64, "b"*64, 1, 1, "c"*64, "d"*64, "e"*64)
    class MockClient:
        def __init__(self): pass
        def exact_freebase_matches(self, _ids):
            return {"/m/x": [FreebaseMatch("/m/x", "Q1", "statement1", None),
                              FreebaseMatch("/m/x", "Q2", "statement2", "reference2")]}
        def close(self): pass
    monkeypatch.setattr(ingestion, "WikidataClient", MockClient)
    _matches, report = ingestion.resolve_wikidata([(record, record.normalized())])
    assert report["ambiguous"] == 1
    assert report["items"][0]["title"] == "Review Film"
    assert {row["qid"] for row in report["items"][0]["candidates"]} == {"Q1", "Q2"}


def test_database_dry_run_includes_exact_wikidata_reconciliation(monkeypatch):
    from argparse import Namespace
    from datetime import date
    from data_platform.cmu.corpus import CorpusRecord
    from data_platform.cmu import ingestion

    record = CorpusRecord("123", "/m/x", "Dry Run Film", date(2001, 1, 1), (), "text",
                          "a"*64, "b"*64, 1, 1, "c"*64, "d"*64, "e"*64)
    reconciliation = {"queried": True, "freebase_ids": 1, "matches": 1,
                      "ambiguous": 0, "unmatched": 0, "items": []}

    class Connection:
        closed = False
        def close(self): self.closed = True

    class Repository:
        def __init__(self, _connection): pass
        def preview_movie(self, movie):
            return {"would": "insert", "existing_movie_id": None, "duplicate_candidates": []}

    connection = Connection()
    monkeypatch.setattr(ingestion, "prepare_corpus", lambda *_args: ([record], {"archive_sha256": "e"*64}))
    monkeypatch.setattr(ingestion, "resolve_wikidata", lambda _prepared: ({}, reconciliation))
    monkeypatch.setattr(ingestion, "database_connection", lambda: connection)
    monkeypatch.setattr(ingestion, "IngestionRepository", Repository)

    result = ingestion.run_cmu_ingestion(Namespace(
        archive="archive.tar.gz", data_dir="data", limit=50, wikidata=True,
        offline=False, execute=False, resume=False))

    assert result["mode"] == "dry-run"
    assert result["writes"] == 0
    assert result["wikidata_reconciliation"] == reconciliation
    assert connection.closed
