import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import re
import socket

import urllib.error
import urllib.parse
import urllib.request


BASE_URL = "https://data.uspto.gov"
SEARCH_PATH = "/ui/patent/applications/search"
DETAIL_PATH = "/ui/patent/applications/{application_number}"
DOCUMENTS_PATH = "/ui/patent/applications/{application_number}/documents"
DEFAULT_TIMEOUT = 30


# ---------------------------------------------------------------------------
#  force-flush  — 确保每条 print 立即出现在终端，不会因为缓冲让用户以为卡死
# ---------------------------------------------------------------------------
_print = print


def print(*args, **kwargs) -> None:  # type: ignore[no-redef]
	_print(*args, **kwargs)
	sys.stdout.flush()


@dataclass
class ProbeResult:
	name: str
	url: str
	ok: bool
	status: int | None
	reason: str
	payload: Any = None


def build_headers(cookie: str = "", extra_headers: dict[str, str] | None = None) -> dict[str, str]:
	headers = {
		"Accept": "application/json, text/plain, */*",
		"Content-Type": "application/json",
		"Origin": BASE_URL,
		"Referer": f"{BASE_URL}/patent-file-wrapper/search",
		"User-Agent": (
			"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
			"AppleWebKit/537.36 (KHTML, like Gecko) "
			"Chrome/149.0.0.0 Safari/537.36 Edg/149.0.0.0"
		),
	}
	if cookie.strip():
		headers["Cookie"] = cookie.strip()
	if extra_headers:
		headers.update(extra_headers)
	return headers


def default_search_payload(query: str | None, application_number: str | None, limit: int) -> dict[str, Any]:
	payload: dict[str, Any] = {
		"q": query if query else None,
		"filters": [],
		"rangeFilters": [],
		"pagination": {"offset": 0, "limit": limit},
		"sort": [{"field": "applicationMetaData.filingDate", "order": "Desc"}],
		"facets": [],
	}
	if application_number:
		payload["q"] = None
		payload["filters"] = [
			{
				"name": "applicationNumberText",
				"value": [application_number],
			}
		]
	return payload


def http_json_request(
	url: str,
	method: str = "GET",
	payload: dict[str, Any] | None = None,
	headers: dict[str, str] | None = None,
	timeout: int = DEFAULT_TIMEOUT,
) -> ProbeResult:
	body = None
	if payload is not None:
		body = json.dumps(payload).encode("utf-8")
	request = urllib.request.Request(url=url, data=body, headers=headers or {}, method=method)
	try:
		with urllib.request.urlopen(request, timeout=timeout) as response:
			raw = response.read().decode("utf-8", errors="replace")
			content_type = response.headers.get("Content-Type", "")
			parsed = parse_response_payload(raw, content_type)
			return ProbeResult(
				name=method,
				url=url,
				ok=True,
				status=getattr(response, "status", 200),
				reason="OK",
				payload=parsed,
			)
	except urllib.error.HTTPError as exc:
		raw = exc.read().decode("utf-8", errors="replace")
		parsed = parse_response_payload(raw, exc.headers.get("Content-Type", ""))
		return ProbeResult(
			name=method,
			url=url,
			ok=False,
			status=exc.code,
			reason=f"HTTP {exc.code}",
			payload=parsed,
		)
	except urllib.error.URLError as exc:
		return ProbeResult(
			name=method,
			url=url,
			ok=False,
			status=None,
			reason=f"URL error: {exc.reason}",
			payload=None,
		)


def extract_json_fragment(raw: str) -> Any:
	text = raw.lstrip()
	if text.startswith("{") or text.startswith("["):
		try:
			return json.loads(text)
		except json.JSONDecodeError:
			return None
	return None


def parse_response_payload(raw: str, content_type: str) -> Any:
	if "json" in content_type.lower():
		parsed = extract_json_fragment(raw)
		if parsed is not None:
			return parsed
	parsed = extract_json_fragment(raw)
	if parsed is not None:
		return parsed
	return raw


def summarize_payload(payload: Any, max_chars: int = 1200) -> str:
	text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
	if len(text) <= max_chars:
		return text
	return f"{text[:max_chars]}\n... [truncated {len(text) - max_chars} chars]"


def infer_application_number(search_payload: Any) -> str | None:
	if not isinstance(search_payload, dict):
		return None
	bag = search_payload.get("patentFileWrapperDataBag")
	if not isinstance(bag, list) or not bag:
		return None
	first = bag[0]
	if not isinstance(first, dict):
		return None
	value = first.get("applicationNumberText")
	if isinstance(value, str) and value.strip():
		return value.replace("/", "")
	return None


def extract_application_numbers(search_payload: Any) -> list[str]:
	"""Extract all application numbers from a search result payload."""
	if not isinstance(search_payload, dict):
		return []
	bag = search_payload.get("patentFileWrapperDataBag")
	if not isinstance(bag, list):
		return []
	numbers: list[str] = []
	for item in bag:
		if not isinstance(item, dict):
			continue
		value = item.get("applicationNumberText")
		if isinstance(value, str) and value.strip():
			numbers.append(value.replace("/", ""))
	return numbers


def safe_name(value: str) -> str:
	cleaned = re.sub(r'[<>:"/|?*\x00-\x1f]', "_", value).strip()
	cleaned = re.sub(r"_+", "_", cleaned)
	return cleaned or "file"


def compact_date(value: str) -> str:
	if not value:
		return "undated"
	match = re.match(r"(\d{4})-(\d{2})-(\d{2})", value)
	if not match:
		return safe_name(value)
	return "".join(match.groups())


def guess_extension(mime_type: str, download_url: str) -> str:
	path = urllib.parse.urlparse(download_url).path
	name = Path(path).name
	if "." in name:
		return Path(name).suffix
	mime = mime_type.upper()
	if mime == "PDF":
		return ".pdf"
	if mime == "MS_WORD":
		return ".docx"
	if mime == "XML":
		return ".xml"
	if mime == "ZIP":
		return ".zip"
	return ""


def build_download_filename(document: dict[str, Any], option: dict[str, Any], index: int) -> str:
	official_date = compact_date(str(document.get("officialDate") or ""))
	direction = safe_name(str(document.get("directionCategory") or "unknown")).lower()
	doc_code = safe_name(str(document.get("documentCode") or f"document_{index:03d}"))
	doc_desc = safe_name(str(document.get("documentCodeDescriptionText") or ""))
	doc_id = safe_name(str(document.get("documentIdentifier") or index))
	mime = safe_name(str(option.get("mimeTypeIdentifier") or "bin")).lower()
	extension = guess_extension(str(option.get("mimeTypeIdentifier") or ""), str(option.get("downloadUrl") or ""))
	parts = [official_date, direction, doc_code]
	if doc_desc:
		parts.append(doc_desc)
	parts.append(doc_id)
	parts.append(mime)
	return "__".join(parts) + extension


def download_binary(url: str, destination: Path, headers: dict[str, str], timeout: int) -> ProbeResult:
	request_headers = dict(headers)
	request_headers.pop("Content-Type", None)
	request = urllib.request.Request(url=url, headers=request_headers, method="GET")
	try:
		with urllib.request.urlopen(request, timeout=timeout) as response:
			destination.parent.mkdir(parents=True, exist_ok=True)
			with destination.open("wb") as fh:
				fh.write(response.read())
			return ProbeResult(
				name="DOWNLOAD",
				url=url,
				ok=True,
				status=getattr(response, "status", 200),
				reason=f"Saved to {destination}",
				payload={"path": str(destination)},
			)
	except urllib.error.HTTPError as exc:
		return ProbeResult(
			name="DOWNLOAD",
			url=url,
			ok=False,
			status=exc.code,
			reason=f"HTTP {exc.code}",
			payload=None,
		)
	except urllib.error.URLError as exc:
		return ProbeResult(
			name="DOWNLOAD",
			url=url,
			ok=False,
			status=None,
			reason=f"URL error: {exc.reason}",
			payload=None,
		)
	except TimeoutError:
		return ProbeResult(
			name="DOWNLOAD",
			url=url,
			ok=False,
			status=None,
			reason=f"Timed out after {timeout}s",
			payload=None,
		)
	except socket.timeout:
		return ProbeResult(
			name="DOWNLOAD",
			url=url,
			ok=False,
			status=None,
			reason=f"Socket timed out after {timeout}s",
			payload=None,
		)


def collect_downloads(documents_payload: Any) -> list[tuple[dict[str, Any], dict[str, Any]]]:
	if not isinstance(documents_payload, dict):
		return []
	document_bag = documents_payload.get("documentBag")
	if not isinstance(document_bag, list):
		return []
	items: list[tuple[dict[str, Any], dict[str, Any]]] = []
	for document in document_bag:
		if not isinstance(document, dict):
			continue
		for option in document.get("downloadOptionBag") or []:
			if not isinstance(option, dict):
				continue
			if option.get("downloadUrl"):
				items.append((document, option))
	return items


def print_result(result: ProbeResult) -> None:
	marker = "PASS" if result.ok else "FAIL"
	print(f"[{marker}] {result.url}")
	print(f"  status: {result.status}")
	print(f"  reason: {result.reason}")
	if result.payload is not None:
		print("  payload:")
		for line in summarize_payload(result.payload).splitlines():
			print(f"    {line}")


def parse_args() -> argparse.Namespace:
	parser = argparse.ArgumentParser(description="Probe USPTO Patent File Wrapper endpoints.")
	parser.add_argument("--application-number", help="Application number without slashes, e.g. 17123456")
	parser.add_argument("--query", default="semiconductor", help="Free text query for search probe")
	parser.add_argument("--cookie", default="", help="Raw Cookie header value copied from browser")
	parser.add_argument("--cookie-file", help="Read raw Cookie header value from a text file")
	parser.add_argument("--limit", type=int, default=5, help="Search page size")
	parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="HTTP timeout seconds")
	parser.add_argument("--save-json", help="Optional output path to save probe results JSON")
	parser.add_argument("--download", action="store_true", help="Download files from documents endpoint")
	parser.add_argument("--download-dir", default="scripts/forus/downloads", help="Download base directory")
	parser.add_argument("--download-mime", action="append", default=[], help="Limit downloads by mime type, e.g. PDF or XML")
	parser.add_argument("--max-downloads", type=int, default=0, help="Maximum files to download per application, 0 means no limit")
	parser.add_argument("--max-results", type=int, default=0, help="Maximum search results to process, 0 means no limit")
	parser.add_argument("--batch", action="store_true", help="Process all search results (same as --max-results 0)")
	return parser.parse_args()


def load_cookie(args: argparse.Namespace) -> str:
	if args.cookie_file:
		return Path(args.cookie_file).read_text(encoding="utf-8").strip()
	return args.cookie.strip()


def process_one_application(
	application_number: str,
	headers: dict[str, str],
	args: argparse.Namespace,
	results: list[dict[str, Any]],
) -> None:
	"""Fetch detail, documents and optionally download files for a single application."""
	print(f"    → 获取详情 {application_number} ...")
	detail_url = f"{BASE_URL}{DETAIL_PATH.format(application_number=application_number)}"
	detail_result = http_json_request(
		url=detail_url,
		method="GET",
		headers=headers,
		timeout=args.timeout,
	)
	print(f"--- Application {application_number} detail ---")
	print_result(detail_result)
	results.append(detail_result.__dict__)

	print(f"    → 获取文档列表 {application_number} ...")
	documents_url = f"{BASE_URL}{DOCUMENTS_PATH.format(application_number=application_number)}"
	documents_result = http_json_request(
		url=documents_url,
		method="GET",
		headers=headers,
		timeout=args.timeout,
	)
	print(f"--- Application {application_number} documents ---")
	print_result(documents_result)
	results.append(documents_result.__dict__)

	if args.download and documents_result.ok:
		download_dir = Path(args.download_dir) / application_number
		selected_mimes = {item.upper() for item in args.download_mime}
		download_items = collect_downloads(documents_result.payload)
		if selected_mimes:
			download_items = [
				(document, option)
				for document, option in download_items
				if str(option.get("mimeTypeIdentifier") or "").upper() in selected_mimes
			]
		if args.max_downloads > 0:
			download_items = download_items[: args.max_downloads]
		if not download_items:
			print(f"\nNo matching download items for {application_number}.")
		else:
			for index, (document, option) in enumerate(download_items, start=1):
				download_url = str(option.get("downloadUrl"))
				file_name = build_download_filename(document, option, index)
				destination = download_dir / file_name
				result = download_binary(download_url, destination, headers=headers, timeout=args.timeout)
				print()
				print_result(result)
				results.append(result.__dict__)


def main() -> int:
	args = parse_args()
	cookie = load_cookie(args)
	headers = build_headers(cookie=cookie)

	# ---- 兜底超时：防止 TCP 握手阶段无限等待 ----
	socket.setdefaulttimeout(args.timeout)

	search_payload = default_search_payload(args.query, args.application_number, args.limit)
	results: list[dict[str, Any]] = []

	print(f"正在搜索 USPTO Patent File Wrapper ...")
	print(f"  关键词: {args.query or '(无)'}")
	print(f"  申请号: {args.application_number or '(无)'}")
	print(f"  返回条数: {args.limit}")
	print(f"  请求 URL: {BASE_URL}{SEARCH_PATH}")

	search_result = http_json_request(
		url=f"{BASE_URL}{SEARCH_PATH}",
		method="POST",
		payload=search_payload,
		headers=headers,
		timeout=args.timeout,
	)
	print("--- Search 结果 ---")
	print_result(search_result)
	results.append(search_result.__dict__)

	# Determine which application numbers to process.
	if args.application_number:
		# Single application mode — exact lookup, backward compatible.
		application_numbers = [args.application_number]
	else:
		# Batch mode — extract all application numbers from search results.
		all_numbers = extract_application_numbers(search_result.payload)
		if args.max_results > 0:
			application_numbers = all_numbers[: args.max_results]
		else:
			application_numbers = all_numbers

	if not application_numbers:
		print("\nNo application number available for detail/documents probe.")
	else:
		total = len(application_numbers)
		for idx, application_number in enumerate(application_numbers, start=1):
			print(f"\n{'=' * 60}")
			print(f"Processing {idx}/{total}: {application_number}")
			print(f"{'=' * 60}")
			process_one_application(application_number, headers, args, results)

	if args.save_json:
		output_path = Path(args.save_json)
		output_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
		print(f"\nSaved results to {output_path}")

	return 0 if all(item["ok"] for item in results) else 1


if __name__ == "__main__":
	sys.exit(main())
