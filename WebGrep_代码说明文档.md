# WebGrep 抓取模块代码说明文档

> 本文档面向想要学习 `WebGrep.py` 抓取逻辑的开发者，系统讲解「从 webarchive 文件到结构化新闻文本」这条链路所涉及的全部代码，包括 `WebGrep.py`、`sites.py`、`webgrep_utils.py`、`OutputReport.py`、`ConcatNews.py`、`DeduplicateNews.py`。
>
> 阅读顺序建议：先看第 1 章建立全景，再按第 2→6 章逐层深入，最后看第 7 章理解端到端流程。

---

## 目录

1. [整体架构总览](#1-整体架构总览)
2. [WebGrep.py 主流程](#2-webgreppy-主流程)
3. [站点策略模块 sites.py](#3-站点策略模块-sitespy)
4. [工具模块 webgrep_utils.py](#4-工具模块-webgrep_utilspy)
5. [关键机制专题](#5-关键机制专题)
6. [辅助组件](#6-辅助组件)
7. [端到端流程串讲](#7-端到端流程串讲)
8. [如何新增一个站点](#8-如何新增一个站点)
9. [核心概念速查表](#9-核心概念速查表)

---

## 1. 整体架构总览

### 1.1 这套系统在做什么

用户用 Safari「导出为 webarchive」把新闻列表页/详情页存到本地，`WebGrep.py` 批量解析这些 webarchive，抽取出每篇新闻的 **标题 / 时间 / 正文 / 链接**，输出成统一的 `news_output_*.txt`。

一套典型的完整链路（由 `script_for_my_work/auto_grep_analysis.py` 编排）：

```
webarchive 文件
      │
      ▼
① WebGrep.py            抓取 + 清洗 + 输出 news_output_*.txt
      │                 （内部还会调用 OutputReport / ConcatNews / DeduplicateNews）
      ▼
② AnalysisGrepOutput.py 调用大模型分析新闻
      │
      ▼
③ md2pdf.py             生成 PDF 报告
```

本文档聚焦 **第 ① 步**。

### 1.2 模块职责划分

| 文件 | 角色 | 职责 |
| --- | --- | --- |
| `WebGrep.py` | **主编排器** | 解析 webarchive、并发抓取详情页、时间过滤、汇总输出、串联后续工具 |
| `sites.py` | **站点策略中心** | 用 `SiteConfig` 描述每个站点的差异；提供标题/时间/正文/列表的提取函数 |
| `webgrep_utils.py` | **通用工具箱** | 时间解析、错误页识别、URL 过滤辅助、带重试的 HTTP 会话、文件落盘 |
| `OutputReport.py` | 统计报告 | 统计各站点抓取数量与错误项 |
| `ConcatNews.py` | 拼接 | 把多天历史 txt 合并成一个文件 |
| `DeduplicateNews.py` | 去重 | 删除「标题+内容」都相同的重复新闻 |

### 1.3 设计模式：策略模式（Strategy Pattern）

这是理解本工程的关键。**90% 的抓取逻辑是「通用骨架 + 站点差异」两部分组成**：

- 通用骨架（`sites.py` 里的 `_extract_*_skeleton`）负责「大部分网站都长这样」的默认行为；
- 站点差异通过 `SiteConfig` 里的字段（选择器、回调函数、关键词表）声明；
- 个别结构完全不同的站点，用**回调函数**（`list_extract_cb`、`time_extra_cb`、`content_pre_process` 等）局部覆盖骨架。

这样新增站点时，多数情况只需**填配置**，而不用改动主流程。

---

## 2. WebGrep.py 主流程

文件位置：[WebGrep.py](WebGrep.py)

### 2.1 共享抓取上下文 ScrapeContext

```python
@dataclass
class ScrapeContext:
    autonews_list_cache: list          # autonews 列表页缓存
    electrek_list_cache: list          # electrek 列表页缓存
    list_page_meta_cache: dict         # 通用：url -> {title, time, summary}
    cache_lock: threading.Lock         # 保护上面的缓存
    session: Optional[object] = None   # 复用的 HTTP 会话
```

为什么要有它？早期版本用全局变量存缓存，多线程和不便测试。现在把状态收进一个 `ScrapeContext` 对象，通过参数显式传递。为了**向后兼容**，文件顶部仍保留了一份「默认上下文」和同名别名：

```python
_DEFAULT_CTX = ScrapeContext([], [], {}, threading.Lock())
_autonews_list_cache = _DEFAULT_CTX.autonews_list_cache
_electrek_list_cache = _DEFAULT_CTX.electrek_list_cache
_list_page_meta_cache = _DEFAULT_CTX.list_page_meta_cache
_cache_lock = _DEFAULT_CTX.cache_lock
```

> 学习要点：这是「用代理层平滑重构」的典型手法——新代码用 `ctx`，老代码引用全局名也不会崩。

### 2.2 入口与命令行

```python
def main():
    parser = argparse.ArgumentParser(...)
    parser.add_argument('files', nargs='*', ...)      # 可传多个 webarchive
    parser.add_argument('--dir', dest='directory', ...)  # 或指定目录，自动递归
    parser.add_argument('--after', ...)               # 时间下界
    parser.add_argument('--before', ...)              # 时间上界
    args = parser.parse_args()
    run_webgrep(files=..., directory=..., after=..., before=...)
```

关键点：
- `files` 用 `nargs='*'`，支持「一个或多个文件」；
- `main()` 只是薄壳，真正的逻辑全在 `run_webgrep()`。**这样设计是为了让别的脚本能以 Python API 方式调用**（例如 `auto_grep_analysis.py` 直接 `from WebGrep import run_webgrep`，而不是走 subprocess）。

### 2.3 编排函数 run_webgrep（核心）

`run_webgrep()` 一次完整的执行分为 7 个阶段：

#### 阶段 1：参数预校验（Preflight）

```python
# 目录是否存在
if directory and not os.path.isdir(directory): ... return {"output_file": None, ...}
# 时间参数能否解析
if after and not parse_time_filter(after): ... return ...
# after 不能晚于 before
if after_time_filter and before_time_filter and after_time_filter > before_time_filter: ... return ...
# 文件是否存在
for input_file in input_files:
    if not os.path.exists(input_file): ... return ...
```

任何一步失败都**立即返回**一个带 `errors` 的字典，不做无谓的抓取。这是「预校验优先」思想的体现。

#### 阶段 2：并发提取链接

```python
if len(input_files) > 1:
    with ThreadPoolExecutor(max_workers=min(len(input_files), 5)) as executor:
        file_futures = {
            executor.submit(extract_links_from_file, input_file, after_time_filter, ctx): input_file
            for input_file in input_files
        }
        for future in as_completed(file_futures):
            links = future.result()
            all_links.extend(links)
else:
    for input_file in input_files:
        links = extract_links_from_file(input_file, after_time_filter, ctx)
        all_links.extend(links)

all_links = list(set(all_links))   # 去重
```

多文件时用线程池并行解析；单文件时直接串行，避免线程开销。

#### 阶段 3：并发抓取详情页

```python
max_workers = 10
with ThreadPoolExecutor(max_workers=max_workers) as executor:
    futures = {
        executor.submit(process_link, link, i+1, len(all_links), print_lock, ctx): link
        for i, link in enumerate(all_links)
    }
    for future in as_completed(futures):
        news = future.result()
        # 失败/无效 → failed_count += 1
        # 通过 → 再套时间过滤，符合条件才进 news_list
```

`process_link` 把「抓详情页 + 回退到列表页元信息」封装成一次原子操作（详见 2.6）。

#### 阶段 4：时间过滤

```python
elif (is_news_after_time(news.get('time'), after_time_filter)
      and is_news_before_time(news.get('time'), before_time_filter)):
    news_list.append(news)
```

过滤规则：无法解析时间的新闻在 `--after`/`--before` 下**默认丢弃**（见 4.1 的说明）。

#### 阶段 5：落盘

```python
output_file = os.path.join(work_dir, f"news_output_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt")
save_news_to_file(news_list, output_file)
```

带时间戳命名，天然不覆盖历史结果。

#### 阶段 6：调用后续工具（subprocess）

- 生成统计报告：直接调用 `OutputReport` 的三个函数（Python 内调用，**不是** subprocess）：

  ```python
  report_news_list = parse_news_file(output_file)
  report_analysis = analyze_news(report_news_list)
  generate_report(output_file, report_analysis)
  ```

- 拼接历史 txt：`subprocess.run([sys.executable, "ConcatNews.py", output_file, *supplemental_txt_files])`；
- 去重：`subprocess.run([sys.executable, "DeduplicateNews.py", concat_input_file, "-o", dedup_output_file])`；
- 对去重结果再生成一份报告用于对比。

> 为什么拼接/去重走 subprocess，而报告走直接 import？因为前两者是「独立可复用的 CLI 工具」，报告函数是纯逻辑。工程中混用两种调用方式的取舍，这里能看得很清楚。

### 2.4 链接提取：extract_links_from_file / extract_links_from_webarchive

webarchive 本质是一个 **plist 文件**，用 `plistlib` 解析：

```python
with open(filename, 'rb') as f:
    plist = plistlib.load(f)
main_url = plist['WebMainResource']['WebResourceURL']      # 主页面 URL
data = plist['WebMainResource']['WebResourceData']          # 页面 HTML 字节
html_content = data.decode('utf-8')  # 失败则 gbk / latin-1
```

拿到 HTML 后**分支处理**：先判断这个 webarchive 是不是某个站点的「列表页」（`is_xxx_list`），是的话直接调用该站点的列表提取器：

```python
if is_autonews_list:
    news_list = extract_news_from_autonews_list(html_content, time_filter, ctx)
    ctx.autonews_list_cache = news_list
    for news in news_list:
        links.append(news['url'])
```

否则退化为「用 BeautifulSoup 抓所有 `<a href>` 并做相对路径补全」的通用方式。

> 这里体现了「列表页优先」的设计：能在列表页一次性拿到标题/时间/摘要，就顺手缓存起来，为后续详情页失败时的回退做准备（见第 5.2 节）。

### 2.5 新闻链接过滤：is_news_link

列表页会混入大量非新闻链接（图片、CSS、广告、追踪脚本……）。`is_news_link()` 做了多层排除：

1. **扩展名黑名单**：`.jpg .css .js .woff .pdf ...`
2. **路径黑名单**：`/static/ /assets/ /images/ /fonts/ ...`
3. **URL 参数黑名单**：`format=jpg`、`x-bce-process=image` 等
4. **域名黑名单**（分组）：图片域名、字体域名、头像域名、广告域名、嵌入视频域名、追踪域名
5. **站点专属回调**：如果命中了某个已注册站点，则优先用该站点的 `is_news_link_cb` 判断

```python
site = detect_site(url)
if site and site.key in ('autonews', 'electrek', ...):
    if site.is_news_link_cb:
        result = site.is_news_link_cb(url)
        if result is not None:
            return result
```

6. **兜底启发式**：路径含 `/\d+` 或 `/news/ /article/ /post/ ...` 视为新闻。

> 站点回调返回 `None` 表示「我不管，交回通用逻辑」；返回 `True/False` 则一锤定音。

### 2.6 详情页抓取与回退：extract_news_content / process_link

**`extract_news_content(url)`** —— 抓单篇文章：

```python
response = _retry_session.get(url, headers=headers, timeout=_retry_session._timeout)
response.encoding = response.apparent_encoding
soup = BeautifulSoup(response.text, 'html.parser')

site = detect_site(url)
site_key = site.key if site else 'fallback_generic'

title   = extract_title_for(soup, site_key, url)
news_time = extract_time_for(soup, site_key, url)
content = extract_content_for(soup, site_key, url)

# gasgoo 的 h1 兜底
# 若站点属于 need_skip_sites 且标题无效/错误页 → 返回 None（交给回退）
return {'title': ..., 'time': ..., 'url': url, 'content': ...}
```

**`process_link(link, index, total, lock, ctx)`** —— 详情页 + 元数据合并：

```python
news = extract_news_content(link)
meta = ctx.list_page_meta_cache.get(link)   # 列表页缓存的 {title,time,summary}

if meta:
    # 1) 详情页彻底失败 → 直接用列表页元信息
    if news is None:
        return {title: meta_title, time: meta_time, content: meta_summary, ...}

    # 2) 标题无效 → 用列表页标题覆盖
    if title_is_invalid and meta_title: news['title'] = meta_title
    # 3) 时间无效 → 用列表页时间覆盖
    if time_is_invalid and meta_time:  news['time']  = meta_time
    # 4) 内容无效 → 用摘要；内容有效 → 摘要 + 正文拼接
    if meta_summary:
        news['content'] = meta_summary if content_is_invalid else (meta_summary + news['content'])
```

> 这一段是**抗污染的核心**。当详情页被 WAF 拦截（返回错误页），`title_is_invalid` / `content_is_invalid` 会命中，从而用列表页的正确信息覆盖掉错误页内容。详见第 5 节。

### 2.7 数据契约：news 字典

所有环节传递的 news 都是统一结构的字典：

```python
{
    'title': str,   # 标题，缺失时为 "未知标题"
    'time':  str,   # 时间，标准化为 "YYYY-MM-DD HH:MM"，缺失为 "未知时间"
    'url':   str,   # 链接
    'content': str, # 正文/摘要，缺失为 "无法提取内容"/"无摘要"
}
```

---

## 3. 站点策略模块 sites.py

文件位置：[sites.py](sites.py)

### 3.1 站点配置数据类 SiteConfig

```python
@dataclass
class SiteConfig:
    key: str                                   # 唯一标识，如 "autonews"
    domain_patterns: List[str]                 # 域名匹配串
    base_url: str                              # 补全相对链接
    list_page_indicators: List[str]            # 列表页特征
    is_news_link_cb:  Callable[[str], bool]    # 判断某 URL 是否为新闻
    extract_list:     Callable                  # 整页列表提取（可选，覆盖骨架）
    extract_title:    Callable                  # 自定义标题提取（可选）
    extract_time:     Callable                  # 自定义时间提取（可选）
    extract_content:  Callable                  # 自定义正文提取（可选）
    content_selectors: List[str]               # 正文 CSS 选择器
    remove_selectors:  List[str]               # 需要剔除的噪声选择器
    extra: Dict[str, Any]                       # 其余差异化参数（关键词表、回调等）
```

`extra` 是个「万能口袋」，存放各种微调项，避免为每个新需求都加字段。常见 key：

- `title_excluded_keywords` / `title_strategy` / `title_case_insensitive` / `title_min_len` / `title_clean_regex`
- `time_extra_cb` / `time_url_cb` / `time_text_replace` / `time_scan_classes`
- `content_min_len` / `content_pre_process` / `content_post_process`
- `list_extract_cb` / `list_item_selectors` / `list_per_item_cb` / `list_title_excluded_keywords`

### 3.2 四个通用骨架函数

| 骨架函数 | 作用 |
| --- | --- |
| `_extract_title_skeleton` | 依次尝试 `og:title` → `<h1>` → fallback 选择器，做排除詞和错误页校验 |
| `_extract_time_skeleton` | 依次尝试 meta 时间 → `<time>` → 自定义回调 → class 扫描 → URL 回调 → 全文正则 |
| `_extract_content_skeleton` | 按选择器取正文，剔除 `remove_selectors` 后拼接文本 |
| `_extract_list_skeleton` | 从列表页按 `list_item_selectors` 提取每条新闻（标题/时间/摘要） |

**标题骨架**的取舍逻辑（`_extract_title_skeleton`）：

```python
title = og:title                       # 1) 优先 meta
if not title: 遍历 h1，跳过被排除关键词命中的
if not title: 遍历 fallback 选择器
if title_clean_regex: 正则清洗（如去掉 " - Not a Tesla App" 后缀）
if is_error_page_title(title): return None   # 2) 错误页直接判负
return title or None
```

**时间骨架**是分层递进的（`_extract_time_skeleton`），顺序如下：

1. `<meta article:published_time>` / `og:article:published_time` → ISO 解析
2. `<time datetime="...">` → ISO 解析；否则解析其文本
3. `extra["time_extra_cb"]`（站点自定义回调，例如 nottesla/ithome/gasgoo/autor）
4. 按 `meta/date/time/author/byline/published` 类名扫描元素文本
5. `extra["time_url_cb"]`（从 URL slug 推断日期，例如 autonews/electrek）
6. 全文正则抓第一个 `YYYY-MM-DDTHH:MM:SS`

### 3.3 注册表与站点路由

```python
SITE_REGISTRY: Dict[str, SiteConfig] = {
    "autohome": SITE_AUTOHOME,
    "autonews": SITE_AUTONEWS,
    "electrek": SITE_ELECTREK,
    "automotive_messefrankfurt": SITE_AUTOMOTIVE_MESSEFRANKFURT,
    "insideevs": SITE_INSIDEEVS,
    "nottesla": SITE_NOTTESLA,
    "ithome": SITE_ITHOME,
    "gasgoo": SITE_GASGOO,
    "autor": SITE_AUTOR,
    "fallback_generic": SITE_FALLBACK_GENERIC,   # 兜底
}
```

路由函数 `detect_site(url)`：遍历注册表（跳过兜底），按域名匹配返回对应配置；都不匹配则返回 `SITE_FALLBACK_GENERIC`。

> 注意 `fallback_generic` 是一个「有完整默认行为、但域名列表为空」的站点，它让「未注册网站」也能走通用骨架。

### 3.4 对外统一 API

`WebGrep.py` 不直接碰 `SiteConfig`，而是调用这四个门面函数：

```python
extract_title_for(soup, url_or_site, url=None)
extract_time_for(soup, url_or_site, url=None)
extract_content_for(soup, url_or_site, url=None)
extract_list_for(html_content, url_or_site, time_filter=None)
```

它们内部通过 `_resolve_site()` 把「传进来的字符串/URL/站点对象」统一解析成 `SiteConfig`，再决定走自定义回调还是通用骨架。**这样调用方完全不需要知道某个站点有没有自定义逻辑。**

### 3.5 各站点的差异化实现（举例）

- **autohome（汽车之家）**：自定义 `_autohome_list_extract`（列表页找含 `<h2>` 的 `<li>`）+ `_autohome_content_post_process`（剥离导航/页脚中文噪声）。
- **autonews（Automotive News）**：`_autonews_is_news_link` 用 slug 规则（`/an[a-z]*-`、数字 ID）判新闻；`_autonews_list_extract` 从 `story` 卡片多重回退找时间/摘要。
- **electrek**：`_electrek_list_extract` 直接读 `.article__title-link` 和 `.meta__post-date`；时间缺失时从 URL `/\d{4}/\d{2}/\d{2}/` 取。
- **insideevs**：`_insideevs_list_extract` 加了大量「相对时间/无年份日期」解析（`Nov 26` 之类）。
- **nottesla（Not a Tesla App）**：最复杂的站点，有 `_nottesla_list_extract`、`_nottesla_time_extra_cb`、`_nottesla_content_pre_process`（专门处理软件更新 Release Notes 页面）。
- **ithome / gasgoo / autor**：中文站点，主要靠 `time_extra_cb` 处理 `YYYY年MM月DD日`、`YYYY/MM/DD` 等中文时间格式。

---

## 4. 工具模块 webgrep_utils.py

文件位置：[webgrep_utils.py](webgrep_utils.py)

### 4.1 时间解析工具族

| 函数 | 输入示例 | 说明 |
| --- | --- | --- |
| `_parse_news_time_str` | `"2026-05-30 14:00"` | 按 `_NEWS_TIME_FORMATS` 列表逐个尝试 |
| `_parse_american_month_date` | `"August 07, 2026 04:01 PM"` / `"Nov 26"` | 美式月名日期，**支持无年份**（靠当前时间推断，带跨年保护） |
| `_parse_date_from_autonews_url_slug` | `/august-3-2026/`、`-0807` | 从 URL 反推日期 |
| `_parse_relative_time_to_absolute` | `"3 hours ago"`、`"Yesterday"` | 相对时间转绝对时间 |
| `_extract_nottesla_row_date` | nottesla 卡片 | 从父容器 `news-row` 提取显式日期 |
| `parse_time_filter` | `--after/--before` 参数 | 解析命令行时间，支持 `end_of_day` |
| `is_news_after_time` / `is_news_before_time` | — | 时间区间判断 |

其中 `parse_time_filter` 的巧妙点：`--before "2026-05-30"` 是**只写日期**，需要把上界补到当天最后一微秒：

```python
parsed_time = datetime.strptime(time_str, '%Y-%m-%d')
if end_of_day:
    return parsed_time + timedelta(days=1) - timedelta(microseconds=1)
```

`is_news_after_time` 的设计原则值得记住：**当用户显式传入 `--after`，无法解析时间的新闻一律判「不通过」**。否则抓不到时间的旧新闻会混进结果。

### 4.2 错误页识别（抗污染核心）

```python
_ERROR_PAGE_TITLE_KEYWORDS = ("Access Denied", "Forbidden", "403 Forbidden",
    "Cloudflare", "Just a moment", "Attention Required", ...)
_ERROR_PAGE_CONTENT_KEYWORDS = ("don't have permission to access", "Reference #",
    "errors.edgesuite.net", "Ray ID:", "security service to protect itself", ...)

def is_error_page_title(title):  # 标题命中关键词 → True
def is_error_page_content(content):  # 正文命中 ≥2 个关键词 → True
```

设计要点：
- **标题**只需命中 1 个关键词即可判负（标题短、误判概率低）；
- **正文**要求命中 **≥2 个**关键词（正文长、单词误判概率高），另有 `"access denied" + "permission"` 的组合规则；
- 正文只扫描**前 2000 字**，降低成本也避免正常正文深处偶然出现关键词。

### 4.3 URL/文本辅助

| 函数 | 作用 |
| --- | --- |
| `is_title_excluded(title, keywords, strategy=...)` | 标题排除，支持 `exact` / `exact_or_short_substring` / `substring` 三种策略 |
| `_find_ancestor_by_attr` | DOM 向上查找指定属性的祖先元素 |
| `_extract_body_with_footer_truncation` | autohome 专用：按导航词/页脚词裁剪正文 |
| `_apply_generic_footer_truncation` | 通用尾部裁剪（高置信词扫尾部 1/5，低置信词扫尾部 1/10） |
| `find_webarchive_files` | 递归查找目录下所有 `.webarchive` |
| `resolve_path` | 多基准目录解析相对路径 |

### 4.4 HTTP 会话工厂

```python
def _create_retry_session(retries=7, backoff_factor=1,
                          status_forcelist=(500,502,503,504), timeout=30):
    session = requests.Session()
    retry_strategy = Retry(total=retries, backoff_factor=backoff_factor,
                           status_forcelist=status_forcelist,
                           allowed_methods=["HEAD","GET","OPTIONS","POST"],
                           raise_on_status=False)
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("http://", adapter); session.mount("https://", adapter)
    session._timeout = timeout
    return session
```

- 用 `urllib3.Retry` 实现指数退避（间隔 = `factor * 2^(n-1)` 秒）；
- `allowed_methods` 覆盖 GET/POST 等；`raise_on_status=False` 让最终失败返回响应而不是抛异常；
- `session._timeout` 把默认超时挂在会话上，供调用处 `_retry_session.get(..., timeout=_retry_session._timeout)` 使用。

### 4.5 输出文件写入与格式

`save_news_to_file()` 定义了**标准输出格式**：

```text
===== 新闻 1 =====
标题: ...
时间: ...
链接: ...
内容:
<正文>

==================================================

===== 新闻 2 =====
...
```

写入前会做一次通用的尾部裁剪（去掉页脚噪声）和 `Skip to main content` 清理。parse 类函数（`parse_news_file_generic`）则以 `===== 新闻 (\d+) =====` 为分隔符反向解析，形成「写-读」闭环。

---

## 5. 关键机制专题

### 5.1 为什么需要「抗污染」五层防御

现实问题：很多站点有 CDN/WAF（Akamai、CloudFront、Cloudflare）。它们可能**返回 HTTP 200，但页面内容是 "Access Denied" 错误页**。如果只看状态码，就会把错误页当成正常新闻存下来，污染数据。

本工程的应对是「多层防御」：

1. **URL 层**：`is_news_link` 过滤掉明显非新闻的链接；
2. **标题层**：`extract_news_content` 中 `is_error_page_title(title)` 命中则 `return None`；
3. **正文层**：正文校验 `is_error_page_content(content)`，命中则置为 `None`；
4. **合并层**：`process_link` 检测 title/content 无效，用列表页元信息覆盖；
5. **输出层**：`save_news_to_file` 再做尾部裁剪与噪声清理。

### 5.2 列表页元数据缓存回退

这是本工程最值得学习的思路：

```
列表页提取时  →  _write_meta_cache()  把 {url: {title,time,summary}} 存进 ctx.list_page_meta_cache
                                        │
详情页抓取时  →  process_link() 优先用详情页结果
                                        │
            详情页失败/被污染  →  用缓存里的 title/time/summary 兜底
```

好处：**即使详情页反爬拦截，也能用列表页已有的正确标题与摘要构造出一条完整新闻**，保证链路连续性。这就是第 2.6 节 `process_link` 中那段合并逻辑的动机。

### 5.3 多线程与锁

- 文件解析：`ThreadPoolExecutor(max_workers=min(len(input_files), 5))`；
- 详情抓取：`ThreadPoolExecutor(max_workers=10)`；
- `print_lock`：保证多个线程打印进度时不交错；
- `ctx.cache_lock`：保护 `list_page_meta_cache` 的读写。

> 只锁「共享可变状态」，不锁网络 I/O，尽量并发。

### 5.4 中文时间归一化与无年份日期推断

- `_normalize_cn_datetime()`：把 `2026年5月30日 14:00` / `2026-5-30` 统一成 `YYYY-MM-DD HH:MM`；
- `_parse_american_month_date()` 对 `"Nov 26"` 这类无年份日期，用「月份大于当前月则判为去年」的规则推断年份（新闻列表不会出现未来文章）。

---

## 6. 辅助组件

### 6.1 OutputReport.py

[OutputReport.py](OutputReport.py) 读取 `news_output_*.txt`，按域名归类到已知新闻站点，统计：

- 各站点新闻数量与占比；
- 各类错误（未知标题 / 获取失败 / 未知时间 / 无法提取内容 / 获取内容出错）及对应新闻编号；
- 「其他(非新闻网站)」的域名明细。

核心函数：`parse_news_file` → `analyze_news` → `generate_report`。`WebGrep.py` 抓取后先对原始输出跑一遍，再对去重结果跑一遍做对比。

### 6.2 ConcatNews.py

[ConcatNews.py](ConcatNews.py) 把多天历史 txt 合并：以 `===== 新闻 N =====` 为切分点提取条目，**统一重新编号**，并加上「文件来源/日期/数量」小标题，输出 `work/CONCAT_news_summary_<时间戳>.txt`。

用途：周报场景需要把一周内每天抓到的新闻拼成一个大文件再喂给大模型。

### 6.3 DeduplicateNews.py

[DeduplicateNews.py](DeduplicateNews.py) 用「**标题 + 内容**」二元组作为去重键：

```python
key = (news['title'], news['content'])
if key in seen: 记录为重复; else: 保留
```

去重后重新编号写出。它避免了同一新闻在不同 webarchive 里被多次抓到的重复问题。

### 6.4 auto_grep_analysis.py（编排脚本，非抓取核心）

[auto_grep_analysis.py](script_for_my_work/auto_grep_analysis.py) 是日常一键脚本，它把整条链路串起来：Preflight 校验 → `run_webgrep` → `run_analysis` → 重命名 → `md2pdf` → 归档。学习它可以帮助理解 `run_webgrep` **返回字典**（`output_file` / `news_count` / `failed_count` / `errors`）的用途——就是给上层编排脚本判断成败用的。

---

## 7. 端到端流程串讲

以「抓取缓存目录里所有 webarchive，只要 2026-05-30 之后的新闻」为例：

```
run_webgrep(directory="cache", after="2026-05-30")
│
├─ Preflight：目录存在？时间可解析？after ≤ before？→ 任一失败即返回
│
├─ find_webarchive_files("cache")            → 找到 N 个 .webarchive
│
├─ 【并发】extract_links_from_file(每个文件, ctx)
│     ├─ plistlib 解析 webarchive → 主 URL + HTML
│     ├─ 是列表页？→ 调 extract_list_for（sites.py 骨架/站点回调）
│     │                 └─ _write_meta_cache 把 {url:{title,time,summary}} 存入 ctx
│     └─ 收集 <a> 链接（相对路径补全）
│         → is_news_link 过滤 → valid_links
│
├─ all_links 去重
│
├─ 【并发 max=10】process_link(每个链接, ctx)
│     ├─ extract_news_content：GET 详情页 → extract_title_for/time_for/content_for
│     │     └─ is_error_page_title / is_error_page_content 检测污染
│     └─ 与 ctx.list_page_meta_cache 合并（失败/污染则回退列表页元信息）
│
├─ 时间过滤：is_news_after_time / is_news_before_time
│
├─ save_news_to_file → work/news_output_<ts>.txt
│
├─ OutputReport：生成统计报告
├─ ConcatNews（有历史 txt 时）：合并 → CONCAT_news_summary_<ts>.txt
├─ DeduplicateNews：去重 → dedup_news_output_<ts>.txt
├─ OutputReport：对去重结果再出报告
│
└─ return {"output_file":..., "news_count":..., "failed_count":..., "errors":[...]}
```

---

## 8. 如何新增一个站点

假设要支持 `example.com`，按以下步骤操作：

1. **在 `sites.py` 里写专属回调（如需要）**
   - `_example_is_news_link(url)`：判断 URL 是否新闻链接（返回 `True/False/None`）；
   - （可选）`_example_list_extract(...)`、`_example_time_extra_cb(...)` 等。

2. **定义 SiteConfig**

   ```python
   SITE_EXAMPLE = SiteConfig(
       key="example",
       domain_patterns=["example.com"],
       base_url="https://example.com",
       list_page_indicators=["example.com"],
       is_news_link_cb=_example_is_news_link,
       content_selectors=[".article-content", "article", ...],
       remove_selectors=[".nav", ".footer", ".ad", ...],
       extra={
           "title_excluded_keywords": ["Subscribe", "Log in", ...],
           "title_strategy": "substring",
           "time_extra_cb": _example_time_extra_cb,   # 视情况
           "list_extract_cb": _example_list_extract,  # 视情况
       },
   )
   ```

3. **注册进 `SITE_REGISTRY`**

   ```python
   "example": SITE_EXAMPLE,
   ```

4. **（可选）在 `WebGrep.py` 中加列表页识别分支**
   - 若该站点需要「列表页直提」，在 `extract_links_from_webarchive` 里加 `is_example_list` 判断和对应 `extract_news_from_example_list()` 包装函数。

5. **（可选）在 `OutputReport.KNOWN_NEWS_SITES` 加显示名**，让统计报告能识别它。

6. **验证**：准备一个该站点的 webarchive，运行

   ```bash
   python WebGrep.py your.webarchive
   ```

   检查 `work/news_output_*.txt` 里标题/时间/正文是否正确。

> 只有结构特别反常的站点才需要写自定义 `list_extract_cb` / `content_pre_process`；多数站点配置选择器 + 排除词就够。

---

## 9. 核心概念速查表

| 概念 | 位置 | 一句话说明 |
| --- | --- | --- |
| `ScrapeContext` | WebGrep.py | 抓取期共享状态容器（缓存 + 锁 + session） |
| `_DEFAULT_CTX` | WebGrep.py | 默认上下文，配合全局别名实现向后兼容 |
| `run_webgrep` | WebGrep.py | 抓取总编排入口，返回结果字典 |
| `extract_links_from_webarchive` | WebGrep.py | 解析 webarchive 并抽取链接/列表页新闻 |
| `is_news_link` | WebGrep.py | 通用新闻链接判定 + 站点回调 |
| `extract_news_content` | WebGrep.py | 抓取单篇详情页（标题/时间/正文） |
| `process_link` | WebGrep.py | 详情页结果与列表页元信息合并（回退逻辑） |
| `SiteConfig` | sites.py | 站点差异声明式配置 |
| `_extract_*_skeleton` | sites.py | 标题/时间/正文/列表的通用骨架 |
| `detect_site` | sites.py | 按域名路由到站点配置 |
| `extract_*_for` | sites.py | 对外统一门面 API |
| `is_error_page_title/content` | webgrep_utils.py | WAF/CDN 错误页识别 |
| `parse_time_filter` | webgrep_utils.py | 命令行时间参数解析 |
| `_parse_american_month_date` | webgrep_utils.py | 美式/无年份日期解析 |
| `_create_retry_session` | webgrep_utils.py | 带指数退避的 HTTP 会话 |
| `save_news_to_file` | webgrep_utils.py | 标准输出格式写入 |
| `list_page_meta_cache` | WebGrep.py | 列表页元信息缓存（回退数据源） |

---

## 附：学习路径建议

1. 先读 `WebGrep.py` 的 `run_webgrep`，画出 7 个阶段的流程图；
2. 再读 `sites.py` 的 `SiteConfig` 和四个骨架函数，理解「配置 + 回调」；
3. 挑一个站点（如 `electrek`，最简单）追一遍它的 `is_news_link_cb` 和 `list_extract_cb`；
4. 读 `webgrep_utils.py` 的时间解析与错误页识别；
5. 最后结合 `auto_grep_analysis.py` 看整条工作流如何被编排。

> 本工程最核心的两个思想：**用策略模式消灭站点差异带来的代码冗余**，以及**用多层回退机制保证抓取链路的鲁棒性**。
