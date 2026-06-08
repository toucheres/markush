"""Build US benchmark input JSON from a SerpApi-generated case directory.

Usage:
    python scripts/build_benchmark_input_us.py runs/US7326708 --application-number US7326708
"""

import argparse
import csv
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def norm_space(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def read_text(path: Path, limit: int | None = None) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except FileNotFoundError:
        return ""
    return text[:limit] if limit else text


def read_doclist(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def read_manifest(case_dir: Path, application_number: str) -> dict[str, Any]:
    candidates = [
        case_dir / f"{application_number}-download.json",
        case_dir / f"{application_number.lower()}-download.json",
    ]
    candidates.extend(case_dir.glob("*-download.json"))
    for path in candidates:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return {}
    return {}


# ---------------------------------------------------------------------------
# collect documents
# ---------------------------------------------------------------------------

def collect_document_texts(docs_dir: Path) -> list[dict[str, str]]:
    """Collect all .txt files in docs_dir (no EP filter)."""
    documents: list[dict[str, str]] = []
    if not docs_dir.exists():
        return documents
    for path in sorted(docs_dir.glob("*.txt")):
        text = read_text(path)
        if not text.strip():
            continue
        documents.append({"name": path.name, "text": text})
    return documents


# ---------------------------------------------------------------------------
# claim text
# ---------------------------------------------------------------------------

def extract_claim_text(documents: list[dict[str, str]]) -> dict[str, Any]:
    """Look for a *_claims.txt file first, then fall back to any file containing claim text."""
    # prefer explicit claims file
    for doc in documents:
        if doc["name"].endswith("_claims.txt"):
            text = doc["text"].strip()
            if text:
                normalized = re.sub(r"\r\n?", "\n", text)
                claim_match = re.search(
                    r"(?is)(?:claims?\s*)?(?:\n|\A)\s*1[\.\)]\s+(.*?)(?:\n\s*2[\.\)]\s+|\n\s*claim\s+2\b|\Z)",
                    normalized,
                )
                claim_1 = norm_space(claim_match.group(1)) if claim_match else norm_space(normalized[:3000])
                return {
                    "source": doc["name"],
                    "claim_1": claim_1[:5000],
                    "target_claims": [{"claim_number": 1, "text": claim_1[:5000]}] if claim_1 else [],
                }

    # fallback: any file containing a claim-like pattern
    for doc in documents:
        text = doc["text"].strip()
        if text and re.search(r"\bclaim[s]?\b", text, re.I):
            normalized = re.sub(r"\r\n?", "\n", text)
            claim_match = re.search(
                r"(?is)(?:claims?\s*)?(?:\n|\A)\s*1[\.\)]\s+(.*?)(?:\n\s*2[\.\)]\s+|\n\s*claim\s+2\b|\Z)",
                normalized,
            )
            claim_1 = norm_space(claim_match.group(1)) if claim_match else norm_space(normalized[:3000])
            if claim_1:
                return {
                    "source": doc["name"],
                    "claim_1": claim_1[:5000],
                    "target_claims": [{"claim_number": 1, "text": claim_1[:5000]}] if claim_1 else [],
                }
    return {"source": "", "claim_1": "", "target_claims": []}


# ---------------------------------------------------------------------------
# drug structure
# ---------------------------------------------------------------------------

def extract_drug_structure(documents: list[dict[str, str]], claim_data: dict[str, Any]) -> dict[str, Any]:
    snippets: list[dict[str, str]] = []
    smiles: list[str] = []
    pattern = re.compile(r"(.{0,160}(?:Formula|Markush|SMILES|structure of Formula|compound of Formula).{0,360})", re.I | re.S)
    smiles_pattern = re.compile(r"\bSMILES[:：]\s*([A-Za-z0-9@+\-\[\]\(\)=#$\\/%.]+)")

    for doc in documents:
        for match in pattern.finditer(doc["text"]):
            snippets.append({"source": doc["name"], "text": norm_space(match.group(1))[:700]})
            if len(snippets) >= 8:
                break
        for match in smiles_pattern.finditer(doc["text"]):
            smiles.append(match.group(1))
        if len(snippets) >= 8:
            break

    claim_text = claim_data.get("claim_1") or ""
    if claim_text and re.search(r"\bFormula\b|compound", claim_text, re.I):
        snippets.insert(0, {"source": claim_data.get("source", "claim_text"), "text": claim_text[:900]})

    return {
        "markush_or_formula_snippets": snippets[:8],
        "smiles": sorted(set(smiles)),
        "extraction_note": "自动抽取 Formula/Markush/SMILES 邻近文本；化学结构图像仍需人工或专用结构识别工具确认。",
    }


# ---------------------------------------------------------------------------
# specification data (snippets by keywords)
# ---------------------------------------------------------------------------

def snippets_by_keywords(documents: list[dict[str, str]], keywords: list[str], max_items: int = 8) -> list[dict[str, str]]:
    regex = re.compile(r"(.{0,180}(?:" + "|".join(re.escape(k) for k in keywords) + r").{0,420})", re.I | re.S)
    results: list[dict[str, str]] = []
    seen = set()
    for doc in documents:
        for match in regex.finditer(doc["text"]):
            snippet = norm_space(match.group(1))[:800]
            key = (doc["name"], snippet[:120])
            if key in seen:
                continue
            seen.add(key)
            results.append({"source": doc["name"], "text": snippet})
            if len(results) >= max_items:
                return results
    return results


def extract_specification_data(documents: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "examples": snippets_by_keywords(documents, ["Example", "Examples", "实施例"], 8),
        "pharmacology_or_effect_data": snippets_by_keywords(
            documents,
            ["MIC", "viability", "cell toxicity", "antifungal", "fungal", "activity", "药效", "毒性", "活性"],
            10,
        ),
        "synthesis_routes": snippets_by_keywords(
            documents,
            ["synthesis", "prepared", "preparation", "route", "scheme", "合成", "制备"],
            8,
        ),
        "use_descriptions": snippets_by_keywords(
            documents,
            ["treat", "treatment", "infection", "cryptococcosis", "Candida", "Aspergillus", "用途"],
            8,
        ),
        "comparative_data": snippets_by_keywords(
            documents,
            ["comparative", "closest prior art", "D3", "D5", "93%", "77%", "对比"],
            8,
        ),
    }


# ---------------------------------------------------------------------------
# prior art from patent_citations.txt
# ---------------------------------------------------------------------------

def extract_prior_art_from_citations(documents: list[dict[str, str]], top_k: int) -> list[dict[str, Any]]:
    """Extract prior-art documents from *_patent_citations.txt and *_cited_by.txt."""
    docs: list[dict[str, Any]] = []
    seen_pub: set[str] = set()

    for filename in sorted(d["name"] for d in documents):
        for doc in documents:
            if doc["name"] != filename:
                continue
            is_backward = "_patent_citations.txt" in filename
            is_forward = "_cited_by.txt" in filename
            if not (is_backward or is_forward):
                continue

            prefix = "D" if is_backward else "C"
            for line in doc["text"].splitlines():
                line = line.strip()
                if not line or not line.startswith("label="):
                    continue
                # parse key=value;key=value format
                parts = {}
                for part in line.split("; "):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        parts[k.strip()] = v.strip()
                pub = parts.get("publication_number", "")
                if not pub or pub in seen_pub:
                    continue
                seen_pub.add(pub)
                rank = len(docs) + 1
                if rank > top_k:
                    break
                citation = f"{prefix}{rank} {pub} {parts.get('title','')}"
                docs.append({
                    "rank": rank,
                    "citation": citation,
                    "mentioned_in_examined_text": True,
                    "retrieval_method": "serpapi_citation",
                    "official_source": "Google Patents / SerpApi",
                    "official_link": f"https://patents.google.com/patent/{pub}/en",
                    "mentions": 1,
                    "sources": [doc["name"]],
                })
            break

    return docs[:top_k]


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------

def build(case_dir: Path, application_number: str, top_k: int) -> dict[str, Any]:
    manifest = read_manifest(case_dir, application_number)
    docs_dir = case_dir / "docs"
    doclist_csv = case_dir / f"{application_number}-doclist.csv"

    documents = collect_document_texts(docs_dir)
    doc_rows = read_doclist(doclist_csv) if doclist_csv.exists() else []

    meta = {
        "jurisdiction": "US",
        "application_number": manifest.get("application_number", application_number),
        "title": manifest.get("title", ""),
        "applicant": manifest.get("applicant", ""),
        "filing_date": manifest.get("filing_date", ""),
        "priority_date": manifest.get("priority_date", ""),
        "register_status": manifest.get("status", ""),
    }

    claim_data = extract_claim_text(documents)

    return {
        "application_number": meta.get("application_number") or application_number,
        "benchmark_input": {
            "drug_structure": extract_drug_structure(documents, claim_data),
            "claim_text": claim_data,
            "jurisdiction": meta.get("jurisdiction", "US"),
            "filing_date": meta.get("filing_date", ""),
            "priority_date": meta.get("priority_date", ""),
            "specification_data": extract_specification_data(documents),
            "prior_art_docs": extract_prior_art_from_citations(documents, top_k),
        },
        "source_trace": {
            "case_dir": str(case_dir),
            "manifest_json": str(case_dir / f"{application_number}-download.json"),
            "docs_dir": str(docs_dir),
            "text_documents_used": [doc["name"] for doc in documents],
            "register_status": meta.get("register_status", ""),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Build US benchmark input JSON from a SerpApi-generated case directory.")
    parser.add_argument("case_dir", help="Case directory containing *-download.json and docs/*.txt")
    parser.add_argument("--application-number", default="", help="Application number, e.g. US7326708")
    parser.add_argument("--top-k", type=int, default=10, help="Number of prior-art documents to keep")
    parser.add_argument("-o", "--output", default="", help="Output JSON path")
    args = parser.parse_args()

    case_dir = Path(args.case_dir)
    application_number = args.application_number or case_dir.name.split("_")[0]
    result = build(case_dir, application_number, args.top_k)
    output = Path(args.output) if args.output else case_dir / f"{application_number}-benchmark-input.json"
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {output}")


if __name__ == "__main__":
    main()
