"""Compare dense and hybrid retrieval against labeled opinion excerpts."""
import argparse
import json
import os
import re

import httpx
from pathlib import Path

from backend.azure_search import AzureKeywordSearch, index_name
from backend.azure_vectors import AzureVectorError, cloud_index
from backend.corpus_config import corpus_config, keyword_release
from backend.embeddings import AZURE_MODEL, AzureEmbeddingError
from backend.key_vault import KeyVaultConfigurationError, load_vault_secrets
from backend.hybrid_search import keyword_search
from backend.main import find_sources, get_case_metadata, get_index
from backend.opinions import read_opinion


def normalized(text):
    return " ".join(re.findall(r"\w+", text.casefold()))


def evaluate(labels, index, cases, limit=5, *, azure_search=None, cloud=None):
    keywords = keyword_search(index)
    if keywords is None:
        raise ValueError("The benchmark requires an active Chroma corpus.")
    modes = [("semantic", index, None), ("hybrid", index, keywords)]
    if azure_search is not None:
        modes.append(("azure_hybrid", index, azure_search))
    if cloud is not None:
        modes.append(("azure_cloud_hybrid", cloud, AzureKeywordSearch(cloud.keyword_name)))
    rows = []
    for label in labels:
        case_id = label.get("case_id")
        target = normalized(label.get("evidence", ""))
        if case_id:
            case = cases.get(case_id)
            if not case:
                raise ValueError(f"{label['id']}: expected case {case_id} is missing")
            opinion = " ".join(text for _, text in read_opinion(case["_opinion_directory"]))
            if not target or target not in normalized(opinion):
                raise ValueError(f"{label['id']}: expected excerpt is absent from the opinion")
        row = {"id": label["id"], "group": label["group"], "case_id": case_id}
        for mode, active_index, search in modes:
            diagnostics = {}
            sources = find_sources(
                label["question"], active_index, cases, limit=limit, keywords=search, diagnostics=diagnostics,
            )
            if mode == "azure_hybrid" and diagnostics["retrieval"] not in {
                "azure-hybrid", "azure-no-keyword-matches",
            }:
                raise ValueError(f"{label['id']}: Azure Search fell back to local retrieval.")
            if mode == "azure_cloud_hybrid" and diagnostics["retrieval"] not in {
                "azure-cloud-hybrid", "azure-cloud-no-keyword-matches",
            }:
                raise ValueError(f"{label['id']}: cloud hybrid retrieval fell back.")
            row[mode] = {
                "case_hit": any(source["case_id"] == case_id for source in sources) if case_id else None,
                "evidence_hit": any(
                    source["case_id"] == case_id and target in normalized(source["passage"])
                    for source in sources
                ) if case_id else None,
                "returned_sources": len(sources),
                "ranked_case_ids": [source["case_id"] for source in sources],
            }
        rows.append(row)
    return rows


def check_citations(answer, sources):
    numbers = {
        int(number)
        for match in re.finditer(r"\[([0-9]{1,6}(?:\s*,\s*[0-9]{1,6})*)\]", answer)
        for number in match[1].split(",")
    }
    available = {source["number"] for source in sources}
    return sorted(numbers & available), sorted(numbers - available)


def labeled_citation_hits(label, sources, cited_numbers):
    case_id = label.get("case_id")
    if not case_id:
        return None, None
    cited_case_sources = [
        source for source in sources
        if source["number"] in cited_numbers and source.get("case_id") == case_id
    ]
    target = normalized(label.get("evidence") or "")
    excerpt_hit = any(
        target in normalized(source.get("passage") or "") for source in cited_case_sources
    ) if target else None
    return bool(cited_case_sources), excerpt_hit


def capture_answers(labels, url, provider, output):
    """Save each completed response and its evidence for human review."""
    completed = invalid_citations = labeled = case_hits = excerpt_labels = excerpt_hits = 0
    with httpx.Client(timeout=100, trust_env=False) as client, output.open("w", encoding="utf-8") as report:
        for label in labels:
            result = {
                "label": label, "answer": "", "sources": [], "error": None,
                "complete": False, "retrieval": None, "server_abstention": None,
            }
            event, data = "message", []
            try:
                with client.stream("POST", url, json={
                    "prompt": label["question"], "provider": provider,
                }) as response:
                    response.raise_for_status()
                    result["retrieval"] = response.headers.get("X-ArguLex-Retrieval")
                    for line in response.iter_lines():
                        if line.startswith("event: "):
                            event = line[7:]
                        elif line.startswith("data: "):
                            data.append(line[6:])
                        elif not line and data:
                            payload = "\n".join(data)
                            if event == "sources":
                                result["sources"] = json.loads(payload)
                            elif event == "abstention":
                                result["server_abstention"] = json.loads(payload)["reason"]
                            elif event == "generation_error":
                                result["error"] = payload
                            elif event == "message":
                                result["answer"] += payload
                            elif event == "close":
                                result["complete"] = payload == "complete"
                            event, data = "message", []
            except httpx.HTTPError as error:
                result["error"] = str(error)
            if not result["complete"] and result["error"] is None:
                result["error"] = "Answer stream ended without a completion event."
            result["cited_source_numbers"], result["unknown_citation_numbers"] = check_citations(
                result["answer"], result["sources"],
            )
            case_hit, excerpt_hit = labeled_citation_hits(
                label, result["sources"], result["cited_source_numbers"],
            ) if result["complete"] else (None, None)
            result["expected_case_cited"] = case_hit
            result["expected_excerpt_cited"] = excerpt_hit
            if result["complete"]:
                completed += 1
                invalid_citations += bool(result["unknown_citation_numbers"])
                labeled += case_hit is not None
                case_hits += case_hit is True
                excerpt_labels += excerpt_hit is not None
                excerpt_hits += excerpt_hit is True
            result["abstained"] = True if result["complete"] and result["server_abstention"] else None
            result["disposition_correct"] = None
            result["citations_support_claims"] = None
            report.write(json.dumps(result, ensure_ascii=False) + "\n")
            report.flush()
            if "rate limit" in (result["error"] or "").casefold():
                print(f"Provider rate limit reached after {label['id']}. Saved partial answers to {output}.")
                break
    print(f"{completed}/{len(labels)} answers completed; {invalid_citations} with unknown citation numbers")
    if labeled:
        print(f"Expected case cited: {case_hits}/{labeled}")
    if excerpt_labels:
        print(f"Expected excerpt cited: {excerpt_hits}/{excerpt_labels}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels", type=Path, default=Path(__file__).with_name("retrieval_benchmark.json"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--group", choices=("named", "issue", "outside"),
                        help="Run one question group")
    parser.add_argument("--limit", type=int, choices=range(1, 13), default=5)
    parser.add_argument("--answers-url", help="POST streaming endpoint for a manual answer review")
    parser.add_argument("--provider", default="groq")
    parser.add_argument("--compare-azure", action="store_true", help="Include Azure keyword retrieval")
    parser.add_argument("--compare-cloud-vector", action="store_true", help="Include verified cloud vector + keyword retrieval")
    args = parser.parse_args()
    labels = json.loads(args.labels.read_text(encoding="utf-8"))
    if args.group:
        labels = [label for label in labels if label["group"] == args.group]
        if not labels:
            parser.error(f"No questions found in group {args.group}.")
    if args.answers_url:
        if args.compare_azure or args.compare_cloud_vector:
            parser.error("Comparison options apply only to retrieval benchmarks.")
        if not args.output:
            parser.error("--answers-url requires --output for the JSONL review file")
        capture_answers(labels, args.answers_url, args.provider, args.output)
        return
    azure_search = None
    _, directory, manifest = corpus_config()
    if manifest.get("embedding_model") == AZURE_MODEL:
        try:
            load_vault_secrets()
        except KeyVaultConfigurationError as error:
            parser.error(str(error))
    if args.compare_azure or args.compare_cloud_vector:
        if manifest.get("index_backend") != "chroma":
            parser.error("--compare-azure requires a Chroma corpus release.")
        azure_search = AzureKeywordSearch(index_name(keyword_release(directory, manifest)))
    try:
        if os.getenv("ARGULEX_VECTOR_SEARCH") == "azure":
            parser.error("Set ARGULEX_VECTOR_SEARCH=local for comparison with the local baseline.")
        cloud = cloud_index(directory, manifest) if args.compare_cloud_vector else None
        rows = evaluate(labels, get_index(), get_case_metadata(), limit=args.limit,
                        azure_search=azure_search, cloud=cloud)
    except (ValueError, AzureEmbeddingError, AzureVectorError) as error:
        parser.error(str(error))
    answerable = [row for row in rows if row["case_id"]]
    outside = [row for row in rows if not row["case_id"]]
    modes = ["semantic", "hybrid"]
    if azure_search:
        modes.append("azure_hybrid")
    if args.compare_cloud_vector:
        modes.append("azure_cloud_hybrid")
    for mode in modes:
        print(f"{mode}: {sum(row[mode]['case_hit'] for row in answerable)}/{len(answerable)} expected cases; "
              f"{sum(row[mode]['evidence_hit'] for row in answerable)}/{len(answerable)} supporting excerpts; "
              f"{sum(bool(row[mode]['returned_sources']) for row in outside)}/{len(outside)} outside questions returned sources")
    if args.output:
        args.output.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
