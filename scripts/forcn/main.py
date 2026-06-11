"""Browser-assisted crawler for cpquery.cponline.cnipa.gov.cn.

The site is protected by browser-side anti-bot code that appends a dynamic
query parameter such as ``hHp4Kgam=...`` to API calls.  Plain ``requests`` /
``urllib`` calls can return HTTP 412.  This script therefore supports two
workflows:

1. Inspect the recorded HAR and list API calls.
2. Open a real browser, let the user log in normally, then execute ``fetch``
   inside the logged-in page so the site's own JavaScript/session state is used.

Examples:
	python scripts/forcn/login.py har
	python scripts/forcn/login.py search --application 2010101995057
	python scripts/forcn/login.py replay-har --index 23

Login sessions are cached in ``scripts/forcn/.cpquery-session.json`` by default.
Use ``--no-session-cache`` to force a fresh login.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import base64
import re
import sys
from pathlib import Path
from typing import Any
from urllib import request as urllib_request
from urllib.error import HTTPError, URLError


ROOT = Path(__file__).resolve().parent
HAR_PATH = ROOT / "cpquery.cponline.cnipa.gov.cn.har"
OUT_DIR = ROOT / "out"
SESSION_PATH = ROOT / ".cpquery-session.json"
BASE_URL = "https://cpquery.cponline.cnipa.gov.cn"
INDEX_URL = f"{BASE_URL}/chinesepatent/index"
SSO_URL = (
	"https://sso.cponline.cnipa.gov.cn/oauth/authorize"
	"?response_type=code&scope=openid&client_id=public-inquiry"
	f"&redirect_uri={BASE_URL}"
)
PUBLIC_SEARCH_PATH = "/api/search/undomestic/publicSearch"
FETCH_FILE_PATH = "/api/pcshoss/view/fetch-file"


def safe_filename(value: str, fallback: str = "file") -> str:
	value = re.sub(r"[\\/:*?\"<>|\r\n\t]+", "_", value).strip(" ._")
	return value[:160] or fallback


def load_har(path: Path = HAR_PATH) -> dict[str, Any]:
	return json.loads(path.read_text(encoding="utf-8"))


def load_session(path: Path) -> dict[str, str]:
	if not path.exists():
		return {}
	try:
		data = json.loads(path.read_text(encoding="utf-8"))
	except (OSError, json.JSONDecodeError):
		return {}
	return {key: str(value) for key, value in data.items() if value}


def save_session(path: Path, token: str, user_type: str, user_id: str) -> None:
	if not token:
		return
	path.write_text(
		json.dumps(
			{
				"ACCESS_TOKEN": token,
				"USER_TYPE": user_type,
				"USER_ID": user_id,
			},
			ensure_ascii=False,
			indent=2,
		),
		encoding="utf-8",
	)


def clear_session(path: Path) -> None:
	try:
		path.unlink(missing_ok=True)
	except OSError:
		pass


def header_dict(headers: list[dict[str, str]]) -> dict[str, str]:
	ignored = {
		"accept-encoding",
		"content-length",
		"cookie",
		"host",
		"connection",
		"sec-fetch-dest",
		"sec-fetch-mode",
		"sec-fetch-site",
		"sec-fetch-user",
	}
	return {h["name"]: h["value"] for h in headers if h["name"].lower() not in ignored}


def iter_interesting_entries(har: dict[str, Any]):
	for index, entry in enumerate(har["log"]["entries"]):
		req = entry["request"]
		url = req["url"]
		if any(part in url for part in ("/api/", "/auth/", "/connect/", "sso.cponline")):
			yield index, entry


def print_har_summary(args: argparse.Namespace) -> None:
	har = load_har(Path(args.har))
	for index, entry in iter_interesting_entries(har):
		req = entry["request"]
		resp = entry["response"]
		print(f"\n#{index} {req['method']} {req['url']}")
		print(f"  status: {resp['status']} {resp.get('statusText', '')}")
		post = req.get("postData")
		if post:
			print(f"  body: {post.get('text', '')[:args.body_chars]}")
		headers = {h["name"].lower(): h["value"] for h in req.get("headers", [])}
		for key in ("authorization", "userid", "usertype", "referer", "content-type"):
			if key in headers:
				print(f"  {key}: {headers[key][:160]}")
		text = resp.get("content", {}).get("text") or ""
		if text and args.response:
			print(f"  response: {text[:args.body_chars].replace(chr(10), ' ')}")


def replay_har(args: argparse.Namespace) -> None:
	har = load_har(Path(args.har))
	entries = har["log"]["entries"]
	entry = entries[args.index]
	req = entry["request"]
	data = None
	if req.get("postData") and "text" in req["postData"]:
		data = req["postData"]["text"].encode("utf-8")
	headers = header_dict(req.get("headers", []))
	http_req = urllib_request.Request(req["url"], data=data, method=req["method"], headers=headers)
	try:
		with urllib_request.urlopen(http_req, timeout=args.timeout) as resp:
			body = resp.read().decode("utf-8", "replace")
			print(resp.status, resp.headers.get("content-type"))
			print(body)
	except (HTTPError, URLError) as exc:
		print(f"replay failed: {type(exc).__name__}: {exc}", file=sys.stderr)
		if hasattr(exc, "read"):
			print(exc.read().decode("utf-8", "replace"), file=sys.stderr)
		raise SystemExit(1) from exc


def search_payload(args: argparse.Namespace) -> dict[str, Any]:
	return {
		"zhuanlilx": args.patent_type,
		"page": args.page,
		"size": args.size,
		"zhuanlisqh": args.application,
		"sortDataName": args.sort_data_name,
		"sortType": args.sort_type,
	}


async def crawl_detail_docs(page, args: argparse.Namespace, search_result: dict[str, Any], token: str, user_type: str, user_id: str) -> None:
	data = search_result.get("data") if isinstance(search_result, dict) else None
	if not isinstance(data, dict) or data.get("code") != 200:
		print("搜索结果不是 code=200，跳过详情页审查文件抓取。")
		return
	records = (((data.get("data") or {}).get("records")) or [])
	if not records:
		print("搜索结果为空，跳过详情页审查文件抓取。")
		return

	record = records[0]
	zhuanlisqh = record.get("zhuanlisqh") or args.application
	anjianbh = record.get("anjianbh") or ""
	detail_dir = OUT_DIR / safe_filename(zhuanlisqh)
	files_dir = detail_dir / "files"
	detail_dir.mkdir(parents=True, exist_ok=True)
	files_dir.mkdir(parents=True, exist_ok=True)

	print(f"开始抓取详情树与审查文件：zhuanlisqh={zhuanlisqh}, anjianbh={anjianbh or '-'}")
	crawl_result = await page.evaluate(
		"""async ({zhuanlisqh, anjianbh, token, userType, userId, fetchFilePath}) => {
			const headers = {'Content-Type': 'application/json;charset=UTF-8'};
			if (token) headers.Authorization = `Bearer ${token}`;
			if (userType) headers.userType = userType;
			if (userId) headers.userId = userId;

			async function apiPost(path, payload) {
				const resp = await fetch(path, {
					method: 'POST',
					headers,
					body: JSON.stringify(payload || {}),
					credentials: 'include'
				});
				const text = await resp.text();
				let data;
				try { data = JSON.parse(text); } catch { data = text; }
				return {ok: resp.ok, status: resp.status, url: resp.url, data};
			}

			function buildFileUrl(item, ext, ds, wenjiandm) {
				if (!item) return '';
				const params = new URLSearchParams();
				params.set('osslujing', item.osslujing || '');
				params.set('wenjianhzm', ext || '');
				params.set('timestamp', item.timestamp || '');
				params.set('sign', item.sign || '');
				params.set('isDN', item.isDN === undefined || item.isDN === null ? '' : String(item.isDN));
				params.set('ds', ds || '');
				params.set('wenjiandm', wenjiandm || '');
				return `${fetchFilePath}?${params.toString()}`;
			}

			function collectFilesFromDetail(nodePath, node, detail, files) {
				if (!detail || typeof detail !== 'object') return;
				const fileInfos = detail.fileInfos;
				if (fileInfos && Array.isArray(fileInfos.ossLujingList)) {
					const ext = fileInfos.wenjianhzm || 'bin';
					fileInfos.ossLujingList.forEach((item, index) => {
						files.push({
							kind: 'fileInfos',
							nodeId: node.nodeId,
							nodeName: node.name || node.label || node.nodeId,
							path: nodePath,
							index,
							ext,
							wenjiandm: fileInfos.wenjiandm || '',
							ds: fileInfos.ds || '',
							url: buildFileUrl(item, ext, fileInfos.ds, fileInfos.wenjiandm),
							meta: item
						});
					});
				}

				['listSvTzsFj', 'listFswjTzsFj', 'listWxwjTzsFj'].forEach(key => {
					const list = detail[key];
					if (Array.isArray(list)) {
						list.forEach((item, index) => files.push({
							kind: key,
							nodeId: node.nodeId,
							nodeName: node.name || node.label || node.nodeId,
							path: nodePath,
							index,
							ext: 'attachment',
							url: '',
							meta: item
						}));
					}
				});
			}

			async function fetchSignedFileInfos(node, payload) {
				const add = node.additionalData || {};
				if (!add.rid) return null;
				const filePayload = {
					zhuanlisqh: payload.zhuanlisqh || zhuanlisqh,
					rid: add.rid,
					ds: add.ds || payload.ds || '',
					wenjiandm: add.wenjiandm || payload.wenjiandm || ''
				};
				const resp = await apiPost('/api/view/gn/fetch-file-infos', filePayload);
				return {payload: filePayload, response: resp};
			}

			function leafPayload(node) {
				const url = node.url || '';
				const payload = {};
				if (['/api/view/gn/sqxx', '/api/view/gn/fyxx', '/api/view/gn/fwxx', '/api/view/gn/gbggxx', '/api/view/gn/kfxksmxx'].includes(url)) {
					payload.zhuanlisqh = zhuanlisqh;
				}
				if (url === '/api/view/gn/zlqzyxx') {
					payload.zhuanlisqh = zhuanlisqh;
					payload.zhiyadjh = node.nodeId;
				}
				if (url === '/api/view/gn/ssxksmxx') {
					payload.zhuanlisqh = zhuanlisqh;
					payload.shishixkbah = node.nodeId;
				}
				if (url === '/api/view/gn/scjd/tzsInfo') {
					payload.zhuanlisqh = zhuanlisqh;
					payload.nodeId = node.nodeId;
					payload.anjianbh = anjianbh;
				}
				if (url === '/api/view/gn/ksggxx') {
					payload.zhuanlisqh = zhuanlisqh;
					payload.anjianbh = node.nodeId;
				}
				const add = node.additionalData || {};
				if (Object.keys(add).length > 0) {
					if (add.rid) payload.rid = add.rid;
					payload.jianshuobgid = add.shoucijsbg || add.buchongjsbg || '';
				}
				return payload;
			}

			function childPayload(node) {
				const url = node.url || '';
				const payload = {zhuanlisqh, nodeId: node.nodeId, anjianbh};
				if (url === '/api/view/gn/scxx/fswj/ajbh' || url === '/api/view/gn/scxx/wxwj/ajbh') {
					payload.parentNodeId = node.parentNodeId;
				} else if (url === '/api/view/gn/scxx' || url === '/api/view/gn/scxx/wxwj') {
					payload.anjianbh = anjianbh;
				} else if ([
					'/api/view/gn/scxx/wxwj/ajbh/sqwj',
					'/api/view/gn/scxx/wxwj/ajbh/zjwj',
					'/api/view/gn/scxx/wxwj/ajbh/tzs',
					'/api/view/gn/scxx/fswj/ajbh/sqwj',
					'/api/view/gn/scxx/fswj/ajbh/zjwj',
					'/api/view/gn/scxx/fswj/ajbh/tzs'
				].includes(url)) {
					payload.anjianbh = node.parentNodeId;
				}
				return payload;
			}

			const rootResp = await apiPost('/api/view/gn/obtain-init-treenodes', {zhuanlisqh, anjianbh});
			const details = [];
			const files = [];
			const errors = [];
			const treeResponses = [];

			async function visit(node, names, depth) {
				const nodePath = [...names, node.name || node.label || node.nodeId].filter(Boolean).join(' / ');
				if (depth > 12) return;
				// Handle leaf nodes that have additionalData (rid) but no url – e.g. 申请文件 / 中间文件 children
				if (node.isLeaf && !node.url) {
					const add = node.additionalData || {};
					let fileInfo = null;
					if (add.rid) {
						fileInfo = await fetchSignedFileInfos(node, {zhuanlisqh});
					}
					const item = {path: nodePath, node, payload: {rid: add.rid || ''}, response: null, fileInfo};
					details.push(item);
					if (fileInfo && fileInfo.response && fileInfo.response.data && fileInfo.response.data.code === 200 && fileInfo.response.data.data) {
						const detailData = {fileInfos: fileInfo.response.data.data};
						collectFilesFromDetail(nodePath, node, detailData, files);
					} else {
						errors.push({path: nodePath, nodeId: node.nodeId, url: '(fetch-file-infos)', status: fileInfo ? fileInfo.response.status : -1, data: fileInfo ? fileInfo.response.data : null});
					}
					return;
				}
				if (!node.url) {
					if (Array.isArray(node.children)) {
						for (const child of node.children) await visit(child, [...names, node.name || node.label || node.nodeId], depth + 1);
					}
					return;
				}
				if (node.isLeaf) {
					const payload = leafPayload(node);
					let resp = await apiPost(node.url, payload);
					if ((!resp.data || resp.data.code !== 200 || !resp.data.data) && !payload.zhuanlisqh) {
						resp = await apiPost(node.url, {...payload, zhuanlisqh});
					}
					let fileInfo = null;
					if (node.additionalData && Object.keys(node.additionalData).length > 0) {
						fileInfo = await fetchSignedFileInfos(node, {...payload, zhuanlisqh});
					}
					const item = {path: nodePath, node, payload, response: resp, fileInfo};
					details.push(item);
					if (resp.data && resp.data.code === 200) {
						const detailData = resp.data.data || {};
						if (fileInfo && fileInfo.response && fileInfo.response.data && fileInfo.response.data.code === 200 && fileInfo.response.data.data) {
							detailData.fileInfos = fileInfo.response.data.data;
						}
						collectFilesFromDetail(nodePath, node, detailData, files);
					} else {
						errors.push({path: nodePath, nodeId: node.nodeId, url: node.url, status: resp.status, data: resp.data});
					}
					return;
				}

				const resp = await apiPost(node.url, childPayload(node));
				treeResponses.push({path: nodePath, node, payload: childPayload(node), response: resp});
				if (!resp.data || resp.data.code !== 200 || !Array.isArray(resp.data.data)) {
					errors.push({path: nodePath, nodeId: node.nodeId, url: node.url, status: resp.status, data: resp.data});
					return;
				}
				for (const child of resp.data.data) await visit(child, [...names, node.name || node.label || node.nodeId], depth + 1);
			}

			const roots = rootResp.data && rootResp.data.data ? rootResp.data.data : [];
			for (const node of roots) await visit(node, [], 0);
			return {zhuanlisqh, anjianbh, root: rootResp, treeResponses, details, files, errors};
		}""",
		{"zhuanlisqh": zhuanlisqh, "anjianbh": anjianbh, "token": token, "userType": user_type, "userId": user_id, "fetchFilePath": FETCH_FILE_PATH},
	)

	manifest_path = detail_dir / "detail-docs.json"
	manifest_path.write_text(json.dumps(crawl_result, ensure_ascii=False, indent=2), encoding="utf-8")
	print(f"详情数据已保存：{manifest_path}")
	print(f"发现详情节点 {len(crawl_result.get('details', []))} 个，文件线索 {len(crawl_result.get('files', []))} 个，错误 {len(crawl_result.get('errors', []))} 个。")

	if getattr(args, "no_download_files", False):
		return

	downloaded = []
	for index, item in enumerate(crawl_result.get("files", []), start=1):
		url = item.get("url")
		if not url:
			downloaded.append({"index": index, "status": "metadata-only", "item": item})
			continue
		ext = safe_filename(str(item.get("ext") or "bin"), "bin").lower().lstrip(".")
		if ext == "attachment":
			ext = "bin"
		base = safe_filename(f"{index:03d}_{item.get('path', '')}_{item.get('wenjiandm', '')}", f"file_{index:03d}")
		file_path = files_dir / f"{base}.{ext}"
		try:
			blob = await page.evaluate(
				"""async ({url, token, userType, userId}) => {
					const headers = {};
					if (token) headers.Authorization = `Bearer ${token}`;
					if (userType) headers.userType = userType;
					if (userId) headers.userId = userId;
					const resp = await fetch(url, {headers, credentials: 'include'});
					const buffer = await resp.arrayBuffer();
					let binary = '';
					const bytes = new Uint8Array(buffer);
					for (let i = 0; i < bytes.byteLength; i++) binary += String.fromCharCode(bytes[i]);
					return {ok: resp.ok, status: resp.status, contentType: resp.headers.get('content-type') || '', base64: btoa(binary)};
				}""",
				{"url": url, "token": token, "userType": user_type, "userId": user_id},
			)
			if blob.get("ok"):
				file_path.write_bytes(base64.b64decode(blob.get("base64") or ""))
				downloaded.append({"index": index, "status": "ok", "path": str(file_path), "contentType": blob.get("contentType"), "item": item})
				print(f"下载 {index}: {file_path}")
			else:
				downloaded.append({"index": index, "status": "failed", "httpStatus": blob.get("status"), "contentType": blob.get("contentType"), "item": item})
		except Exception as exc:
			downloaded.append({"index": index, "status": "error", "error": str(exc), "item": item})

	(download_manifest := detail_dir / "download-manifest.json").write_text(json.dumps(downloaded, ensure_ascii=False, indent=2), encoding="utf-8")
	print(f"下载清单已保存：{download_manifest}")


async def run_browser_search(args: argparse.Namespace) -> None:
	try:
		from playwright.async_api import Error as PlaywrightError
		from playwright.async_api import TimeoutError as PlaywrightTimeoutError
		from playwright.async_api import async_playwright
	except ImportError as exc:
		print("缺少 playwright。请先安装：pip install playwright，然后运行：python -m playwright install chromium", file=sys.stderr)
		raise SystemExit(2) from exc

	async def wait_until_page_stable(page, timeout: int = 15_000) -> None:
		try:
			await page.wait_for_load_state("domcontentloaded", timeout=timeout)
		except PlaywrightTimeoutError:
			pass
		try:
			await page.wait_for_load_state("networkidle", timeout=timeout)
		except PlaywrightTimeoutError:
			pass

	async def local_storage_get(page, key: str, default: str = "") -> str:
		for _ in range(8):
			try:
				await wait_until_page_stable(page, timeout=5_000)
				return await page.evaluate("key => localStorage.getItem(key) || ''", key) or default
			except PlaywrightError as exc:
				message = str(exc)
				if "Execution context was destroyed" not in message and "navigation" not in message:
					raise
				await page.wait_for_timeout(500)
		return default

	async def ensure_login(page, force_login: bool = False) -> tuple[str, str, str]:
		if force_login:
			await page.goto(SSO_URL, wait_until="domcontentloaded")
		else:
			await page.goto(INDEX_URL, wait_until="domcontentloaded")
			await wait_until_page_stable(page)
			token = await local_storage_get(page, "ACCESS_TOKEN")
			if token:
				await page.goto(INDEX_URL, wait_until="networkidle")
				await wait_until_page_stable(page)
				user_type = await local_storage_get(page, "USER_TYPE", "USER_RZ_ZIRANREN") or "USER_RZ_ZIRANREN"
				user_id = await local_storage_get(page, "USER_ID")
				return token, user_type, user_id

		print("未检测到可用 ACCESS_TOKEN，已打开登录页。请在浏览器中完成登录。")
		if not force_login:
			await page.goto(SSO_URL, wait_until="domcontentloaded")
		try:
			await page.wait_for_function(
				"() => location.origin === 'https://cpquery.cponline.cnipa.gov.cn' && localStorage.getItem('ACCESS_TOKEN')",
				timeout=args.login_timeout * 1000,
			)
		except PlaywrightTimeoutError:
			raise SystemExit("登录等待超时：请确认已完成 SSO 登录并跳回 cpquery。")
		await page.goto(INDEX_URL, wait_until="networkidle")
		await wait_until_page_stable(page)
		token = await local_storage_get(page, "ACCESS_TOKEN")
		user_type = await local_storage_get(page, "USER_TYPE", "USER_RZ_ZIRANREN") or "USER_RZ_ZIRANREN"
		user_id = await local_storage_get(page, "USER_ID")
		return token, user_type, user_id

	async def run_public_search(page, payload: dict[str, Any], token: str, user_type: str, user_id: str) -> dict[str, Any]:
		return await page.evaluate(
			"""async ({path, payload, token, userType, userId}) => {
				const headers = {'Content-Type': 'application/json;charset=UTF-8'};
				if (token) headers.Authorization = `Bearer ${token}`;
				if (userType) headers.userType = userType;
				if (userId) headers.userId = userId;
				const resp = await fetch(path, {
					method: 'POST',
					headers,
					body: JSON.stringify(payload),
					credentials: 'include'
				});
				const text = await resp.text();
				let data;
				try { data = JSON.parse(text); } catch { data = text; }
				return {ok: resp.ok, status: resp.status, url: resp.url, data};
			}""",
			{"path": PUBLIC_SEARCH_PATH, "payload": payload, "token": token, "userType": user_type, "userId": user_id},
		)

	user_data_dir = Path(args.user_data_dir).resolve()
	user_data_dir.mkdir(parents=True, exist_ok=True)
	OUT_DIR.mkdir(parents=True, exist_ok=True)

	async with async_playwright() as p:
		launch_args = dict(
			user_data_dir=str(user_data_dir),
			headless=args.headless,
			viewport={"width": 1365, "height": 900},
			args=["--disable-blink-features=AutomationControlled"],
		)
		try:
			context = await p.chromium.launch_persistent_context(channel="msedge", **launch_args)
		except Exception:
			context = await p.chromium.launch_persistent_context(**launch_args)

		page = context.pages[0] if context.pages else await context.new_page()
		if not getattr(args, "no_session_cache", False):
			cached_session = load_session(Path(args.session_file))
			cached_token = cached_session.get("ACCESS_TOKEN")
			if cached_token:
				print(f"检测到本地会话缓存，尝试复用：{args.session_file}")
				await context.add_init_script(
					"""
					(() => {
						const session = __SESSION__;
						if (location.origin !== __BASE_URL__) return;
						for (const [key, value] of Object.entries(session)) {
							if (value) localStorage.setItem(key, value);
						}
					})();
					""".replace("__SESSION__", json.dumps(cached_session, ensure_ascii=False)).replace("__BASE_URL__", json.dumps(BASE_URL))
				)

		token, user_type, user_id = await ensure_login(page)
		print(f"已登录：ACCESS_TOKEN={'yes' if token else 'no'}, USER_TYPE={user_type}, USER_ID={user_id or '-'}")

		payload = search_payload(args)
		result = None
		for search_attempt in range(4):
			result = await run_public_search(page, payload, token, user_type, user_id)
			if result.get("status") not in (401, 404):
				break
			if result.get("status") == 404 and search_attempt < 3:
				print(f"搜索返回 404 (可能 Nginx 间歇错误)，重试 {search_attempt + 1}/3 ...")
				await page.goto(INDEX_URL, wait_until="domcontentloaded")
				await page.wait_for_timeout(2000)
				continue
			break
		if result and result.get("status") == 401:
			print("缓存或当前 ACCESS_TOKEN 已失效，清理缓存后重新登录并重试。")
			if not getattr(args, "no_session_cache", False):
				clear_session(Path(args.session_file))
			await page.evaluate("localStorage.removeItem('ACCESS_TOKEN'); localStorage.removeItem('USER_ID'); localStorage.removeItem('USER_TYPE');")
			token, user_type, user_id = await ensure_login(page, force_login=True)
			print(f"重新登录：ACCESS_TOKEN={'yes' if token else 'no'}, USER_TYPE={user_type}, USER_ID={user_id or '-'}")
			result = await run_public_search(page, payload, token, user_type, user_id)

		if result.get("status") != 401 and token and not getattr(args, "no_session_cache", False):
			save_session(Path(args.session_file), token, user_type, user_id)
			print(f"会话已缓存：{args.session_file}")

		out_path = Path(args.output) if args.output else OUT_DIR / f"publicSearch-{args.application}.json"
		out_path.parent.mkdir(parents=True, exist_ok=True)
		out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
		print(json.dumps(result, ensure_ascii=False, indent=2))
		print(f"结果已保存：{out_path}")
		if getattr(args, "detail_docs", False):
			await crawl_detail_docs(page, args, result, token, user_type, user_id)
		await context.close()


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description="cpquery.cponline.cnipa.gov.cn API crawler")
	sub = parser.add_subparsers(dest="cmd", required=True)

	har = sub.add_parser("har", help="list API requests found in HAR")
	har.add_argument("--har", default=str(HAR_PATH))
	har.add_argument("--response", action="store_true")
	har.add_argument("--body-chars", type=int, default=800)
	har.set_defaults(func=print_har_summary)

	replay = sub.add_parser("replay-har", help="replay one HAR request by index")
	replay.add_argument("--har", default=str(HAR_PATH))
	replay.add_argument("--index", type=int, default=23)
	replay.add_argument("--timeout", type=int, default=30)
	replay.set_defaults(func=replay_har)

	search = sub.add_parser("search", help="login in browser and call publicSearch")
	search.add_argument("--application", default="2010101995057", help="zhuanlisqh / application number")
	search.add_argument("--patent-type", default="", help="zhuanlilx")
	search.add_argument("--page", type=int, default=1)
	search.add_argument("--size", type=int, default=10)
	search.add_argument("--sort-data-name", default="")
	search.add_argument("--sort-type", default="")
	search.add_argument("--output", default="")
	search.add_argument("--user-data-dir", default=str(ROOT / ".cpquery-browser"))
	search.add_argument("--session-file", default=str(SESSION_PATH), help="local ACCESS_TOKEN cache file")
	search.add_argument("--no-session-cache", action="store_true", help="do not read/write local ACCESS_TOKEN cache")
	search.add_argument("--login-timeout", type=int, default=180)
	search.add_argument("--headless", action="store_true")
	search.add_argument("--detail-docs", action="store_true", help="crawl detail page tree and examination document file URLs")
	search.add_argument("--no-download-files", action="store_true", help="only save detail metadata, do not download file binaries")
	search.set_defaults(func=lambda args: asyncio.run(run_browser_search(args)))

	return parser


def main() -> None:
	parser = build_parser()
	args = parser.parse_args()
	args.func(args)


if __name__ == "__main__":
	main()
