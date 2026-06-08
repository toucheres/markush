import argparse
import csv
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from html.parser import HTMLParser
from typing import Any


PDF_BASE_URL = "https://image-ppubs.uspto.gov/dirsearch-public/print/downloadPdf/{}"
SERPAPI_BASE_URL = "https://serpapi.com/search.json"


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def get_env_value(*names: str) -> str:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def normalize_application_number(raw_value: str) -> str:
    value = raw_value.strip().upper()
    value = re.sub(r"[^0-9A-Z]", "", value)
    if value.startswith("US"):
        value = value[2:]
    if not value:
        raise SystemExit("--application-number is required")
    return value


def build_pdf_url(us_id: str) -> str:
    return PDF_BASE_URL.format(us_id)


def build_serpapi_patent_id(application_number: str) -> str:
    value = application_number.strip().upper()
    value = re.sub(r"\s+", "", value)
    if not value.startswith("US"):
        value = f"US{value}"
    return f"patent/{value}/en"


def fetch_json(url: str, params: dict[str, str]) -> dict[str, Any]:
    request_url = f"{url}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(
        request_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125 Safari/537.36",
            "Accept": "application/json,*/*",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            payload = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"Failed to fetch JSON from {request_url}: HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"Failed to fetch JSON from {request_url}: {exc.reason}") from exc

    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Failed to decode JSON from {request_url}: {exc}") from exc
    if isinstance(data, dict) and data.get("error"):
        raise SystemExit(str(data["error"]))
    return data


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        text = data.strip()
        if text:
            self.parts.append(text)


def html_to_text(value: str) -> str:
    parser = TextExtractor()
    parser.feed(value)
    text = " ".join(parser.parts)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def safe_slug(value: str) -> str:
    value = re.sub(r"[^0-9A-Za-z]+", "_", value.strip())
    value = re.sub(r"_+", "_", value).strip("_")
    return value or "item"


def build_us_text_dump(result: dict[str, Any]) -> str:
    lines: list[str] = []

    def add(label: str, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, str):
            cleaned = value.strip()
            if cleaned:
                lines.append(f"{label}: {cleaned}")
            return
        if isinstance(value, list):
            if not value:
                return
            lines.append(f"{label}:")
            for item in value:
                if isinstance(item, str):
                    item_text = item.strip()
                    if item_text:
                        lines.append(item_text)
                elif isinstance(item, dict):
                    item_text = ", ".join(f"{k}={v}" for k, v in item.items() if v not in (None, ""))
                    if item_text:
                        lines.append(item_text)
                else:
                    lines.append(str(item))
            return
        if isinstance(value, dict):
            if not value:
                return
            lines.append(f"{label}:")
            for key, item in value.items():
                add(f"  {key}", item)
            return
        lines.append(f"{label}: {value}")

    add("title", result.get("title"))
    add("type", result.get("type"))
    add("publication_number", result.get("publication_number"))
    add("application_number", result.get("application_number"))
    add("country", result.get("country"))
    add("priority_date", result.get("priority_date"))
    add("filing_date", result.get("filing_date"))
    add("publication_date", result.get("publication_date"))
    add("assignees", result.get("assignees"))
    add("inventors", result.get("inventors"))
    add("abstract", result.get("abstract"))
    add("abstract_original", result.get("abstract_original"))
    add("claims", result.get("claims"))
    add("description", html_to_text(result.get("description_html", "")))
    add("classifications", result.get("classifications"))
    add("events", result.get("events"))
    add("legal_events", result.get("legal_events"))
    add("external_links", result.get("external_links"))
    add("patent_citations", result.get("patent_citations"))
    add("cited_by", result.get("cited_by"))
    add("similar_documents", result.get("similar_documents"))

    return "\n".join(lines).strip() + "\n"


def format_key_value_lines(items: list[tuple[str, Any]]) -> str:
    lines: list[str] = []
    for key, value in items:
        if value in (None, "", [], {}):
            continue
        if isinstance(value, list):
            lines.append(f"{key}:")
            for item in value:
                if isinstance(item, dict):
                    row = "; ".join(
                        f"{sub_key}={sub_value}"
                        for sub_key, sub_value in item.items()
                        if sub_value not in (None, "", [], {})
                    )
                    if row:
                        lines.append(row)
                else:
                    lines.append(str(item))
            continue
        if isinstance(value, dict):
            lines.append(f"{key}:")
            for sub_key, sub_value in value.items():
                if sub_value not in (None, "", [], {}):
                    lines.append(f"{sub_key}: {sub_value}")
            continue
        lines.append(f"{key}: {value}")
    return "\n".join(lines).strip() + "\n"


def render_us_main_html(result: dict[str, Any]) -> str:
    title = html.escape(str(result.get("title") or ""))
    publication_number = html.escape(str(result.get("publication_number") or ""))
    application_number = html.escape(str(result.get("application_number") or ""))
    country = html.escape(str(result.get("country") or ""))
    assignees = html.escape("; ".join(result.get("assignees") or []))
    inventors = ", ".join(html.escape(item.get("name", "")) for item in result.get("inventors") or [] if isinstance(item, dict))
    abstract = html.escape(str(result.get("abstract") or ""))
    priority_date = html.escape(str(result.get("priority_date") or ""))
    filing_date = html.escape(str(result.get("filing_date") or ""))
    publication_date = html.escape(str(result.get("publication_date") or ""))
    status = html.escape(str(result.get("search_metadata", {}).get("status") or ""))
    pdf_url = html.escape(str(result.get("pdf") or ""))
    family_id = html.escape(str(result.get("family_id") or ""))
    page_count = html.escape(str(len(result.get("images") or [])))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{title} - Google Patents Details</title>
  <style>
    body {{ font-family: Arial, Helvetica, sans-serif; margin: 24px; color: #1f2937; }}
    h1 {{ margin: 0 0 8px; font-size: 28px; }}
    h2 {{ margin-top: 28px; font-size: 20px; }}
    table {{ border-collapse: collapse; width: 100%; max-width: 1200px; }}
    th, td {{ border: 1px solid #d1d5db; padding: 8px 10px; vertical-align: top; text-align: left; }}
    th {{ width: 220px; background: #f9fafb; }}
    .muted {{ color: #6b7280; }}
    .card {{ max-width: 1200px; }}
    pre {{ white-space: pre-wrap; word-break: break-word; background: #f9fafb; border: 1px solid #e5e7eb; padding: 12px; }}
    ul {{ margin-top: 8px; }}
    a {{ color: #0f766e; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{title}</h1>
    <div class="muted">Synthetic US patent detail page generated from SerpApi</div>
    <h2>Bibliographic Data</h2>
    <table>
      <tr><th>Publication number</th><td>{publication_number}</td></tr>
      <tr><th>Application number</th><td>{application_number}</td></tr>
      <tr><th>Country</th><td>{country}</td></tr>
      <tr><th>Assignees</th><td>{assignees}</td></tr>
      <tr><th>Inventors</th><td>{inventors}</td></tr>
      <tr><th>Priority date</th><td>{priority_date}</td></tr>
      <tr><th>Filing date</th><td>{filing_date}</td></tr>
      <tr><th>Publication date</th><td>{publication_date}</td></tr>
      <tr><th>Status</th><td>{status}</td></tr>
      <tr><th>Family ID</th><td>{family_id}</td></tr>
      <tr><th>Image pages</th><td>{page_count}</td></tr>
      <tr><th>PDF</th><td><a href="{pdf_url}" target="_blank" rel="noopener noreferrer">{pdf_url}</a></td></tr>
    </table>
    <h2>Abstract</h2>
    <pre>{abstract}</pre>
  </div>
</body>
</html>
"""


def build_us_doclist_rows(result: dict[str, Any], application_number: str) -> list[dict[str, str]]:
    publication_date = str(result.get("publication_date") or "")
    priority_date = str(result.get("priority_date") or "")
    rows: list[dict[str, str]] = []

    def add_row(document_id: str, date: str, title: str, phase: str, pages: int | str) -> None:
        rows.append(
            {
                "applicationNumber": application_number,
                "documentId": document_id,
                "date": date,
                "title": title,
                "phase": phase,
                "pages": str(pages),
            }
        )

    add_row(f"{application_number}-serpapi-json", publication_date, "SerpApi patent details JSON", "Synthetic details", 1)
    add_row(f"{application_number}-main", publication_date, "Synthetic main page", "Bibliographic", 1)
    add_row(f"{application_number}-abstract", publication_date, "Abstract", "Bibliographic", 1)
    add_row(f"{application_number}-claims", publication_date, "Claims", "Bibliographic", max(1, len(result.get("claims") or [])))
    add_row(f"{application_number}-description", publication_date, "Description", "Bibliographic", 1)
    add_row(f"{application_number}-classifications", publication_date, "Classifications", "Bibliographic", max(1, len(result.get("classifications") or [])))
    add_row(f"{application_number}-worldwide-applications", priority_date or publication_date, "World-wide applications", "Family", max(1, sum(len(v) for v in (result.get("worldwide_applications") or {}).values())))
    add_row(f"{application_number}-patent-citations", publication_date, "Backward patent citations", "Citations", max(1, len((result.get("patent_citations") or {}).get("original") or [])))
    add_row(f"{application_number}-cited-by", publication_date, "Forward patent citations", "Citations", max(1, len((result.get("cited_by") or {}).get("original") or [])))
    add_row(f"{application_number}-events", publication_date, "Events", "Legal / events", max(1, len(result.get("events") or [])))
    add_row(f"{application_number}-legal-events", publication_date, "Legal events", "Legal / events", max(1, len(result.get("legal_events") or [])))
    add_row(f"{application_number}-external-links", publication_date, "External links", "Metadata", max(1, len(result.get("external_links") or [])))
    add_row(f"{application_number}-similar-documents", publication_date, "Similar documents", "Metadata", max(1, len(result.get("similar_documents") or [])))
    add_row(f"{application_number}-serpapi", publication_date, "Flattened SerpApi text dump", "Text dump", 1)
    return rows


def render_doclist_html(application_number: str, rows: list[dict[str, str]]) -> str:
    body = "".join(
        "<tr>"
        + f"<td>{html.escape(row['applicationNumber'])}</td>"
        + f"<td>{html.escape(row['documentId'])}</td>"
        + f"<td>{html.escape(row['date'])}</td>"
        + f"<td>{html.escape(row['title'])}</td>"
        + f"<td>{html.escape(row['phase'])}</td>"
        + f"<td class='right'>{html.escape(row['pages'])}</td>"
        + "</tr>"
        for row in rows
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(application_number)} - Synthetic doclist</title>
  <style>
    body {{ font-family: Arial, Helvetica, sans-serif; margin: 24px; color: #1f2937; }}
    table {{ border-collapse: collapse; width: 100%; max-width: 1400px; }}
    th, td {{ border: 1px solid #d1d5db; padding: 8px 10px; vertical-align: top; text-align: left; }}
    th {{ background: #f9fafb; }}
    .right {{ text-align: right; }}
    .muted {{ color: #6b7280; }}
  </style>
</head>
<body>
  <h1>{html.escape(application_number)} Synthetic document list</h1>
  <p class="muted">Generated from SerpApi Google Patents Details data</p>
  <table>
    <thead>
      <tr><th>applicationNumber</th><th>documentId</th><th>date</th><th>title</th><th>phase</th><th>pages</th></tr>
    </thead>
    <tbody>
      {body}
    </tbody>
  </table>
</body>
</html>
"""


def write_us_section_files(case_dir: Path, docs_dir: Path, application_number: str, result: dict[str, Any]) -> tuple[Path, Path, list[dict[str, str]]]:
    main_path = case_dir / f"{application_number}-main.html"
    rows = build_us_doclist_rows(result, application_number)
    doclist_csv_path = case_dir / f"{application_number}-doclist.csv"
    doclist_html_path = case_dir / f"{application_number}-doclist.html"

    main_path.write_text(render_us_main_html(result), encoding="utf-8", newline="\n")
    with doclist_csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["applicationNumber", "documentId", "date", "title", "phase", "pages"])
        writer.writeheader()
        writer.writerows(rows)
    doclist_html_path.write_text(render_doclist_html(application_number, rows), encoding="utf-8", newline="\n")

    abstract_text = str(result.get("abstract") or "").strip()
    claims = result.get("claims") or []
    description_text = html_to_text(str(result.get("description_html") or ""))
    classifications = result.get("classifications") or []
    events = result.get("events") or []
    legal_events = result.get("legal_events") or []
    external_links = result.get("external_links") or []
    world_apps = result.get("worldwide_applications") or {}
    patent_citations = (result.get("patent_citations") or {}).get("original") or []
    cited_by = (result.get("cited_by") or {}).get("original") or []
    similar_documents = result.get("similar_documents") or []

    text_files: dict[str, str] = {
        f"{application_number}_abstract.txt": format_key_value_lines([("abstract", abstract_text)]),
        f"{application_number}_claims.txt": "\n\n".join(f"{index}. {claim}" for index, claim in enumerate(claims, start=1)) + ("\n" if claims else ""),
        f"{application_number}_description.txt": description_text + ("\n" if description_text else ""),
        f"{application_number}_classifications.txt": format_key_value_lines(
            [
                (
                    "classifications",
                    [
                        {
                            "code": item.get("code", ""),
                            "description": item.get("description", ""),
                            "leaf": item.get("leaf", ""),
                            "is_cpc": item.get("is_cpc", ""),
                        }
                        for item in classifications
                        if isinstance(item, dict)
                    ],
                )
            ]
        ),
        f"{application_number}_events.txt": format_key_value_lines(
            [
                (
                    "events",
                    [
                        {
                            "date": item.get("date", ""),
                            "title": item.get("title", ""),
                            "type": item.get("type", ""),
                            "document_id": item.get("document_id", ""),
                        }
                        for item in events
                        if isinstance(item, dict)
                    ],
                )
            ]
        ),
        f"{application_number}_legal_events.txt": format_key_value_lines(
            [
                (
                    "legal_events",
                    [
                        {
                            "date": item.get("date", ""),
                            "code": item.get("code", ""),
                            "title": item.get("title", ""),
                            "attributes": item.get("attributes", []),
                        }
                        for item in legal_events
                        if isinstance(item, dict)
                    ],
                )
            ]
        ),
        f"{application_number}_worldwide_applications.txt": format_key_value_lines([("worldwide_applications", world_apps)]),
        f"{application_number}_external_links.txt": format_key_value_lines([("external_links", external_links)]),
        f"{application_number}_patent_citations.txt": format_key_value_lines(
            [
                (
                    "patent_citations",
                    [
                        {
                            "label": f"D{index}",
                            "publication_number": item.get("publication_number", ""),
                            "title": item.get("title", ""),
                            "priority_date": item.get("priority_date", ""),
                            "publication_date": item.get("publication_date", ""),
                            "assignee_original": item.get("assignee_original", ""),
                            "serpapi_link": item.get("serpapi_link", ""),
                        }
                        for index, item in enumerate(patent_citations, start=1)
                        if isinstance(item, dict)
                    ],
                )
            ]
        ),
        f"{application_number}_cited_by.txt": format_key_value_lines(
            [
                (
                    "cited_by",
                    [
                        {
                            "label": f"C{index}",
                            "publication_number": item.get("publication_number", ""),
                            "title": item.get("title", ""),
                            "priority_date": item.get("priority_date", ""),
                            "publication_date": item.get("publication_date", ""),
                            "assignee_original": item.get("assignee_original", ""),
                            "serpapi_link": item.get("serpapi_link", ""),
                        }
                        for index, item in enumerate(cited_by, start=1)
                        if isinstance(item, dict)
                    ],
                )
            ]
        ),
        f"{application_number}_similar_documents.txt": format_key_value_lines([("similar_documents", similar_documents)]),
        f"{application_number}_serpapi.txt": build_us_text_dump(result),
    }

    for filename, content in text_files.items():
        (docs_dir / filename).write_text(content, encoding="utf-8", newline="\n")

    return main_path, doclist_csv_path, rows


def download_pdf(pdf_url: str, output_path: Path) -> None:
    request = urllib.request.Request(
        pdf_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125 Safari/537.36",
            "Accept": "application/pdf,*/*",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            with output_path.open("wb") as output_file:
                output_file.write(response.read())
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"Failed to download PDF from {pdf_url}: HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"Failed to download PDF from {pdf_url}: {exc.reason}") from exc


def download_description_html(description_url: str) -> str:
    if not description_url:
        return ""
    request = urllib.request.Request(
        description_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125 Safari/537.36",
            "Accept": "text/html,*/*",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            return response.read().decode("utf-8", errors="replace")
    except (urllib.error.HTTPError, urllib.error.URLError):
        return ""


def main() -> None:
    parser = argparse.ArgumentParser(description="US patent PDF download entry.")
    parser.add_argument("--application-number", required=True, help="US application number, e.g. US12345678")
    parser.add_argument("--output-root", default=".\\runs", help="Root directory for generated output")
    parser.add_argument("--output-file", default="", help="Optional path for a JSON manifest")
    parser.add_argument("--serpapi-api-key", default="", help="SerpApi API key. Falls back to SERPAPI_API_KEY or SERPAPI_KEY.")
    parser.add_argument("--env-file", default=".env", help="Dotenv file path used to load API keys.")
    args = parser.parse_args()

    load_dotenv(Path(args.env_file))

    application_number = args.application_number.strip().upper()
    us_id = normalize_application_number(application_number)

    output_root = Path(args.output_root)
    case_dir = output_root / application_number
    docs_dir = case_dir / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    patent_id = build_serpapi_patent_id(application_number)
    serpapi_key = args.serpapi_api_key.strip() or get_env_value("SERPAPI_API_KEY", "SERPAPI_KEY")

    serpapi_result: dict[str, Any] = {}
    if serpapi_key:
        serpapi_result = fetch_json(
            SERPAPI_BASE_URL,
            {
                "engine": "google_patents_details",
                "patent_id": patent_id,
                "api_key": serpapi_key,
            },
        )
        description_html = download_description_html(serpapi_result.get("description_link", ""))
        if description_html:
            serpapi_result["description_html"] = description_html

    main_html_path = case_dir / f"{application_number}-main.html"
    doclist_csv_path = case_dir / f"{application_number}-doclist.csv"
    doclist_html_path = case_dir / f"{application_number}-doclist.html"
    if serpapi_result:
        main_html_path, doclist_csv_path, _ = write_us_section_files(case_dir, docs_dir, application_number, serpapi_result)
        doclist_html_path = case_dir / f"{application_number}-doclist.html"

    pdf_path = docs_dir / f"US{us_id}.pdf"
    pdf_url = serpapi_result.get("pdf", "") or build_pdf_url(us_id)

    raw_json_path = case_dir / f"{application_number}-serpapi.json"
    if serpapi_result:
        raw_json_path.write_text(json.dumps(serpapi_result, ensure_ascii=False, indent=2), encoding="utf-8")

    text_dump_path = docs_dir / f"{application_number}_serpapi.txt"
    if serpapi_result:
        text_dump_path.write_text(build_us_text_dump(serpapi_result), encoding="utf-8")

    pdf_download_status = "downloaded"
    try:
        download_pdf(pdf_url, pdf_path)
    except SystemExit as exc:
        pdf_download_status = f"failed: {exc}"

    title = serpapi_result.get("title", "") if serpapi_result else ""
    assignees = serpapi_result.get("assignees", []) if serpapi_result else []
    filing_date = serpapi_result.get("filing_date", "") if serpapi_result else ""
    priority_date = serpapi_result.get("priority_date", "") if serpapi_result else ""
    status = serpapi_result.get("search_metadata", {}).get("status", "downloaded") if serpapi_result else "downloaded"

    manifest = {
        "jurisdiction": "US",
        "application_number": application_number,
        "us_id": us_id,
        "patent_id": patent_id,
        "pdf_url": pdf_url,
        "pdf_path": str(pdf_path),
        "pdf_download_status": pdf_download_status,
        "serpapi_api_key_used": bool(serpapi_key),
        "serpapi_json_path": str(raw_json_path) if serpapi_result else "",
        "serpapi_text_path": str(text_dump_path) if serpapi_result else "",
        "main_html_path": str(main_html_path) if serpapi_result else "",
        "doclist_csv_path": str(doclist_csv_path) if serpapi_result else "",
        "doclist_html_path": str(doclist_html_path) if serpapi_result else "",
        "title": title,
        "applicant": "; ".join(assignees) if isinstance(assignees, list) else str(assignees),
        "filing_date": filing_date,
        "priority_date": priority_date,
        "status": status,
    }

    output_file = Path(args.output_file) if args.output_file else case_dir / f"{application_number}-download.json"
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"Downloaded US PDF: {pdf_path}")
    if pdf_download_status != "downloaded":
        print(f"PDF download status: {pdf_download_status}")
    if serpapi_result:
        print(f"Fetched SerpApi patent details: {raw_json_path}")
        print(f"Wrote SerpApi text dump: {text_dump_path}")
    print(f"Wrote manifest: {output_file}")


if __name__ == "__main__":
    main()