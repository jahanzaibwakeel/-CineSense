from __future__ import annotations

import unicodedata
from typing import Any

from psycopg import Connection


def normalize_query(query: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", query).casefold().split())


def _like_prefix(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class RetrievalRepository:
    def __init__(self, connection: Connection[Any]):
        self.connection = connection

    def _filter_sql(self, filters: dict[str, Any], alias: str = "m") -> tuple[str, list[Any]]:
        clauses = [f"{alias}.archived_at IS NULL"]
        params: list[Any] = []
        if filters.get("release_year_from") is not None:
            clauses.append(f"EXISTS (SELECT 1 FROM movie_fact_assertions fy JOIN assertion_provenance py ON py.id=fy.provenance_id JOIN evidence_records ye ON ye.id=py.evidence_record_id JOIN source_records ys ON ys.id=ye.source_record_id JOIN LATERAL cinesense_effective_usage_permission(ys.catalog_source_id,'AI_EMBEDDING',ys.id,m.id,'MOVIE_FACT') fperm ON fperm.policy='PERMITTED' JOIN movie_semantic_documents yd ON yd.movie_id=m.id JOIN semantic_document_sources yds ON yds.semantic_document_id=yd.id AND yds.source_record_id=ys.id WHERE fy.movie_id=m.id AND fy.fact_key='RELEASE_DATE' AND fy.valid_to IS NULL AND fy.valid_from<=now() AND ((py.origin='PROVIDER' AND py.review_state<>'REJECTED') OR py.review_state='ACCEPTED' OR (py.origin='DATASET' AND py.review_state='UNREVIEWED')) AND yd.source_policy='PERMITTED' AND NOT yd.stale AND {self._eligible_sql('yd')} AND extract(year from fy.value_date)>=%s)")
            params.append(filters["release_year_from"])
        if filters.get("release_year_to") is not None:
            clauses.append(f"EXISTS (SELECT 1 FROM movie_fact_assertions fy JOIN assertion_provenance py ON py.id=fy.provenance_id JOIN evidence_records ye ON ye.id=py.evidence_record_id JOIN source_records ys ON ys.id=ye.source_record_id JOIN LATERAL cinesense_effective_usage_permission(ys.catalog_source_id,'AI_EMBEDDING',ys.id,m.id,'MOVIE_FACT') fperm ON fperm.policy='PERMITTED' JOIN movie_semantic_documents yd ON yd.movie_id=m.id JOIN semantic_document_sources yds ON yds.semantic_document_id=yd.id AND yds.source_record_id=ys.id WHERE fy.movie_id=m.id AND fy.fact_key='RELEASE_DATE' AND fy.valid_to IS NULL AND fy.valid_from<=now() AND ((py.origin='PROVIDER' AND py.review_state<>'REJECTED') OR py.review_state='ACCEPTED' OR (py.origin='DATASET' AND py.review_state='UNREVIEWED')) AND yd.source_policy='PERMITTED' AND NOT yd.stale AND {self._eligible_sql('yd')} AND extract(year from fy.value_date)<=%s)")
            params.append(filters["release_year_to"])
        for genre in filters.get("genres", []):
            clauses.append(f"EXISTS (SELECT 1 FROM movie_taxonomy_assertions ga JOIN taxonomy_terms gt ON gt.id=ga.taxonomy_term_id JOIN taxonomy_categories gc ON gc.id=gt.category_id JOIN assertion_provenance gp ON gp.id=ga.provenance_id JOIN evidence_records ge ON ge.id=gp.evidence_record_id JOIN source_records gs ON gs.id=ge.source_record_id JOIN LATERAL cinesense_effective_usage_permission(gs.catalog_source_id,'AI_EMBEDDING',gs.id,m.id,'MOVIE_TAXONOMY') gperm ON gperm.policy='PERMITTED' JOIN movie_semantic_documents gd ON gd.movie_id=m.id JOIN semantic_document_sources gds ON gds.semantic_document_id=gd.id AND gds.source_record_id=gs.id WHERE ga.movie_id=m.id AND ga.valid_to IS NULL AND ga.valid_from<=now() AND gc.category_key='genre' AND ga.polarity='PRESENT' AND ((gp.origin='PROVIDER' AND gp.review_state<>'REJECTED') OR gp.review_state='ACCEPTED' OR (gp.origin='DATASET' AND gp.review_state='UNREVIEWED')) AND gd.source_policy='PERMITTED' AND NOT gd.stale AND {self._eligible_sql('gd')} AND lower(gt.display_name)=lower(%s))")
            params.append(genre)
        if filters.get("language"):
            clauses.append(f"EXISTS (SELECT 1 FROM movie_fact_assertions lf\n"
                "JOIN assertion_provenance lp ON lp.id=lf.provenance_id\n"
                "JOIN evidence_records le ON le.id=lp.evidence_record_id\n"
                "JOIN source_records lsr ON lsr.id=le.source_record_id\n"
                "JOIN catalog_sources lcs ON lcs.id=lsr.catalog_source_id AND lcs.content_policy='PERMITTED'\n"
                "JOIN LATERAL cinesense_effective_usage_permission(lcs.id,'AI_EMBEDDING',lsr.id,m.id,'MOVIE_FACT') lperm ON lperm.policy='PERMITTED'\n"
                "JOIN movie_semantic_documents ld ON ld.movie_id=m.id\n"
                f"WHERE lf.movie_id=m.id AND lf.fact_key='ORIGINAL_LANGUAGE' AND lf.valid_to IS NULL AND lf.valid_from<=now()\n"
                "AND ((lp.origin='PROVIDER' AND lp.review_state<>'REJECTED') OR lp.review_state='ACCEPTED' OR (lp.origin='DATASET' AND lp.review_state='UNREVIEWED'))\n"
                f"AND ld.source_policy='PERMITTED' AND NOT ld.stale AND {self._eligible_sql('ld')}\n"
                "AND lower(lf.value_text)=lower(%s))")
            params.append(filters["language"])
        for group in filters.get("excluded_genre_groups", []):
            terms = [str(term).casefold() for term in group]
            match_terms = " AND ".join("position(%s in lower(xgt.display_name))>0" for _ in terms)
            clauses.append(f"NOT EXISTS (SELECT 1 FROM movie_taxonomy_assertions xga\n"
                "JOIN taxonomy_terms xgt ON xgt.id=xga.taxonomy_term_id\n"
                "JOIN taxonomy_categories xgc ON xgc.id=xgt.category_id\n"
                "JOIN assertion_provenance xgp ON xgp.id=xga.provenance_id\n"
                "JOIN evidence_records xge ON xge.id=xgp.evidence_record_id\n"
                "JOIN source_records xgs ON xgs.id=xge.source_record_id\n"
                "JOIN LATERAL cinesense_effective_usage_permission(xgs.catalog_source_id,'AI_EMBEDDING',xgs.id,m.id,'MOVIE_TAXONOMY') xperm ON xperm.policy='PERMITTED'\n"
                "JOIN movie_semantic_documents xd ON xd.movie_id=m.id\n"
                "JOIN semantic_document_sources xds ON xds.semantic_document_id=xd.id AND xds.source_record_id=xgs.id\n"
                f"WHERE xga.movie_id=m.id AND xga.valid_to IS NULL AND xga.valid_from<=now() AND xgc.category_key='genre'\n"
                "AND xga.polarity='PRESENT' AND ((xgp.origin='PROVIDER' AND xgp.review_state<>'REJECTED') OR xgp.review_state='ACCEPTED' OR (xgp.origin='DATASET' AND xgp.review_state='UNREVIEWED'))\n"
                f"AND xd.source_policy='PERMITTED' AND NOT xd.stale AND {self._eligible_sql('xd')} AND {match_terms})")
            params.extend(terms)
        return " AND ".join(clauses), params

    def _eligible_sql(self, document_alias: str = "sd") -> str:
        if document_alias not in {"sd", "ds", "yd", "gd", "ld", "cd", "xd"}:
            raise ValueError("unsupported semantic document alias")
        return f"""EXISTS(SELECT 1 FROM semantic_document_sources sds
            JOIN source_records sr ON sr.id=sds.source_record_id AND sr.catalog_source_id=sds.catalog_source_id
            JOIN catalog_sources cs ON cs.id=sds.catalog_source_id
            JOIN source_usage_permissions sup ON sup.id=sds.source_usage_permission_id AND sup.catalog_source_id=sds.catalog_source_id
            WHERE sds.semantic_document_id={document_alias}.id AND cs.content_policy='PERMITTED' AND cs.updated_at=sds.source_policy_updated_at AND sup.purpose='AI_EMBEDDING'
              AND sup.policy='PERMITTED' AND sup.updated_at=sds.permission_updated_at
              AND sr.payload_sha256 IS NOT DISTINCT FROM sds.source_payload_sha256
              AND sds.permission_snapshots<>'{{}}'::jsonb
              AND EXISTS (SELECT 1 FROM semantic_document_assertions da WHERE da.semantic_document_id=sds.semantic_document_id)
              AND NOT EXISTS (SELECT 1 FROM semantic_document_assertions da
                WHERE da.semantic_document_id=sds.semantic_document_id AND NOT cinesense_assertion_snapshot_current(
                  {document_alias}.movie_id,da.assertion_type,da.assertion_id,da.provenance_id,da.evidence_record_id,
                  da.source_record_id,da.origin_snapshot,da.review_state_snapshot))
              AND NOT EXISTS (SELECT 1 FROM jsonb_each(sds.permission_snapshots) ps
                LEFT JOIN LATERAL cinesense_effective_usage_permission(sds.catalog_source_id,'AI_EMBEDDING',sds.source_record_id,{document_alias}.movie_id,ps.key) ep ON true
                WHERE ep.id IS NULL OR ep.policy<>'PERMITTED' OR ep.id::text<>ps.value->>'id' OR ep.updated_at::text<>ps.value->>'updated_at')
              AND (sds.enrichment_permission_id IS NULL OR EXISTS (SELECT 1 FROM source_usage_permissions ep
                WHERE ep.id=sds.enrichment_permission_id AND ep.catalog_source_id=sds.catalog_source_id
                  AND ep.purpose='AI_ENRICHMENT' AND ep.policy='PERMITTED'
                  AND ep.updated_at=sds.enrichment_permission_updated_at))
              AND NOT EXISTS (SELECT 1 FROM jsonb_each(sds.enrichment_permission_snapshots) ps
                LEFT JOIN LATERAL cinesense_effective_usage_permission(sds.catalog_source_id,'AI_ENRICHMENT',sds.source_record_id,{document_alias}.movie_id,ps.key) ep ON true
                WHERE ep.id IS NULL OR ep.policy<>'PERMITTED' OR ep.id::text<>ps.value->>'id' OR ep.updated_at::text<>ps.value->>'updated_at'))
            AND NOT EXISTS(SELECT 1 FROM semantic_document_sources sx
            JOIN source_records rx ON rx.id=sx.source_record_id AND rx.catalog_source_id=sx.catalog_source_id
            JOIN catalog_sources cx ON cx.id=sx.catalog_source_id
            LEFT JOIN source_usage_permissions px ON px.id=sx.source_usage_permission_id AND px.catalog_source_id=sx.catalog_source_id
            WHERE sx.semantic_document_id={document_alias}.id AND (cx.content_policy<>'PERMITTED' OR sx.source_policy_updated_at IS NULL OR cx.updated_at<>sx.source_policy_updated_at OR px.id IS NULL OR px.purpose<>'AI_EMBEDDING' OR px.policy<>'PERMITTED' OR px.updated_at<>sx.permission_updated_at
              OR rx.payload_sha256 IS DISTINCT FROM sx.source_payload_sha256 OR sx.permission_snapshots='{{}}'::jsonb
              OR NOT EXISTS (SELECT 1 FROM semantic_document_assertions da WHERE da.semantic_document_id=sx.semantic_document_id)
              OR EXISTS (SELECT 1 FROM semantic_document_assertions da WHERE da.semantic_document_id=sx.semantic_document_id
                AND NOT cinesense_assertion_snapshot_current({document_alias}.movie_id,da.assertion_type,da.assertion_id,
                  da.provenance_id,da.evidence_record_id,da.source_record_id,da.origin_snapshot,da.review_state_snapshot))
              OR EXISTS (SELECT 1 FROM jsonb_each(sx.permission_snapshots) ps
                LEFT JOIN LATERAL cinesense_effective_usage_permission(sx.catalog_source_id,'AI_EMBEDDING',sx.source_record_id,{document_alias}.movie_id,ps.key) ep ON true
                WHERE ep.id IS NULL OR ep.policy<>'PERMITTED' OR ep.id::text<>ps.value->>'id' OR ep.updated_at::text<>ps.value->>'updated_at')
              OR (sx.enrichment_permission_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM source_usage_permissions ep
                WHERE ep.id=sx.enrichment_permission_id AND ep.catalog_source_id=sx.catalog_source_id
                  AND ep.purpose='AI_ENRICHMENT' AND ep.policy='PERMITTED'
                  AND ep.updated_at=sx.enrichment_permission_updated_at))
              OR EXISTS (SELECT 1 FROM jsonb_each(sx.enrichment_permission_snapshots) ps
                LEFT JOIN LATERAL cinesense_effective_usage_permission(sx.catalog_source_id,'AI_ENRICHMENT',sx.source_record_id,{document_alias}.movie_id,ps.key) ep ON true
                WHERE ep.id IS NULL OR ep.policy<>'PERMITTED' OR ep.id::text<>ps.value->>'id' OR ep.updated_at::text<>ps.value->>'updated_at')))"""

    def evidence_for_movie(self, movie_id: str, template_version: str) -> list[dict[str, Any]]:
        """Return evidence attached to current eligible documents for this movie.

        Evidence belongs to the semantic document and its contributing source
        traces; it does not depend on whether that document has a vector. This
        is important for lexical-only retrieval. Keep the same document and
        source eligibility predicate used by retrieval itself.
        """
        sql = f"""SELECT DISTINCT ON (er.id) sd.id::text AS semantic_document_id,er.id::text AS evidence_id,
                cs.source_key,er.evidence_key
            FROM movie_semantic_documents sd
            JOIN movie_semantic_document_evidence mde ON mde.semantic_document_id=sd.id
            JOIN evidence_records er ON er.id=mde.evidence_record_id
            JOIN semantic_document_sources sds ON sds.semantic_document_id=sd.id
              AND sds.source_record_id=er.source_record_id
            JOIN source_records sr ON sr.id=er.source_record_id
            JOIN catalog_sources cs ON cs.id=sds.catalog_source_id AND cs.id=sr.catalog_source_id
            WHERE sd.movie_id=%s AND sd.template_version=%s AND sd.source_policy='PERMITTED'
              AND NOT sd.stale AND sd.document_text IS NOT NULL AND {self._eligible_sql('sd')}
            ORDER BY er.id,sd.id"""
        rows = self.connection.execute(sql, (movie_id, template_version)).fetchall()
        return [dict(row) if hasattr(row, "keys") else {
            "semantic_document_id": str(row[0]), "evidence_id": str(row[1]),
            "source_key": row[2], "evidence_key": row[3],
        } for row in rows]

    def semantic(self, vector: list[float], space: dict[str, Any], filters: dict[str, Any], limit: int) -> list[dict[str, Any]]:
        if len(vector) != int(space["dimensions"]):
            raise ValueError("query vector dimensions do not match the selected embedding space")
        where, filter_params = self._filter_sql(filters)
        metric = {"COSINE": "<=>", "INNER_PRODUCT": "<#>", "L2": "<->"}[space["similarity_metric"]]
        sql = f"""SELECT m.id::text AS movie_id, title.title, year.release_year,
                me.embedding {metric} %s::vector AS distance
            FROM movie_embeddings me JOIN movie_semantic_documents sd ON sd.id=me.semantic_document_id
            JOIN movies m ON m.id=sd.movie_id
            JOIN LATERAL (SELECT t.title FROM movie_titles t JOIN assertion_provenance p ON p.id=t.provenance_id
                JOIN evidence_records te ON te.id=p.evidence_record_id
                JOIN source_records tsr ON tsr.id=te.source_record_id
                WHERE t.movie_id=m.id AND t.title_type='PRIMARY' AND t.valid_to IS NULL AND t.valid_from<=now() AND ((p.origin='PROVIDER' AND p.review_state<>'REJECTED') OR p.review_state='ACCEPTED' OR (p.origin='DATASET' AND p.review_state='UNREVIEWED'))
                  AND EXISTS (SELECT 1 FROM semantic_document_sources tds WHERE tds.semantic_document_id=sd.id
                    AND tds.source_record_id=tsr.id)
                ORDER BY (t.locale=sd.document_locale) DESC,t.locale,t.id LIMIT 1) title ON true
            LEFT JOIN LATERAL (SELECT extract(year from f.value_date)::int AS release_year
                FROM movie_fact_assertions f JOIN assertion_provenance p ON p.id=f.provenance_id
                JOIN evidence_records e ON e.id=p.evidence_record_id JOIN source_records sr ON sr.id=e.source_record_id
                JOIN catalog_sources cs ON cs.id=sr.catalog_source_id AND cs.content_policy='PERMITTED'
                JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_EMBEDDING',sr.id,m.id,'MOVIE_FACT') sup ON sup.policy='PERMITTED'
                WHERE f.movie_id=m.id AND f.fact_key='RELEASE_DATE' AND f.valid_to IS NULL AND f.valid_from<=now() AND ((p.origin='PROVIDER' AND p.review_state<>'REJECTED') OR p.review_state='ACCEPTED' OR (p.origin='DATASET' AND p.review_state='UNREVIEWED'))
                  AND EXISTS (SELECT 1 FROM semantic_document_sources fds WHERE fds.semantic_document_id=sd.id AND fds.source_record_id=sr.id)
                ORDER BY f.valid_from DESC LIMIT 1) year ON true
            WHERE me.embedding_space_id=%s AND sd.template_version=%s AND sd.source_policy='PERMITTED'
                AND NOT sd.stale AND sd.document_text IS NOT NULL AND {self._eligible_sql()} AND {where}
            ORDER BY distance, m.id LIMIT %s"""
        serialized = "[" + ",".join(format(float(x), ".9g") for x in vector) + "]"
        rows = self.connection.execute(sql, [serialized, space["id"], space["template_version"], *filter_params, limit]).fetchall()
        return [dict(row) if hasattr(row, "keys") else {"movie_id": row[0], "title": row[1], "release_year": row[2], "distance": float(row[3])} for row in rows]

    def lexical(self, query: str, space: dict[str, Any], filters: dict[str, Any], limit: int) -> list[dict[str, Any]]:
        normalized = normalize_query(query)
        where, filter_params = self._filter_sql(filters)
        prefix = _like_prefix(normalized)
        # Two-character prefixes use the dedicated text_pattern_ops B-tree. Trigrams are reserved for >=3 chars.
        # Keep title typo matching conservative: short common words should not
        # make an unrelated title appear for a movie that is absent from the catalog.
        title_trigram = " OR similarity(t.normalized_title,%s)>=0.40" if len(normalized) >= 3 else ""
        title_trigram_args: list[Any] = [normalized] if title_trigram else []
        name_trigram = " OR similarity(pn.normalized_name,%s)>=0.18" if len(normalized) >= 3 else ""
        name_trigram_args: list[Any] = [normalized] if name_trigram else []
        sql = f"""WITH candidates AS (
            SELECT m.id AS movie_id, t.title AS matched, 'title'::text AS field,
                   CASE WHEN t.normalized_title=%s THEN 4.0 WHEN t.normalized_title LIKE %s ESCAPE '\\' THEN 3.0
                        ELSE similarity(t.normalized_title,%s) END AS score
            FROM movie_titles t JOIN movies m ON m.id=t.movie_id JOIN assertion_provenance p ON p.id=t.provenance_id
            WHERE t.valid_to IS NULL AND t.valid_from<=now() AND ((p.origin='PROVIDER' AND p.review_state<>'REJECTED') OR p.review_state='ACCEPTED' OR (p.origin='DATASET' AND p.review_state='UNREVIEWED'))
              AND (t.normalized_title=%s OR t.normalized_title LIKE %s ESCAPE '\\'{title_trigram})
              AND EXISTS (SELECT 1 FROM evidence_records tre JOIN source_records trs ON trs.id=tre.source_record_id
                JOIN movie_semantic_documents sd ON sd.movie_id=m.id JOIN semantic_document_sources tds
                  ON tds.semantic_document_id=sd.id AND tds.source_record_id=trs.id
                WHERE tre.id=p.evidence_record_id AND sd.template_version=%s AND sd.source_policy='PERMITTED' AND NOT sd.stale
                  AND {self._eligible_sql()})
            UNION ALL
            SELECT sd.movie_id, 'approved narrative metadata'::text,'narrative_metadata', ts_rank_cd(sd.search_vector, plainto_tsquery('simple',%s))
            FROM movie_semantic_documents sd WHERE sd.template_version=%s AND sd.source_policy='PERMITTED' AND NOT sd.stale
              AND sd.search_vector @@ plainto_tsquery('simple',%s) AND {self._eligible_sql()}
            UNION ALL
            SELECT named.movie_id,named.name,'cast_member',named.score FROM (
                SELECT mc.movie_id,pn.name,CASE WHEN pn.normalized_name LIKE %s ESCAPE '\\' THEN 2.5 ELSE 2.0 END AS score
                FROM movie_credits mc JOIN assertion_provenance cp ON cp.id=mc.provenance_id
                JOIN evidence_records ce ON ce.id=cp.evidence_record_id JOIN source_records cr ON cr.id=ce.source_record_id
                JOIN catalog_sources csrc ON csrc.id=cr.catalog_source_id AND csrc.content_policy='PERMITTED'
                JOIN LATERAL cinesense_effective_usage_permission(csrc.id,'AI_EMBEDDING',cr.id,mc.movie_id,'MOVIE_CREDIT') cup ON cup.policy='PERMITTED'
                JOIN person_names pn ON pn.person_id=mc.person_id AND pn.name_type='PRIMARY'
                JOIN assertion_provenance np ON np.id=pn.provenance_id
                JOIN evidence_records ne ON ne.id=np.evidence_record_id JOIN source_records nr ON nr.id=ne.source_record_id
                JOIN catalog_sources nsrc ON nsrc.id=nr.catalog_source_id AND nsrc.content_policy='PERMITTED'
                JOIN LATERAL cinesense_effective_usage_permission(nsrc.id,'AI_EMBEDDING',nr.id,mc.movie_id,'PERSON_NAME') nup ON nup.policy='PERMITTED'
                WHERE mc.valid_to IS NULL AND mc.valid_from<=now() AND pn.valid_to IS NULL AND pn.valid_from<=now() AND mc.credit_type='CAST'
                  AND ((cp.origin='PROVIDER' AND cp.review_state<>'REJECTED') OR cp.review_state='ACCEPTED' OR (cp.origin='DATASET' AND cp.review_state='UNREVIEWED'))
                  AND ((np.origin='PROVIDER' AND np.review_state<>'REJECTED') OR np.review_state='ACCEPTED' OR (np.origin='DATASET' AND np.review_state='UNREVIEWED'))
                  AND EXISTS (SELECT 1 FROM movie_semantic_documents cd
                    JOIN semantic_document_sources cds ON cds.semantic_document_id=cd.id AND cds.source_record_id=cr.id
                    JOIN semantic_document_sources nds ON nds.semantic_document_id=cd.id AND nds.source_record_id=nr.id
                    WHERE cd.movie_id=mc.movie_id AND cd.template_version=%s AND cd.source_policy='PERMITTED'
                      AND NOT cd.stale AND {self._eligible_sql('cd')})
                  AND (pn.normalized_name LIKE %s ESCAPE '\\' OR position(%s in pn.normalized_name)>0{name_trigram})
                ORDER BY score DESC,mc.movie_id LIMIT 500
            ) named
            ), ranked AS (SELECT c.movie_id,c.field,max(c.score) AS score FROM candidates c GROUP BY c.movie_id,c.field)
            SELECT m.id::text AS movie_id,title.title,year.release_year,
                array_agg(DISTINCT ranked.field ORDER BY ranked.field) AS matched_fields,
                max(ranked.score) AS lexical_score
            FROM ranked JOIN movies m ON m.id=ranked.movie_id
            JOIN LATERAL (SELECT t.title FROM movie_titles t JOIN assertion_provenance p ON p.id=t.provenance_id
                JOIN evidence_records te ON te.id=p.evidence_record_id
                JOIN source_records tsr ON tsr.id=te.source_record_id
                WHERE t.movie_id=m.id AND t.title_type='PRIMARY' AND t.valid_to IS NULL AND t.valid_from<=now() AND ((p.origin='PROVIDER' AND p.review_state<>'REJECTED') OR p.review_state='ACCEPTED' OR (p.origin='DATASET' AND p.review_state='UNREVIEWED'))
                  AND EXISTS (SELECT 1 FROM semantic_document_sources tds JOIN movie_semantic_documents ds ON ds.id=tds.semantic_document_id
                    WHERE ds.movie_id=m.id AND tds.source_record_id=tsr.id AND ds.template_version=%s
                      AND ds.source_policy='PERMITTED' AND NOT ds.stale AND {self._eligible_sql('ds')})
                ORDER BY t.locale='en-US' DESC,t.locale,t.id LIMIT 1) title ON true
            LEFT JOIN LATERAL (SELECT extract(year from f.value_date)::int AS release_year FROM movie_fact_assertions f
                JOIN assertion_provenance p ON p.id=f.provenance_id
                JOIN evidence_records e ON e.id=p.evidence_record_id JOIN source_records sr ON sr.id=e.source_record_id
                JOIN catalog_sources cs ON cs.id=sr.catalog_source_id AND cs.content_policy='PERMITTED'
                JOIN LATERAL cinesense_effective_usage_permission(cs.id,'AI_EMBEDDING',sr.id,m.id,'MOVIE_FACT') sup ON sup.policy='PERMITTED'
                WHERE f.movie_id=m.id AND f.fact_key='RELEASE_DATE'
                AND f.valid_to IS NULL AND f.valid_from<=now() AND ((p.origin='PROVIDER' AND p.review_state<>'REJECTED') OR p.review_state='ACCEPTED' OR (p.origin='DATASET' AND p.review_state='UNREVIEWED'))
                AND EXISTS (SELECT 1 FROM movie_semantic_documents yd JOIN semantic_document_sources fds ON fds.semantic_document_id=yd.id
                  WHERE yd.movie_id=m.id AND yd.template_version=%s AND fds.source_record_id=sr.id
                    AND yd.source_policy='PERMITTED' AND NOT yd.stale AND {self._eligible_sql('yd')})
                ORDER BY f.valid_from DESC LIMIT 1) year ON true
            WHERE {where} GROUP BY m.id,title.title,year.release_year
            ORDER BY max(ranked.score) DESC,m.id LIMIT %s"""
        args = [normalized, prefix, normalized, normalized, prefix, *title_trigram_args, space["template_version"],
                query, space["template_version"], query,
                prefix, space["template_version"], prefix, normalized, *name_trigram_args,
                space["template_version"], space["template_version"],
                *filter_params, limit]
        rows = self.connection.execute(sql, args).fetchall()
        return [dict(row) if hasattr(row, "keys") else {"movie_id": row[0], "title": row[1], "release_year": row[2], "matched_fields": list(row[3]), "lexical_score": float(row[4])} for row in rows]
