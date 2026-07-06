# Markush 专利检索与数据采集工具

本项目提供中国（CNIPA）与美国（USPTO）两套专利数据采集脚本，支持关键词搜索、详情抓取、审查文件下载、PDF 下载、基准测试输入构建等功能。

## 目录结构

```
markush/
├── .env                        # 环境变量配置（API Key 等）
├── .env.example                # 环境变量模板
├── 检索关键词.md                # 中文/英文关键词库（表格 + 自由文本）
├── scripts/
│   ├── forcn/                  # 中国专利（CNIPA）采集
│   │   └── main.py
│   ├── forus/                  # 美国专利（USPTO）采集
│   │   ├── main.py             #   SerpApi 单专利详情采集
│   │   ├── getfiles.py         #   USPTO API 关键词搜索 + 文件下载
│   │   └── batch_keywords.py   #   批量关键词爬取（从 检索关键词.md）
│   └── build_benchmark_input_us.py  # 构建 US 基准测试输入 JSON
├── runs/                       # 运行输出目录
│   ├── US7326708/              #   单专利案例（SerpApi 模式）
│   └── batch_keywords/         #   批量关键词输出
└── examlpe                     # 示例文件
```

---

## 1. 环境准备

### 1.1 安装依赖

```bash
pip install playwright
python -m playwright install chromium
```

### 1.2 配置 API Key

复制 `.env.example` 为 `.env` 并填写：

```env
# SerpApi（US 专利详情 / Google Patents 接口）
SERPAPI_API_KEY=your-serpapi-key-here

# OhMyGPT（可选，AI 相关任务）
OHMYGPT_API_KEY=your-api-key-here
OPENAI_MODEL=gpt5.5
OPENAI_API_BASE=https://api.ohmygpt.com/v1
```

> `.env` 中的 KEY 前缀会被 `scripts/forus/main.py` 自动读取。

---

## 2. 中国专利（CNIPA）采集 — `scripts/forcn/main.py`

基于 Playwright 的浏览器辅助爬虫，面向 **中国专利审查信息查询系统**（cpquery.cponline.cnipa.gov.cn）。该站点有前端反爬机制（动态参数 `hHp4Kgam=...`），因此需要浏览器登录态配合。

### 2.1 子命令

```bash
# ① 解析 HAR 文件，列出 API 请求
python scripts/forcn/main.py har [--har path/to/file.har] [--response]

# ② 重放 HAR 中的某条 API 请求
python scripts/forcn/main.py replay-har --index 23

# ③ 浏览器登录 + 搜索 + 下载审查文件（主流程）
python scripts/forcn/main.py search \
    --application 2010101995057 \
    --detail-docs \
    [--headless] \
    [--no-download-files] \
    [--login-timeout 180]
```

### 2.2 `search` 子命令参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--application` | `2010101995057` | 专利申请号（zhuanlisqh） |
| `--patent-type` | `""` | 专利类型 |
| `--page` | `1` | 分页页码 |
| `--size` | `10` | 每页条数 |
| `--detail-docs` | 否 | **开启**审查详情树抓取 + 审查文件下载 |
| `--no-download-files` | 否 | 仅保存元数据，不下载文件二进制 |
| `--headless` | 否 | 使用无头模式运行浏览器 |
| `--user-data-dir` | `.cpquery-browser` | 浏览器持久化用户数据目录 |
| `--session-file` | `.cpquery-session.json` | ACCESS_TOKEN 本地缓存文件 |
| `--no-session-cache` | 否 | 不使用/写入本地 token 缓存 |
| `--login-timeout` | `180` | 登录等待超时（秒） |
| `--output` | 自动生成 | 搜索结果输出 JSON 路径 |

### 2.3 使用示例

```bash
# 最基本的搜索（不抓审查文件）
python scripts/forcn/main.py search --application 2020101234567

# 搜索 + 抓取完整审查详情树 + 下载所有审查文件
python scripts/forcn/main.py search \
    --application 2020101234567 \
    --detail-docs

# 同上，但先查看 HAR 中的 API 请求结构
python scripts/forcn/main.py har --response

# 无头模式运行（服务器部署）
python scripts/forcn/main.py search \
    --application 2020101234567 \
    --detail-docs \
    --headless
```

### 2.4 输出说明

运行后在 `scripts/forcn/out/{申请号}/` 下产生：

- `publicSearch-{申请号}.json` — 搜索结果原始 JSON
- `detail-docs.json` — 审查详情树完整数据
- `download-manifest.json` — 文件下载清单
- `files/` — 实际下载的审查文件（PDF/ZIP 等）
- `.cpquery-session.json` — 登录 token 缓存（可复用，避免重复登录）

---

## 3. 美国专利（USPTO）采集 — SerpApi 模式

`scripts/forus/main.py` 通过 **SerpApi** 的 Google Patents 接口获取 US 专利详情。

### 3.1 使用方式

```bash
python scripts/forus/main.py \
    --application-number US7326708 \
    [--output-root .\\runs] \
    [--serpapi-api-key YOUR_KEY] \
    [--env-file .env]
```

### 3.2 参数

| 参数 | 必填 | 说明 |
|---|---|---|
| `--application-number` | ✓ | 美国专利申请号，如 `US7326708` |
| `--output-root` | 否 | 输出根目录，默认 `.\runs` |
| `--output-file` | 否 | 自定义 JSON manifest 输出路径 |
| `--serpapi-api-key` | 否 | SerpApi Key（优先级高于 `.env`） |
| `--env-file` | 否 | `.env` 文件路径，默认 `.env` |

### 3.3 输出说明

在 `runs/{申请号}/` 下产生：

```
US7326708/
├── US7326708-download.json     # 采集清单
├── US7326708-serpapi.json      # SerpApi 原始 JSON
├── US7326708-main.html         # 合成专利主页 HTML
├── US7326708-doclist.csv       # 文档列表 CSV
├── US7326708-doclist.html      # 文档列表 HTML
└── docs/
    ├── US7326708.pdf           # PDF 全文
    ├── US7326708_abstract.txt
    ├── US7326708_claims.txt
    ├── US7326708_description.txt
    ├── US7326708_classifications.txt
    ├── US7326708_events.txt
    ├── US7326708_patent_citations.txt
    ├── US7326708_cited_by.txt
    └── ...
```

---

## 4. 美国专利（USPTO）采集 — 关键词搜索 + 批量下载

`scripts/forus/getfiles.py` 直接与 **USPTO Patent File Wrapper API**（data.uspto.gov）交互，支持关键词搜索、详情查询、文档批量下载。

### 4.1 基本用法

```bash
# 关键词搜索
python scripts/forus/getfiles.py --query "Bruton's tyrosine kinase"

# 按申请号精确查询
python scripts/forus/getfiles.py --application-number 17123456

# 搜索 + 下载（默认 3 并发）
python scripts/forus/getfiles.py \
    --query "caspofungin" \
    --limit 20 \
    --max-results 5 \
    --download \
    --download-dir downloads/echinocandins

# 医药专利过滤（自动应用 11 项 CPC 分类）
python scripts/forus/getfiles.py \
    --query "BTK inhibitor" \
    --medical-only \
    --download

# 自定义 CPC 分类
python scripts/forus/getfiles.py \
    --query "antibody" \
    --cpc A61K --cpc C07K \
    --download

# 使用免费代理池
python scripts/forus/getfiles.py \
    --query "PARP inhibitor" \
    --use-free-proxies \
    --download
```

### 4.2 完整参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--query` | `semiconductor` | 自由文本搜索关键词 |
| `--application-number` | — | 按申请号精确查询（跳过搜索） |
| `--cookie` | `""` | 浏览器 Cookie（用于绕过部分限制） |
| `--cookie-file` | — | 从文件读取 Cookie |
| `--limit` | `5` | 搜索返回条数（page size） |
| `--timeout` | `30` | HTTP 超时（秒） |
| `--max-results` | `0` | 最多处理几条搜索结果（0=全部） |
| `--download` | 否 | 开启文件下载 |
| `--download-dir` | `scripts/forus/downloads` | 下载目录 |
| `--download-mime` | 全部 | 限定下载的 MIME 类型（可重复，如 `PDF` `XML`） |
| `--max-downloads` | `0` | 每个申请最多下载文件数（0=无限制） |
| `--save-json` | — | 结果保存路径 |
| `--concurrency` | `3` | 并发线程数 |
| `--proxy` | — | 单个代理 `ip:port` |
| `--proxy-file` | — | 代理列表文件（每行一个 `ip:port`） |
| `--use-free-proxies` | 否 | 自动采集并轮转免费代理 |
| `--medical-only` | 否 | 限制医药专利（11 项 CPC 通配符） |
| `--cpc` | — | 自定义 CPC 分类过滤（可重复） |
| `--art-unit` | — | Art Unit 过滤（可能被 WAF 拦截） |

### 4.3 内置医药 CPC 分类

`--medical-only` 自动应用如下 CPC 过滤（带 `*` 通配符）：

| CPC | 领域 |
|---|---|
| `A61K*` | 医药/牙科/梳妆用配制品 |
| `A61P*` | 化合物或药物制剂的治疗活性 |
| `C07D*` | 杂环化合物（绝大多数小分子药物） |
| `C07C*` | 无环或碳环化合物 |
| `C07H*` | 糖类；核苷酸；核酸 |
| `C07J*` | 甾族化合物 |
| `C07K*` | 肽 |
| `C12N*` | 微生物或酶 |
| `C12P*` | 发酵或使用酶的方法 |
| `C12Q*` | 包含酶或微生物的测量或试验方法 |
| `G01N33/50*` | 生物材料的化学分析（诊断） |

---

## 5. 批量关键词爬取 — `scripts/forus/batch_keywords.py`

自动从 `检索关键词.md` 提取所有英文/中英混合关键词，并发调用 `getfiles.py` 逐一爬取 US 专利。

### 5.1 使用方式

```bash
# 从 检索关键词.md 自动提取关键词并批量爬取（30 并发）
python scripts/forus/batch_keywords.py

# 干跑模式：仅预览关键词，不实际爬取
python scripts/forus/batch_keywords.py --dry-run

# 自定义并发数
python scripts/forus/batch_keywords.py --concurrency 10

# 限定每个关键词搜索 10 条，最多处理 3 个专利
python scripts/forus/batch_keywords.py --limit 10 --max-results 3

# 医药专利过滤 + 代理
python scripts/forus/batch_keywords.py \
    --medical-only \
    --use-free-proxies

# 手动指定关键词（逗号分隔）
python scripts/forus/batch_keywords.py \
    --keywords "BTK inhibitor, PARP, EGFR T790M"

# 强制重新爬取（覆盖已有结果）
python scripts/forus/batch_keywords.py --force
```

### 5.2 参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--keywords-file` | `检索关键词.md` | 关键词 Markdown 文件路径 |
| `--keywords` | — | 手动逗号分隔关键词（覆盖文件） |
| `--concurrency` | `30` | 并发关键词数 |
| `--limit` | `20` | 每个关键词搜索返回条数 |
| `--max-results` | `3` | 每个关键词最大处理专利数（0=全部） |
| `--timeout` | `60` | 单次 HTTP 超时（秒） |
| `--keyword-timeout` | `1200` | 每个关键词总超时（秒，默认 20 分钟） |
| `--dry-run` | 否 | 仅打印关键词预览 |
| `--force` | 否 | 覆盖已有 `manifest.json` |
| `--medical-only` | 否 | 医药专利过滤 |
| `--cpc` | — | 自定义 CPC（可重复） |
| `--cookie` / `--cookie-file` | — | 浏览器 Cookie |
| `--proxy` / `--proxy-file` | — | 代理配置 |
| `--use-free-proxies` | 否 | 自动采集免费代理 |

### 5.3 输出说明

在 `runs/batch_keywords/` 下为每个关键词创建一个子目录：

```
runs/batch_keywords/
├── _batch_summary.json              # 批量爬取汇总
├── Bruton's_tyrosine_kinase/
│   ├── manifest.json                # 该关键词的采集清单
│   ├── getfiles.log                 # 运行日志
│   └── downloads/                   # 下载的专利文件
├── PARP/
│   └── ...
└── EGFR/
    └── ...
```

---

## 6. 构建 US 基准测试输入 — `scripts/build_benchmark_input_us.py`

从 SerpApi 采集的案例目录中自动提取结构化数据，组装为基准测试输入 JSON。

### 6.1 使用方式

```bash
python scripts/build_benchmark_input_us.py runs/US7326708 \
    --application-number US7326708 \
    [--top-k 10] \
    [-o output.json]
```

### 6.2 参数

| 参数 | 说明 |
|---|---|
| `case_dir` | 案例目录（含 `*-download.json` 和 `docs/*.txt`） |
| `--application-number` | 申请号，默认从目录名推导 |
| `--top-k` | 保留的 prior-art 文档数，默认 10 |
| `-o` / `--output` | 输出 JSON 路径（默认 `{case_dir}/{申请号}-benchmark-input.json`） |

### 6.3 输出 JSON 结构

```json
{
  "application_number": "US7326708",
  "benchmark_input": {
    "drug_structure": {
      "markush_or_formula_snippets": [...],
      "smiles": [...]
    },
    "claim_text": {
      "source": "US7326708_claims.txt",
      "claim_1": "...",
      "target_claims": [...]
    },
    "jurisdiction": "US",
    "filing_date": "2004-11-24",
    "priority_date": "2003-11-24",
    "specification_data": {
      "examples": [...],
      "pharmacology_or_effect_data": [...],
      "synthesis_routes": [...],
      "use_descriptions": [...],
      "comparative_data": [...]
    },
    "prior_art_docs": [...]
  },
  "source_trace": {...}
}
```

---

## 7. 典型工作流

### 7.1 中国专利完整采集

```bash
# 1. 搜索专利并抓取审查信息
python scripts/forcn/main.py search \
    --application 2020101234567 \
    --detail-docs

# 2. 输出在 scripts/forcn/out/2020101234567/
```

### 7.2 美国专利关键词批量采集

```bash
# 1. 编辑 检索关键词.md，添加感兴趣的靶点/药物关键词

# 2. 预览关键词
python scripts/forus/batch_keywords.py --dry-run

# 3. 执行批量爬取（医药专利 + 代理）
python scripts/forus/batch_keywords.py \
    --medical-only \
    --use-free-proxies \
    --limit 10 \
    --max-results 3

# 4. 查看汇总
cat runs/batch_keywords/_batch_summary.json
```

### 7.3 美国专利单案深度分析

```bash
# 1. 用 SerpApi 获取专利详情
python scripts/forus/main.py --application-number US7326708

# 2. 构建基准测试输入
python scripts/build_benchmark_input_us.py runs/US7326708 --application-number US7326708

# 3. 输出: runs/US7326708/US7326708-benchmark-input.json
```

### 7.4 USPTO 直连搜索 + 下载

```bash
# 搜索伊布替尼相关专利，下载 XML 审查文件
python scripts/forus/getfiles.py \
    --query "ibrutinib" \
    --medical-only \
    --limit 10 \
    --max-results 5 \
    --download \
    --download-mime XML \
    --save-json ibrutinib_results.json
```

---

## 8. 代理说明

USPTO API 对中国 IP 有访问限制，建议配置代理：

| 方式 | 说明 |
|---|---|
| `--use-free-proxies` | 自动采集公开免费代理并验证（质量不稳定，适合测试） |
| `--proxy 1.2.3.4:8080` | 指定单个代理 |
| `--proxy-file proxies.txt` | 使用已验证的代理列表文件 |

`batch_keywords.py` 的 `--use-free-proxies` 会先一次性采集代理并保存到 `_shared_proxies.txt`，所有关键词子进程共享使用。
