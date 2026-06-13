import argparse
import json
import sys
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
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

# 标准 facets — 必须非空,否则 CPC/ArtUnit 过滤会被 WAF 拦截
STANDARD_FACETS = [
	"applicationMetaData.applicationTypeLabelName",
	"applicationMetaData.publicationCategoryBag",
	"applicationMetaData.applicationStatusDescriptionText",
	"applicationMetaData.entityStatusData.businessEntityStatusCategory",
	"applicationMetaData.groupArtUnitNumber",
]

# 医药相关 CPC 分类号（必须带 * 通配符,精确码如 A61K 会被 WAF 拦截）
# 规则: API 只接受星号通配符格式 — A61K* ✓ / A61K ✗
MEDICAL_CPC_CODES = [
	"A61K*",   # 医药/牙科/梳妆用配制品 (药物制剂)
	"A61P*",   # 化合物或药物制剂的治疗活性
	"C07D*",   # 杂环化合物 (绝大多数小分子药物)
	"C07C*",   # 无环或碳环化合物
	"C07H*",   # 糖类; 核苷酸; 核酸
	"C07J*",   # 甾族化合物
	"C07K*",   # 肽
	"C12N*",   # 微生物或酶; 其组合物
	"C12P*",   # 发酵或使用酶的方法
	"C12Q*",   # 包含酶或微生物的测量或试验方法
	"G01N33/50*",  # 生物材料的化学分析 (诊断)
]


def _ensure_wildcard(cpc_codes: list[str]) -> list[str]:
	"""Auto-append ``*`` to CPC codes that don't already have one.

	USPTO API requires wildcard suffix; exact codes like ``A61K`` (no ``*``)
	are rejected by the WAF with an HTML challenge page.
	"""
	result: list[str] = []
	for code in cpc_codes:
		code = code.strip()
		if not code:
			continue
		if not code.endswith("*"):
			code = code + "*"
		result.append(code)
	return result if result else cpc_codes


# ---------------------------------------------------------------------------
#  force-flush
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


def default_search_payload(
	query: str | None,
	application_number: str | None,
	limit: int,
	cpc_codes: list[str] | None = None,
	art_units: list[str] | None = None,
	facets: list[str] | None = None,
) -> dict[str, Any]:
	"""Build a search payload for the USPTO Patent Applications API.

	Parameters
	----------
	cpc_codes : list[str] | None
	    CPC classification codes to filter.  **Must include wildcard ``*``**
	    suffix, e.g. ``["A61K*", "C07D*"]``.  Exact codes without ``*``
	    (like ``A61K``) are rejected by the WAF with an HTML challenge page.
	    Use :func:`_ensure_wildcard` to auto-append ``*`` if needed.
	art_units : list[str] | None
	    Group Art Unit numbers.  **Currently blocked by WAF** — kept for future use.
	facets : list[str] | None
	    Facet fields to request.  Must be non-empty for filters to work.
	    Defaults to ``STANDARD_FACETS``.
	"""
	if facets is None:
		facets = STANDARD_FACETS

	filters: list[dict[str, Any]] = []
	if application_number:
		filters.append({"name": "applicationNumberText", "value": [application_number]})
	if cpc_codes:
		filters.append({"name": "applicationMetaData.cpcClassificationBag", "value": list(cpc_codes)})
	if art_units:
		filters.append({"name": "applicationMetaData.groupArtUnitNumber", "value": list(art_units)})

	payload: dict[str, Any] = {
		"q": None if application_number else (query or ""),
		"filters": filters,
		"rangeFilters": [],
		"pagination": {"offset": 0, "limit": limit},
		"sort": [{"field": "applicationMetaData.filingDate", "order": "Desc"}],
		"facets": facets,
	}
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
	# 检测到 HTML 响应（被 WAF/CloudFront 拦截）视为失败
	if raw.lstrip().lower().startswith("<!doctype") or raw.lstrip().lower().startswith("<html"):
		return {"_html_detected": True, "_html_head": raw[:200]}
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


def print_result(result: "ProbeResult") -> None:
	marker = "PASS" if result.ok else "FAIL"
	print(f"[{marker}] {result.url}")
	print(f"  status: {result.status}")
	print(f"  reason: {result.reason}")
	if result.payload is not None:
		print("  payload:")
		for line in summarize_payload(result.payload).splitlines():
			print(f"    {line}")


# ============================================================================
#  Proxy pool  —  免费代理池，支持多源采集 + 验证 + 轮转
# ============================================================================

FREE_PROXY_SOURCES = [
	"https://api.proxyscrape.com/v2/?request=getproxies&protocol=https&timeout=10000&country=all",
	"https://www.proxy-list.download/api/v1/get?type=https",
	"https://raw.githubusercontent.com/TheSpeedX/SOCKS-List/master/http.txt",
	"https://api.proxyscrape.com/v2/?request=getproxies&protocol=http&timeout=10000&country=all",
]

PROXY_TEST_URL = "https://data.uspto.gov/assets/data/metadata.json"
PROXY_VALIDATE_TIMEOUT = 5
PROXY_MAX_POOL_SIZE = 30
PROXY_MAX_VALIDATE = 200


def _fetch_text(url: str, timeout: int = 10) -> str:
	"""Fetch a URL and return decoded text (no proxy)."""
	req = urllib.request.Request(url, headers={"User-Agent": "curl/8.0"})
	try:
		with urllib.request.urlopen(req, timeout=timeout) as resp:
			return resp.read().decode("utf-8", errors="replace")
	except Exception:
		return ""


def _parse_proxy_lines(text: str) -> list[str]:
	"""Parse IP:PORT lines from plain-text proxy lists."""
	proxies: list[str] = []
	for line in text.splitlines():
		line = line.strip()
		if not line or line.startswith("#"):
			continue
		# 有些 JSON 源会返回 ["ip:port","ip:port"]
		if line.startswith("[") and line.endswith("]"):
			try:
				items = json.loads(line)
				for item in items:
					if isinstance(item, str):
						proxies.append(item.strip())
			except json.JSONDecodeError:
				pass
			continue
		# 纯文本 IP:PORT
		if re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d{2,5}$", line):
			proxies.append(line)
	return proxies


def _validate_one_proxy(proxy: str, test_url: str, timeout: int) -> bool:
	"""Test whether a proxy can complete an HTTPS request."""
	proxy_url = f"http://{proxy}"
	proxy_handler = urllib.request.ProxyHandler({"https": proxy_url, "http": proxy_url})
	opener = urllib.request.build_opener(proxy_handler)
	req = urllib.request.Request(test_url, headers={"User-Agent": "curl/8.0"})
	try:
		with opener.open(req, timeout=timeout) as resp:
			return resp.status == 200
	except Exception:
		return False


class ProxyPool:
	"""Thread-safe rotating proxy pool."""

	def __init__(self) -> None:
		self._proxies: list[str] = []
		self._index: int = 0
		self._lock = threading.Lock()
		self._total_fetched: int = 0
		self._total_valid: int = 0

	@property
	def size(self) -> int:
		with self._lock:
			return len(self._proxies)

	def fetch(self, max_proxies: int = PROXY_MAX_POOL_SIZE, verbose: bool = True) -> int:
		"""Fetch proxies from all sources, validate, and add to pool."""
		raw: list[str] = []
		for src in FREE_PROXY_SOURCES:
			if verbose:
				print(f"  [proxy] 从 {src[:60]} 拉取 ...")
			text = _fetch_text(src, timeout=12)
			parsed = _parse_proxy_lines(text)
			raw.extend(parsed)
			if verbose:
				print(f"         获取 {len(parsed)} 条")

		# 去重
		seen: set[str] = set()
		unique: list[str] = []
		for p in raw:
			if p not in seen:
				seen.add(p)
				unique.append(p)

		# 去重后随机抽样，避免验证全部几千条
		if len(unique) > PROXY_MAX_VALIDATE:
			unique = random.sample(unique, PROXY_MAX_VALIDATE)

		self._total_fetched = len(unique)
		if verbose:
			print(f"  [proxy] 抽样 {len(unique)} 条，开始验证（超时 {PROXY_VALIDATE_TIMEOUT}s, {PROXY_MAX_POOL_SIZE} 并发）...")

		# 并发验证
		valid: list[str] = []
		done = threading.Event()
		valid_lock = threading.Lock()
		with ThreadPoolExecutor(max_workers=PROXY_MAX_POOL_SIZE) as executor:
			future_map = {executor.submit(_validate_one_proxy, p, PROXY_TEST_URL, PROXY_VALIDATE_TIMEOUT): p for p in unique}
			for future in as_completed(future_map):
				if done.is_set():
					future.cancel()
					continue
				proxy = future_map[future]
				try:
					if future.result():
						with valid_lock:
							valid.append(proxy)
							if len(valid) >= max_proxies:
								done.set()
				except Exception:
					pass
			# 取消剩余未完成的任务
			for f in future_map:
				f.cancel()

		self._total_valid = len(valid)
		with self._lock:
			self._proxies = valid
			self._index = 0

		if verbose:
			print(f"  [proxy] 验证通过 {len(valid)} 条（共检测 {len(unique)} 条）")
		return len(valid)

	def next(self) -> str | None:
		"""Return next proxy in round-robin, or None if pool is empty."""
		with self._lock:
			if not self._proxies:
				return None
			proxy = self._proxies[self._index]
			self._index = (self._index + 1) % len(self._proxies)
			return proxy

	def remove(self, proxy: str) -> None:
		"""Remove a failed proxy from the pool."""
		with self._lock:
			try:
				self._proxies.remove(proxy)
			except ValueError:
				pass
			if self._index >= len(self._proxies):
				self._index = 0

	def stats(self) -> dict[str, int]:
		with self._lock:
			return {"size": len(self._proxies), "fetched": self._total_fetched, "valid": self._total_valid}


# ---------------------------------------------------------------------------
#  HTTP helpers with optional proxy
# ---------------------------------------------------------------------------

def _build_opener(proxy: str | None = None) -> urllib.request.OpenerDirector:
	if proxy:
		proxy_url = f"http://{proxy}"
		return urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy_url, "http": proxy_url}))
	return urllib.request.build_opener()


def http_json_request_proxied(
	url: str,
	method: str = "GET",
	payload: dict[str, Any] | None = None,
	headers: dict[str, str] | None = None,
	timeout: int = DEFAULT_TIMEOUT,
	proxy: str | None = None,
) -> ProbeResult:
	"""Like http_json_request but routes through an optional proxy."""
	body = None
	if payload is not None:
		body = json.dumps(payload).encode("utf-8")
	opener = _build_opener(proxy)
	request = urllib.request.Request(url=url, data=body, headers=headers or {}, method=method)
	try:
		with opener.open(request, timeout=timeout) as response:
			raw = response.read().decode("utf-8", errors="replace")
			content_type = response.headers.get("Content-Type", "")
			parsed = parse_response_payload(raw, content_type)
			# 检测 HTML 拦截（被 CloudFront / WAF 挡了）
			html_detected = isinstance(parsed, dict) and parsed.get("_html_detected")
			return ProbeResult(
				name=method,
				url=url,
				ok=not html_detected,
				status=getattr(response, "status", 200),
				reason="HTML detected (WAF/blocked)" if html_detected else "OK",
				payload=parsed,
			)
	except urllib.error.HTTPError as exc:
		raw = exc.read().decode("utf-8", errors="replace")
		parsed = parse_response_payload(raw, exc.headers.get("Content-Type", ""))
		return ProbeResult(name=method, url=url, ok=False, status=exc.code, reason=f"HTTP {exc.code}", payload=parsed)
	except urllib.error.URLError as exc:
		return ProbeResult(name=method, url=url, ok=False, status=None, reason=f"URL error: {exc.reason}", payload=None)


def download_binary_proxied(
	url: str,
	destination: Path,
	headers: dict[str, str],
	timeout: int,
	proxy: str | None = None,
) -> ProbeResult:
	"""Like download_binary but routes through an optional proxy."""
	request_headers = dict(headers)
	request_headers.pop("Content-Type", None)
	opener = _build_opener(proxy)
	request = urllib.request.Request(url=url, headers=request_headers, method="GET")
	try:
		with opener.open(request, timeout=timeout) as response:
			destination.parent.mkdir(parents=True, exist_ok=True)
			with destination.open("wb") as fh:
				fh.write(response.read())
			return ProbeResult(
				name="DOWNLOAD", url=url, ok=True, status=getattr(response, "status", 200),
				reason=f"Saved to {destination}", payload={"path": str(destination)},
			)
	except urllib.error.HTTPError as exc:
		return ProbeResult(name="DOWNLOAD", url=url, ok=False, status=exc.code, reason=f"HTTP {exc.code}", payload=None)
	except urllib.error.URLError as exc:
		return ProbeResult(name="DOWNLOAD", url=url, ok=False, status=None, reason=f"URL error: {exc.reason}", payload=None)
	except (TimeoutError, socket.timeout):
		return ProbeResult(name="DOWNLOAD", url=url, ok=False, status=None, reason=f"Timed out after {timeout}s", payload=None)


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
	parser.add_argument("--concurrency", "-c", type=int, default=3, help="Number of concurrent workers (default 3)")
	parser.add_argument("--proxy", default="", help="Single proxy in ip:port format")
	parser.add_argument("--proxy-file", help="File with one ip:port proxy per line")
	parser.add_argument("--use-free-proxies", action="store_true", help="Auto-fetch and rotate free proxies from multiple sources")
	parser.add_argument("--proxy-test-url", default=PROXY_TEST_URL, help="URL used to validate proxies")
	# ---- 医药专利过滤 ----
	parser.add_argument(
		"--medical-only", action="store_true",
		help="Limit search to medical/pharma patents using 10 CPC wildcards: "
		     "A61K*/A61P*/C07D*/C07C*/C07H*/C07J*/C07K*/C12N*/C12P*/C12Q*/G01N33/50*",
	)
	parser.add_argument("--cpc", action="append", default=[],
		help="CPC classification filter (repeatable). Auto-appends * wildcard if missing. "
		     "Examples: --cpc A61K --cpc C07D --cpc A61K31")
	parser.add_argument("--art-unit", action="append", default=[],
		help="Group Art Unit filter (repeatable). WARNING: may be blocked by WAF.")
	return parser.parse_args()


def load_cookie(args: argparse.Namespace) -> str:
	if args.cookie_file:
		return Path(args.cookie_file).read_text(encoding="utf-8").strip()
	return args.cookie.strip()


def process_one_application(
	application_number: str,
	base_headers: dict[str, str],
	args: argparse.Namespace,
	proxy_pool: "ProxyPool | None" = None,
) -> list[dict[str, Any]]:
	"""Fetch detail, documents and optionally download files for a single application.

	Returns a list of result dicts (to be collected by the caller).
	If `proxy_pool` is provided, proxies are used with automatic fallback.
	"""
	results: list[dict[str, Any]] = []

	def _request_with_fallback(
		url: str,
		method: str = "GET",
		payload: dict[str, Any] | None = None,
		headers: dict[str, str] | None = None,
	) -> ProbeResult:
		"""Try direct, then proxies, returning first successful result."""
		# 1. 直连
		result = http_json_request_proxied(url, method, payload, headers, args.timeout, proxy=None)
		if result.ok:
			return result
		if not proxy_pool or proxy_pool.size == 0:
			return result
		# 2. 轮转代理
		tried: set[str] = set()
		for _ in range(min(proxy_pool.size, 8)):
			proxy = proxy_pool.next()
			if proxy is None or proxy in tried:
				continue
			tried.add(proxy)
			result = http_json_request_proxied(url, method, payload, headers, args.timeout, proxy=proxy)
			if result.ok:
				return result
			proxy_pool.remove(proxy)
		return result

	def _download_with_fallback(url: str, destination: Path, headers: dict[str, str]) -> ProbeResult:
		"""Download with proxy fallback."""
		result = download_binary_proxied(url, destination, headers, args.timeout, proxy=None)
		if result.ok or not proxy_pool or proxy_pool.size == 0:
			return result
		tried: set[str] = set()
		for _ in range(min(proxy_pool.size, 5)):
			proxy = proxy_pool.next()
			if proxy is None or proxy in tried:
				continue
			tried.add(proxy)
			result = download_binary_proxied(url, destination, headers, args.timeout, proxy=proxy)
			if result.ok:
				return result
			proxy_pool.remove(proxy)
		return result

	# ---- Detail ----
	detail_url = f"{BASE_URL}{DETAIL_PATH.format(application_number=application_number)}"
	detail_result = _request_with_fallback(url=detail_url, method="GET", headers=base_headers)
	print(f"[{application_number}] 详情 {detail_result.status} {'OK' if detail_result.ok else 'FAIL'}")
	results.append(detail_result.__dict__)

	# ---- Documents ----
	documents_result: ProbeResult = ProbeResult(name="GET", url="", ok=False, status=None, reason="skipped")
	if detail_result.ok:
		documents_url = f"{BASE_URL}{DOCUMENTS_PATH.format(application_number=application_number)}"
		documents_result = _request_with_fallback(url=documents_url, method="GET", headers=base_headers)
		print(f"[{application_number}] 文档列表 {documents_result.status} {'OK' if documents_result.ok else 'FAIL'}")
		results.append(documents_result.__dict__)

	# ---- Downloads ----
	if args.download and documents_result.ok:
		download_dir = Path(args.download_dir) / application_number
		selected_mimes = {item.upper() for item in args.download_mime}
		download_items = collect_downloads(documents_result.payload)
		if selected_mimes:
			download_items = [
				(doc, opt) for doc, opt in download_items
				if str(opt.get("mimeTypeIdentifier") or "").upper() in selected_mimes
			]
		if args.max_downloads > 0:
			download_items = download_items[: args.max_downloads]
		if not download_items:
			print(f"[{application_number}] 无匹配下载项")
		else:
			for index, (document, option) in enumerate(download_items, start=1):
				download_url = str(option.get("downloadUrl"))
				file_name = build_download_filename(document, option, index)
				destination = download_dir / file_name
				dl_result = _download_with_fallback(download_url, destination, base_headers)
				print(f"[{application_number}] 下载 {index}/{len(download_items)} {'OK' if dl_result.ok else 'FAIL'} {file_name}")
				results.append(dl_result.__dict__)

	return results


# ---- Thread-safe result collector ----
_results_lock = threading.Lock()
_all_results: list[dict[str, Any]] = []


def _thread_worker(
	app_num: str,
	idx: int,
	total: int,
	base_headers: dict[str, str],
	args: argparse.Namespace,
	proxy_pool: "ProxyPool | None",
) -> int:
	"""Worker function executed by ThreadPoolExecutor."""
	print(f"  [{idx}/{total}] 开始处理 {app_num}")
	try:
		batch = process_one_application(app_num, base_headers, args, proxy_pool)
		with _results_lock:
			_all_results.extend(batch)
		print(f"  [{idx}/{total}] 完成 {app_num}（{len(batch)} 条结果）")
		return 0
	except Exception as exc:
		print(f"  [{idx}/{total}] 异常 {app_num}: {exc}")
		return 1


def _load_proxy_list(path: str) -> list[str]:
	"""Load verified proxy list from a text file."""
	text = Path(path).read_text(encoding="utf-8")
	return [line.strip() for line in text.splitlines() if re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d{2,5}$", line.strip())]


def main() -> int:
	args = parse_args()
	cookie = load_cookie(args)
	headers = build_headers(cookie=cookie)

	socket.setdefaulttimeout(args.timeout)

	# ---- Proxy setup ----
	proxy_pool: ProxyPool | None = None
	if args.proxy:
		# 单代理模式：构造最小代理池
		proxy_pool = ProxyPool()
		proxy_pool._proxies = [args.proxy]
		print(f"使用指定代理: {args.proxy}")
	elif args.proxy_file:
		proxies = _load_proxy_list(args.proxy_file)
		if proxies:
			proxy_pool = ProxyPool()
			proxy_pool._proxies = proxies
			print(f"从文件加载 {len(proxies)} 个代理: {args.proxy_file}")
		else:
			print("代理文件无有效条目，将使用直连。")
	elif args.use_free_proxies:
		print("采集免费代理 ...")
		proxy_pool = ProxyPool()
		proxy_pool.fetch(verbose=True)
		if proxy_pool.size == 0:
			print("警告：未找到可用免费代理，将使用直连。")
		else:
			print(f"代理池就绪：{proxy_pool.size} 个可用代理")
	else:
		print("未配置代理，使用直连。")

	# ---- Resolve CPC / Art Unit filters ----
	cpc_codes: list[str] | None = None
	art_units: list[str] | None = None

	if args.medical_only:
		cpc_codes = MEDICAL_CPC_CODES
		print(f"医药专利模式：CPC 过滤 = {cpc_codes}")

	if args.cpc:
		# 显式 --cpc 覆盖 --medical-only 的默认值，自动补通配符
		cpc_codes = _ensure_wildcard(list(args.cpc))
	if args.art_unit:
		art_units = list(args.art_unit)

	# ---- Search ----
	search_payload = default_search_payload(
		args.query, args.application_number, args.limit,
		cpc_codes=cpc_codes, art_units=art_units,
	)

	print(f"\n正在搜索 USPTO Patent File Wrapper ...")
	print(f"  关键词: {args.query or '(无)'}")
	print(f"  申请号: {args.application_number or '(无)'}")
	print(f"  CPC 过滤: {cpc_codes or '(无)'}")
	print(f"  Art Unit 过滤: {art_units or '(无)'}")
	print(f"  返回条数: {args.limit}")
	print(f"  请求 URL: {BASE_URL}{SEARCH_PATH}")

	# ---- Search (直连优先，代理回退) ----
	search_result = http_json_request_proxied(
		url=f"{BASE_URL}{SEARCH_PATH}",
		method="POST",
		payload=search_payload,
		headers=headers,
		timeout=args.timeout,
		proxy=None,  # 搜索阶段先直连
	)
	if not search_result.ok and proxy_pool and proxy_pool.size > 0:
		print("  直连搜索失败，尝试代理 ...")
		tried: set[str] = set()
		for _ in range(min(proxy_pool.size, 5)):
			proxy = proxy_pool.next()
			if proxy is None or proxy in tried:
				continue
			tried.add(proxy)
			search_result = http_json_request_proxied(
				url=f"{BASE_URL}{SEARCH_PATH}", method="POST", payload=search_payload,
				headers=headers, timeout=args.timeout, proxy=proxy,
			)
			if search_result.ok:
				break
			proxy_pool.remove(proxy)
	print("--- Search 结果 ---")
	print_result(search_result)
	_all_results.append(search_result.__dict__)

	# Determine which application numbers to process.
	if args.application_number:
		application_numbers = [args.application_number]
	else:
		all_numbers = extract_application_numbers(search_result.payload)
		if args.max_results > 0:
			application_numbers = all_numbers[: args.max_results]
		else:
			application_numbers = all_numbers

	if not application_numbers:
		print("\nNo application number available for detail/documents probe.")
	else:
		total = len(application_numbers)
		workers = max(1, min(args.concurrency, total))
		print(f"\n开始并发处理 {total} 个申请号（{workers} 线程）...")

		with ThreadPoolExecutor(max_workers=workers) as executor:
			futures = {
				executor.submit(_thread_worker, app_num, idx, total, headers, args, proxy_pool): app_num
				for idx, app_num in enumerate(application_numbers, start=1)
			}
			for future in as_completed(futures):
				app_num = futures[future]
				try:
					future.result()
				except Exception as exc:
					print(f"  Worker 崩溃 ({app_num}): {exc}")

		if proxy_pool:
			stats = proxy_pool.stats()
			print(f"\n代理统计: 池剩余 {stats['size']} / 采集 {stats['fetched']} / 验证通过 {stats['valid']}")

	if args.save_json:
		output_path = Path(args.save_json)
		output_path.write_text(json.dumps(_all_results, ensure_ascii=False, indent=2), encoding="utf-8")
		print(f"\nSaved results to {output_path}")

	all_ok = all(item.get("ok", True) for item in _all_results if isinstance(item, dict))
	return 0 if all_ok else 1


if __name__ == "__main__":
	sys.exit(main())
