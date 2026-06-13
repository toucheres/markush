"""Batch USPTO patent crawler — reads keywords from 检索关键词.md and crawls all.

Usage:
    python scripts/forus/batch_keywords.py [--dry-run] [--concurrency 30] [--limit 50]

Features:
    - Auto-extract all unique keywords from 检索关键词.md
    - 30 concurrent workers (configurable)
    - Each keyword: search USPTO → detail → download ALL files
    - Per-keyword JSON manifest
    - Aggregate summary at the end
"""

from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent  # c:\work\vscoderope\markush
KEYWORDS_MD = ROOT / "检索关键词.md"
GETFILES_PY = Path(__file__).resolve().parent / "getfiles.py"
PYTHON = sys.executable
RUNS_DIR = ROOT / "runs" / "batch_keywords"

# ---------------------------------------------------------------------------
#  force-flush print
# ---------------------------------------------------------------------------
_print = print


def print(*args: Any, **kwargs: Any) -> None:  # type: ignore[no-redef]
	_print(*args, **kwargs)
	sys.stdout.flush()


# ============================================================================
#  Keyword extraction from 检索关键词.md
# ============================================================================

# 常见停用词 / 太短的缩写 — 不适合作为 USPTO 搜索词
STOP_KEYWORDS: set[str] = {
	"", "SE", "HRD", "CaN", "GSK656", "ZBG",
	"mAb", "ADC", "TCE", "GPCR", "TMB",
	"NSCLC", "irAEs", "ALL", "CLL", "TKI",
	"MSI-H", "dMMR", "AML", "ITD", "TKD",
}

# 纯英文停用词（词本身无专利特异性）
ENGLISH_STOP_WORDS: set[str] = {
	"patent", "patents", "inhibitor", "inhibitors", "therapy", "compound",
	"derivative", "analog", "analogue", "agonist", "antagonist", "antibody",
	"protein", "receptor", "enzyme", "pathway", "biosynthesis", "synthesis",
	"response", "regulation", "expression", "signaling", "membrane", "transport",
	"complex", "subunit", "domain", "family", "target", "selectivity",
	"covalent", "non-covalent", "degradation", "trapping", "integration",
	"internal", "tandem", "duplication", "insertion", "kinase", "domain",
	"pocket", "allosteric", "synthetic", "lethality", "epigenetic",
	"lipidation", "integrity", "wall", "cell",
}

# 已在这些词里的不再单独提取缩写
KNOWN_COMPOUND_ABBREV: set[str] = {
	"T-DXd", "DS-8201", "T-DM1", "RC48", "AMG-510",
	"BTZ043", "PBTZ169", "OPC-167832", "SQ109", "NITD-349",
	"Q203", "TB47", "SPR719", "SPR720", "BRD-8000",
	"FTR1335", "F901318", "APX001", "MGX", "SG",
	"Dato-DXd", "SKB264", "CMX410", "BAM15",
}


def _strip_prefixes(text: str) -> str:
	"""Strip common non-keyword prefixes from a line or cell."""
	# "关键词：" "关键词:" "关键词"
	text = re.sub(r'^关键词[：:]\s*', '', text)
	# "核心检索关键词：" etc
	text = re.sub(r'^核心检索关键词[：:]\s*', '', text)
	# "辅助检索：" etc
	text = re.sub(r'^辅助检索[：:]\s*', '', text)
	# Numbered headers: "1. " "20. "
	text = re.sub(r'^\d+\.\s*', '', text)
	return text.strip()


def _is_pure_chinese(text: str) -> bool:
	"""True if text has no ASCII letters — useless for USPTO English search."""
	return not bool(re.search(r'[a-zA-Z]', text))


def _extract_parenthesized(text: str) -> list[str]:
	"""Extract English content from within Chinese/Eastern parentheses.

	'免疫检查点（Immune Checkpoint）' → ['Immune Checkpoint']
	'TROP-2（滋养层细胞表面抗原2）' → []  (inner is Chinese, skip)
	"""
	extra: list[str] = []
	# Fullwidth （...）
	for m in re.finditer(r'（([^）]*)）', text):
		inner = m.group(1).strip()
		# Only keep if inner contains English letters
		if re.search(r'[a-zA-Z]{2,}', inner):
			# Further split by / or , inside parens: "Sacituzumab Govitecan, SG / Trodelvy"
			for part in re.split(r'\s*[,/]\s*', inner):
				part = part.strip()
				if len(part) >= 2 and re.search(r'[a-zA-Z]', part):
					extra.append(part)
	# Halfwidth (...)
	for m in re.finditer(r'\(([^)]+)\)', text):
		inner = m.group(1).strip()
		if re.search(r'[a-zA-Z]{2,}', inner) and len(inner) >= 3:
			for part in re.split(r'\s*[,/]\s*', inner):
				part = part.strip()
				if len(part) >= 2 and re.search(r'[a-zA-Z]', part):
					extra.append(part)
	return extra


def _clean_word(w: str) -> str:
	"""Strip punctuation, prefixes and return meaningful word."""
	w = _strip_prefixes(w)
	w = w.strip().strip("'\".。,，;；:：!！?？()（）[]【】{}《》<>/\\|")
	w = re.sub(r"\s+", " ", w)
	return w


def _is_good_keyword(w: str) -> bool:
	"""Filter out noise and generic terms."""
	if len(w) < 3:
		return False
	if len(w) <= 3 and w.upper() == w:
		return False
	if w.lower() in ENGLISH_STOP_WORDS:
		return False
	if w in STOP_KEYWORDS:
		return False
	if re.match(r"^[A-Z]{2,3}$", w):
		return False
	# Pure Chinese with no Latin letters — can't match USPTO, but keep short ones
	# (drug names like 泽布替尼 might appear in English patents)
	if _is_pure_chinese(w) and len(w) > 15:
		return False
	if re.match(r"^\d", w) and len(w) <= 10:
		return True
	if w.upper() in KNOWN_COMPOUND_ABBREV:
		return True
	return True


def _split_cell(cell: str) -> list[str]:
	"""Split a table cell by common Chinese/English delimiters."""
	# 先预处理前缀
	cell = _strip_prefixes(cell)
	parts: list[str] = []
	for chunk in re.split(r" {2,}", cell):
		for sub in re.split(r"[；;,;、，\n]", chunk):
			sub = sub.strip().strip("|").strip()
			# 去掉末尾不完整的括号
			sub = re.sub(r"\([^)]*$", "", sub).strip()
			# 去掉不成对的方括号
			sub = re.sub(r"\[[^\]]*$", "", sub).strip()
			# 去掉不成对的全角括号
			sub = re.sub(r"（[^）]*$", "", sub).strip()
			if sub and len(sub) >= 3:
				parts.append(sub)
			# 从括号中提取英文内容：免疫检查点（Immune Checkpoint）→ Immune Checkpoint
			for extra in _extract_parenthesized(sub):
				if extra and len(extra) >= 2:
					parts.append(extra)
	return parts


def extract_keywords_from_md(md_path: Path) -> list[str]:
	"""Parse 检索关键词.md and return deduplicated, filtered keyword list."""
	text = md_path.read_text(encoding="utf-8", errors="replace")
	raw: list[str] = []

	# ---- 逐行智能解析 ----
	for line in text.splitlines():
		line = line.strip()
		if not line:
			continue
		if line.startswith("#"):
			continue
		if re.match(r"^\|[-:\s|]+\|$", line):  # 纯分隔行
			continue
		if line.startswith("来源"):
			continue
		# 标题行（文档元信息）直接跳过
		if re.match(r"^标题[：:]", line):
			continue

		# Markdown 表格行: 按 | 拆分单元格
		if line.startswith("|") and line.endswith("|"):
			cells = [c.strip() for c in line.split("|")[1:-1]]
			for cell in cells:
				if not cell or set(cell) <= {"-", ":", " ", "|"}:
					continue
				if "---" in cell:
					continue
				# 跳过表头
				if cell in {"靶点名称", "核心检索关键词", "辅助检索", "靶点", "提示词"}:
					continue
				for kw in _split_cell(cell):
					raw.append(kw)
			continue

		# 非表格行 — 先检查是否是纯中文章节标题 (无用)
		if re.match(r"^\d+\.\s*[^a-zA-Z]*$", line):
			# 整行是 "1. 羊毛甾醇14α-脱甲基酶" 等形式，没有英文 → 跳过
			# 但 "20. TROP-2" 有英文 → 保留
			continue

		for kw in _split_cell(line):
			raw.append(kw)

	# ---- 去重并过滤 ----
	seen: OrderedDict[str, None] = OrderedDict()
	for kw in raw:
		kw = _clean_word(kw)
		if not kw:
			continue
		if not _is_good_keyword(kw):
			continue
		key = kw.lower()
		if key not in seen:
			seen[key] = None

	# 按首次出现顺序输出
	result: list[str] = []
	for kw in raw:
		kw = _clean_word(kw)
		if not kw:
			continue
		key = kw.lower()
		if key in seen:
			result.append(kw)
			del seen[key]

	print(f"从 {md_path.name} 提取到 {len(result)} 个去重关键词")
	return result


# ============================================================================
#  Batch runner
# ============================================================================

_results_lock = threading.Lock()
_batch_summary: list[dict[str, Any]] = []

# ---- 内联代理采集（不依赖 getfiles.py 的 ProxyPool，避免 print override 冲突） ----
import urllib.request as _urllib_request


def _validate_proxy_shared(proxy: str) -> bool:
	"""Test whether a proxy can complete an HTTPS request."""
	proxy_url = f"http://{proxy}"
	proxy_handler = _urllib_request.ProxyHandler({"https": proxy_url, "http": proxy_url})
	opener = _urllib_request.build_opener(proxy_handler)
	req = _urllib_request.Request("https://data.uspto.gov/assets/data/metadata.json", headers={"User-Agent": "curl/8.0"})
	try:
		with opener.open(req, timeout=5) as resp:
			return resp.status == 200
	except Exception:
		return False


def _run_one_keyword(
	keyword: str,
	idx: int,
	total: int,
	args: argparse.Namespace,
	shared_proxy_file: str = "",
) -> dict[str, Any]:
	"""Execute getfiles.py for one keyword via subprocess."""
	label = keyword.replace(" ", "_").replace("/", "_")[:60]
	out_dir = RUNS_DIR / label
	manifest_path = out_dir / "manifest.json"

	# 如果已经爬过，跳过
	if manifest_path.exists() and not args.force:
		try:
			existing = json.loads(manifest_path.read_text(encoding="utf-8"))
		except Exception:
			existing = {}
		print(f"  [{idx}/{total}] ⏭ 跳过 (已有结果): {keyword}")
		return {"keyword": keyword, "status": "skipped", "existing": existing}

	cmd = [
		PYTHON, str(GETFILES_PY),
		"--query", keyword,
		"--limit", str(args.limit),
		"--max-results", str(args.max_results),
		"--download",
		"--download-dir", str(out_dir / "downloads"),
		"--save-json", str(manifest_path),
		"--timeout", str(args.timeout),
		"--concurrency", "1",  # 每个关键词内部不并发，外层已并发
	]
	# 医药专利过滤
	if args.medical_only:
		cmd += ["--medical-only"]
	for cpc_code in (args.cpc or []):
		cmd += ["--cpc", cpc_code]
	if args.cookie:
		cmd += ["--cookie", args.cookie]
	if args.cookie_file:
		cmd += ["--cookie-file", args.cookie_file]
	if args.proxy:
		cmd += ["--proxy", args.proxy]
	if args.proxy_file:
		cmd += ["--proxy-file", args.proxy_file]
	# 使用共享代理文件（由 main 一次性采集），避免每个子进程独立采集代理
	if shared_proxy_file:
		cmd += ["--proxy-file", shared_proxy_file]
	elif args.use_free_proxies:
		cmd += ["--use-free-proxies"]

	print(f"  [{idx}/{total}] ▶ {keyword}")
	t0 = time.time()
	out_dir.mkdir(parents=True, exist_ok=True)
	log_path = out_dir / "getfiles.log"

	try:
		with open(log_path, "w", encoding="utf-8") as log_fh:
			result = subprocess.run(
				cmd,
				stdout=log_fh,
				stderr=subprocess.STDOUT,
				text=True,
				timeout=args.keyword_timeout,
				cwd=str(ROOT),
			)
		elapsed = time.time() - t0
		ok = result.returncode == 0
		if ok:
			print(f"  [{idx}/{total}] ✓ {keyword} ({elapsed:.0f}s)")
		else:
			print(f"  [{idx}/{total}] ✗ {keyword} (exit={result.returncode}, {elapsed:.0f}s, log={log_path})")
		summary: dict[str, Any] = {
			"keyword": keyword,
			"status": "ok" if ok else "fail",
			"elapsed_s": round(elapsed, 1),
			"exit_code": result.returncode,
			"manifest": str(manifest_path),
			"log": str(log_path),
		}
	except subprocess.TimeoutExpired:
		elapsed = time.time() - t0
		print(f"  [{idx}/{total}] ⏱ 超时 {keyword} ({elapsed:.0f}s)")
		summary = {
			"keyword": keyword,
			"status": "timeout",
			"elapsed_s": round(elapsed, 1),
			"exit_code": None,
			"manifest": str(manifest_path),
		}
	except Exception as exc:
		elapsed = time.time() - t0
		print(f"  [{idx}/{total}] ✗ 异常 {keyword}: {exc}")
		summary = {
			"keyword": keyword,
			"status": "error",
			"elapsed_s": round(elapsed, 1),
			"error": str(exc),
		}

	with _results_lock:
		_batch_summary.append(summary)
	return summary


def _print_final_summary(keywords: list[str]) -> None:
	total_kw = len(keywords)
	ok = sum(1 for s in _batch_summary if s["status"] == "ok")
	fail = sum(1 for s in _batch_summary if s["status"] == "fail")
	timeout = sum(1 for s in _batch_summary if s["status"] == "timeout")
	error = sum(1 for s in _batch_summary if s["status"] == "error")
	skipped = sum(1 for s in _batch_summary if s["status"] == "skipped")

	print()
	print("=" * 60)
	print("  批量爬取完成")
	print("=" * 60)
	print(f"  关键词总数: {total_kw}")
	print(f"  ✓ 成功: {ok}")
	print(f"  ✗ 失败: {fail}")
	print(f"  ⏱ 超时: {timeout}")
	print(f"  ⚠ 异常: {error}")
	print(f"  ⏭ 跳过: {skipped}")
	print(f"  输出目录: {RUNS_DIR}")

	# 保存汇总
	summary_path = RUNS_DIR / "_batch_summary.json"
	summary_data: dict[str, Any] = {
		"total_keywords": total_kw,
		"ok": ok,
		"fail": fail,
		"timeout": timeout,
		"error": error,
		"skipped": skipped,
		"keywords": keywords,
		"results": sorted(_batch_summary, key=lambda x: x.get("keyword", "")),
	}
	summary_path.parent.mkdir(parents=True, exist_ok=True)
	summary_path.write_text(json.dumps(summary_data, ensure_ascii=False, indent=2), encoding="utf-8")
	print(f"  汇总已保存: {summary_path}")


def main() -> int:
	parser = argparse.ArgumentParser(description="Batch USPTO patent crawler from 检索关键词.md")
	parser.add_argument("--keywords-file", default=str(KEYWORDS_MD), help="Path to keywords markdown file")
	parser.add_argument("--concurrency", "-c", type=int, default=30, help="Number of concurrent keywords (default 30)")
	parser.add_argument("--limit", type=int, default=20, help="Search results per keyword (default 20)")
	parser.add_argument("--max-results", type=int, default=3, help="Max patents to process per keyword (default 3, 0=all)")
	parser.add_argument("--timeout", type=int, default=60, help="HTTP timeout per request (default 60)")
	parser.add_argument("--keyword-timeout", type=int, default=1200, help="Timeout per keyword subprocess in seconds (default 1200 = 20min)")
	parser.add_argument("--dry-run", action="store_true", help="Only print keywords without crawling")
	parser.add_argument("--force", action="store_true", help="Re-crawl even if manifest exists")
	parser.add_argument("--cookie", default="", help="Raw Cookie header value")
	parser.add_argument("--cookie-file", help="File with Cookie header value")
	parser.add_argument("--proxy", default="", help="Single proxy ip:port")
	parser.add_argument("--proxy-file", help="File with proxies")
	parser.add_argument("--use-free-proxies", action="store_true", help="Use free proxy pool")
	parser.add_argument("--keywords", default="", help="Comma-separated manual keyword list (overrides file)")
	parser.add_argument("--medical-only", action="store_true", help="Limit to medical/pharma patents (11 CPC wildcards)")
	parser.add_argument("--cpc", action="append", default=[],
		help="CPC classification filter (repeatable). Auto-appends * wildcard. e.g. --cpc A61K --cpc C07D")
	args = parser.parse_args()

	# ---- Resolve keywords ----
	if args.keywords.strip():
		keywords = sorted({_clean_word(k.strip()) for k in args.keywords.split(",") if k.strip()})
		print(f"使用手动指定的 {len(keywords)} 个关键词")
	else:
		md_path = Path(args.keywords_file)
		if not md_path.exists():
			print(f"关键词文件不存在: {md_path}", file=sys.stderr)
			return 2
		keywords = extract_keywords_from_md(md_path)

	if not keywords:
		print("未找到任何关键词，退出。", file=sys.stderr)
		return 2

	# 预览前 30 个
	print("\n关键词预览 (前 30):")
	for i, kw in enumerate(keywords[:30], 1):
		print(f"  {i:3d}. {kw}")
	if len(keywords) > 30:
		print(f"  ... 共 {len(keywords)} 个")

	if args.dry_run:
		print(f"\n干跑模式 — 共 {len(keywords)} 个关键词，不执行爬取。")
		return 0

	# ---- Batch run ----
	RUNS_DIR.mkdir(parents=True, exist_ok=True)
	total = len(keywords)
	workers = max(1, min(args.concurrency, total))

	# ---- 一次性采集共享代理（避免每个子进程独立采集） ----
	shared_proxy_file = ""
	if args.use_free_proxies and not args.proxy and not args.proxy_file:
		shared_proxy_file = str(RUNS_DIR / "_shared_proxies.txt")
		if Path(shared_proxy_file).exists():
			print(f"复用已有共享代理文件: {shared_proxy_file}")
		else:
			print("一次性采集免费代理（所有关键词共享）...")
			raw: list[str] = []
			for src in [
				"https://raw.githubusercontent.com/TheSpeedX/SOCKS-List/master/http.txt",
				"https://api.proxyscrape.com/v2/?request=getproxies&protocol=http&timeout=10000&country=all",
			]:
				print(f"  [proxy] 从 {src[:60]} 拉取 ...")
				try:
					req_proxy = _urllib_request.Request(src, headers={"User-Agent": "curl/8.0"})
					with _urllib_request.urlopen(req_proxy, timeout=12) as resp:
						text = resp.read().decode("utf-8", errors="replace")
				except Exception:
					text = ""
				parsed = [l.strip() for l in text.splitlines() if re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d{2,5}$", l.strip())]
				raw.extend(parsed)
				print(f"         获取 {len(parsed)} 条")
			seen_local: set[str] = set()
			unique_local: list[str] = []
			for p in raw:
				if p not in seen_local:
					seen_local.add(p)
					unique_local.append(p)
			if len(unique_local) > 200:
				unique_local = random.sample(unique_local, 200)
			print(f"  [proxy] 抽样 {len(unique_local)} 条，开始验证（超时 5s, 30 并发）...")
			proxies_ok: list[str] = []
			plock = threading.Lock()
			pdone = threading.Event()
			with ThreadPoolExecutor(max_workers=30) as pexec:
				pfutures = {pexec.submit(_validate_proxy_shared, p): p for p in unique_local}
				for pf in as_completed(pfutures):
					if pdone.is_set():
						pf.cancel()
						continue
					p = pfutures[pf]
					try:
						if pf.result():
							with plock:
								proxies_ok.append(p)
								if len(proxies_ok) >= 30:
									pdone.set()
					except Exception:
						pass
				for pf in pfutures:
					pf.cancel()
			if proxies_ok:
				Path(shared_proxy_file).write_text("\n".join(proxies_ok), encoding="utf-8")
				print(f"  共享代理就绪: {len(proxies_ok)} 个 >> {shared_proxy_file}")
			else:
				print("  警告：未找到可用免费代理，将使用直连。")
				shared_proxy_file = ""
	print(f"\n开始批量爬取: {total} 个关键词, {workers} 并发")
	print(f"  搜索条数/关键词: {args.limit}")
	print(f"  处理专利数/关键词: {'全部' if args.max_results == 0 else args.max_results}")
	print(f"  医药专利过滤: {'是 (A61K*/C07D*等11项)' if args.medical_only else '否'}")
	print(f"  自定义 CPC: {args.cpc if args.cpc else '(无)'}")
	print(f"  超时/关键词: {args.keyword_timeout}s")
	print(f"  输出根目录: {RUNS_DIR}")
	print()

	t0_total = time.time()
	with ThreadPoolExecutor(max_workers=workers) as executor:
		futures = {
			executor.submit(_run_one_keyword, kw, idx, total, args, shared_proxy_file): kw
			for idx, kw in enumerate(keywords, start=1)
		}
		for future in as_completed(futures):
			kw = futures[future]
			try:
				future.result()
			except Exception as exc:
				print(f"  Worker 崩溃 ({kw}): {exc}")

	total_elapsed = time.time() - t0_total
	print(f"\n总耗时: {total_elapsed:.0f}s ({total_elapsed/60:.1f}min)")

	_print_final_summary(keywords)
	return 0


if __name__ == "__main__":
	sys.exit(main())
