from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from data_platform.retrieval.contracts import RetrievalRequest
from data_platform.retrieval.service import RetrievalService


def ranking_metrics(relevant: set[str], ranked: list[str], k: int) -> dict[str, float]:
    top = ranked[:k]
    hits = [1 if movie_id in relevant else 0 for movie_id in top]
    precision = sum(hits) / k
    recall = sum(hits) / len(relevant) if relevant else 0.0
    dcg = sum(hit / math.log2(index + 2) for index, hit in enumerate(hits))
    ideal_hits = min(len(relevant), k)
    idcg = sum(1.0 / math.log2(index + 2) for index in range(ideal_hits))
    reciprocal_rank = next((1.0 / (index + 1) for index, hit in enumerate(hits) if hit), 0.0)
    return {"precision_at_k": precision, "recall_at_k": recall,
            "ndcg_at_k": dcg / idcg if idcg else 0.0, "mrr": reciprocal_rank,
            "retrieval_coverage": float(bool(top))}


def evaluate_file(path: str, service: RetrievalService, space: dict[str, Any], k: int = 10) -> dict[str, Any]:
    rows = []
    for line_number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        item = json.loads(line)
        if (item.get("label_source") != "human" or item.get("judgment_status") != "COMPLETE"
                or not item.get("judge_id") or not item.get("judged_at") or not item.get("dataset_version")):
            raise ValueError(f"line {line_number}: completed human judgments, judge_id, judged_at and dataset_version are required")
        if not item.get("query") or not isinstance(item.get("relevant_movie_ids"), list):
            raise ValueError(f"line {line_number}: query and relevant_movie_ids are required")
        rows.append(item)
    if not rows:
        raise ValueError("judgment file contains no human-judged query rows")
    if len({row["dataset_version"] for row in rows}) != 1:
        raise ValueError("all judgment rows in one evaluation must share a dataset_version")
    modes = ("lexical", "semantic", "hybrid")
    reports = {}
    for mode in modes:
        outputs = []
        elapsed = []
        for item in rows:
            request = RetrievalRequest(query=item["query"], embedding_space_id=space["id"], mode=mode, limit=max(k, 20))
            started = time.perf_counter()
            result = service.search(request)
            elapsed.append((time.perf_counter() - started) * 1000)
            ids = [record["movie_id"] for record in result["results"]]
            outputs.append(ranking_metrics(set(item["relevant_movie_ids"]), ids, k))
        reports[mode] = {metric: round(sum(row[metric] for row in outputs) / len(outputs), 4)
                         for metric in outputs[0]}
        reports[mode]["query_latency_ms_mean"] = round(sum(elapsed) / len(elapsed), 2)
    return {"dataset_version": rows[0]["dataset_version"], "judgment_source": "human",
            "judged_queries": len(rows), "embedding_space_id": space["id"],
            "model_id": space["model_name"], "model_revision": space["immutable_revision"],
            "template_version": space["template_version"], "retrieval_configuration_version": "rrf-v1-k60",
            "evaluated_at": datetime.now(timezone.utc).isoformat(), "k": k, "metrics": reports}
