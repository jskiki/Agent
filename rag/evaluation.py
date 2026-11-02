"""Small labeled retrieval evaluation, independent of answer generation."""


def evaluate_retrieval(search, cases):
    details, answerable, found, reciprocal, absent, correct_absent, errors = [], 0, 0, 0.0, 0, 0, 0
    for case in cases:
        report = search(case["query"])
        ranks = [rank for rank, hit in enumerate(report.hits, 1)
                 if hit.filename == case["expected_source"]
                 and (not case.get("expected_evidence") or case["expected_evidence"] in hit.content)]
        errors += bool(report.errors)
        if case["expected_source"] is None:
            absent += 1
            correct = not report.hits and not report.errors
            correct_absent += correct
        else:
            answerable += 1
            correct = bool(ranks)
            found += correct
            reciprocal += 1 / ranks[0] if ranks else 0
        details.append({"id": case["id"], "query": case["query"], "category": case["category"],
            "expected_source": case["expected_source"], "correct": correct, "errors": report.errors,
            "results": [{"rank": i, "filename": hit.filename, "chunk_index": hit.chunk_index,
                         "score": hit.score, "method": hit.retrieval_method} for i, hit in enumerate(report.hits, 1)]})
    categories = {}
    for detail in details:
        row = categories.setdefault(detail["category"],{"queries":0,"correct":0})
        row["queries"] += 1
        row["correct"] += int(detail["correct"])
    return {"categories":categories,"queries": len(cases), "answerable": answerable, "no_answer": absent,
            "recall_at_k": found / answerable if answerable else 0,
            "mrr": reciprocal / answerable if answerable else 0,
            "no_answer_accuracy": correct_absent / absent if absent else 0,
            "queries_with_errors": errors, "details": details}
