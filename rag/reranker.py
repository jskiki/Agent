"""Rank fusion for lexical and vector candidates; no learned reranking model."""
from dataclasses import replace


def reciprocal_rank_fusion(lexical, vector, *, limit=5, k=60):
    if type(k) is not int or k <= 0 or type(limit) is not int or limit <= 0:
        raise ValueError("RRF k and limit must be positive integers")
    entries = {}
    for branch, hits in (("lexical",lexical),("vector",vector)):
        seen = set()
        rank = 0
        for hit in hits:
            if hit.chunk_id in seen:
                continue
            seen.add(hit.chunk_id)
            rank += 1
            entry = entries.setdefault(hit.chunk_id,{"hit":hit,"score":0.0,
                "lexical_score":None,"vector_score":None,"lexical_rank":None,"vector_rank":None})
            entry["score"] += 1 / (k + rank)
            entry[branch + "_score"] = hit.score
            entry[branch + "_rank"] = rank
    ordered = sorted(entries.values(),key=lambda entry:(-entry["score"],entry["hit"].chunk_id))[:limit]
    return [replace(entry["hit"],retrieval_method="hybrid_rrf",
                    **{key:value for key,value in entry.items() if key != "hit"}) for entry in ordered]
