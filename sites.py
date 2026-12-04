import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup

from webgrep_utils import (
    _parse_american_month_date,
    _parse_date_from_autonews_url_slug,
    _parse_relative_time_to_absolute,
    _extract_nottesla_row_date,
    _find_ancestor_by_attr,
    is_title_excluded,
    is_error_page_title,
    is_error_page_content,
    _extract_body_with_footer_truncation,
    _parse_news_time_str,
)


@dataclass
class SiteConfig:
    key: str
    domain_patterns: List[str] = field(default_factory=list)
    base_url: str = ""
    list_page_indicators: List[str] = field(default_factory=list)
    is_news_link_cb: Optional[Callable[[str], bool]] = None
    extract_list: Optional[Callable[[str, Any], List[Dict[str, str]]]] = None
    extract_title: Optional[Callable[[Any, str], Optional[str]]] = None
    extract_time: Optional[Callable[[Any, str], str]] = None
    extract_content: Optional[Callable[[Any, str], Optional[str]]] = None
    content_selectors: List[str] = field(default_factory=list)
    remove_selectors: List[str] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)


def _extract_title_skeleton(soup, site_config, url=None):
    excluded_keywords = site_config.extra.get("title_excluded_keywords", [])
    case_insensitive = site_config.extra.get("title_case_insensitive", False)
    title_strategy = site_config.extra.get("title_strategy", "substring")
    title_min_len = site_config.extra.get("title_min_len", 10)
    fallback_title_selectors = site_config.extra.get("title_fallback_selectors", [".article-title", ".news-title", ".title", "h1", "h2"])
    title_clean_regex = site_config.extra.get("title_clean_regex", None)

    title = None
    meta_title = soup.find("meta", property="og:title")
    if meta_title and meta_title.get("content"):
        title = meta_title["content"].strip()

    if not title:
        h1_tags = soup.find_all("h1")
        if h1_tags:
            for h1_tag in h1_tags:
                title_text = h1_tag.get_text().strip()
                excluded = False
                if excluded_keywords:
                    if is_title_excluded(
                        title_text,
                        excluded_keywords,
                        case_insensitive=case_insensitive,
                        strategy=title_strategy,
                    ):
                        excluded = True
                if not excluded and title_text and len(title_text) > title_min_len:
                    title = title_text
                    break

    if not title:
        for selector in fallback_title_selectors:
            title_elem = soup.select_one(selector)
            if title_elem:
                title_text = title_elem.get_text().strip()
                if excluded_keywords:
                    if is_title_excluded(
                        title_text,
                        excluded_keywords,
                        case_insensitive=case_insensitive,
                        strategy=title_strategy,
                    ):
                        continue
                if title_text and len(title_text) > 5:
                    title = title_text
                    break

    if title and title_clean_regex:
        for pattern, repl in title_clean_regex:
            title = re.sub(pattern, repl, title, flags=re.I).strip()

    if title and is_error_page_title(title):
        return None

    return title or None


def _extract_time_skeleton(soup, site_config, url=None):
    news_time = "未知时间"
    time_text_replace = site_config.extra.get("time_text_replace", [])

    meta_time_selectors = ["article:published_time", "og:article:published_time"]
    for meta_prop in meta_time_selectors:
        meta_time = soup.find("meta", property=meta_prop)
        if meta_time and meta_time.get("content"):
            time_text = meta_time["content"].strip()
            try:
                dt = datetime.fromisoformat(time_text.replace("Z", "+00:00"))
                news_time = dt.strftime("%Y-%m-%d %H:%M")
                break
            except Exception:
                pass
    if news_time != "未知时间":
        return news_time

    time_tag = soup.find("time")
    if time_tag:
        datetime_attr = time_tag.get("datetime")
        if datetime_attr:
            try:
                dt = datetime.fromisoformat(datetime_attr.replace("Z", "+00:00"))
                news_time = dt.strftime("%Y-%m-%d %H:%M")
            except Exception:
                pass
        if news_time == "未知时间":
            time_text = time_tag.get_text().strip()
            if time_text:
                cleaned = time_text
                for old, new in time_text_replace:
                    cleaned = cleaned.replace(old, new)
                parsed = _parse_american_month_date(cleaned)
                if parsed:
                    news_time = parsed
                elif time_text and re.search(r"\d{4}", time_text):
                    news_time = time_text
    if news_time != "未知时间":
        return news_time

    extra_time_cb = site_config.extra.get("time_extra_cb", None)
    if extra_time_cb:
        found = extra_time_cb(soup, news_time)
        if found and found != "未知时间":
            return found

    for cls in site_config.extra.get("time_scan_classes", ["meta", "date", "time", "author", "byline", "published"]):
        for el in soup.find_all(class_=re.compile(cls, re.I)):
            text = el.get_text(" ", strip=True)
            if text and len(text) < 80:
                cleaned = text
                for old, new in time_text_replace:
                    cleaned = cleaned.replace(old, new)
                cleaned = re.sub(r"\s+", " ", cleaned)
                parsed = _parse_american_month_date(cleaned)
                if parsed:
                    news_time = parsed
                    break
                if "ago" in text.lower() or re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b", text, re.I):
                    news_time = text
                    break
        if news_time != "未知时间":
            break
    if news_time != "未知时间":
        return news_time

    url_date_cb = site_config.extra.get("time_url_cb", None)
    if url_date_cb:
        d = url_date_cb(url)
        if d:
            news_time = d
            return news_time

    html_content_str = str(soup)
    date_match = re.search(r"(\d{4}-\d{2}-\d{2}[T\s]\d{1,2}:\d{1,2}:\d{1,2})", html_content_str)
    if date_match:
        time_str = date_match.group(1)
        time_formats = ["%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"]
        for fmt in time_formats:
            try:
                dt = datetime.strptime(time_str, fmt)
                news_time = dt.strftime("%Y-%m-%d %H:%M")
                break
            except Exception:
                continue
        return news_time

    return news_time


def _extract_content_skeleton(soup, site_config, url=None):
    content = None
    content_selectors = site_config.content_selectors or [
        ".article-content", ".content", ".article-body",
        ".news-content", ".post-content", "#content",
        "#article-content", "article", ".main-content",
        ".entry-content",
    ]
    remove_selectors = site_config.remove_selectors or [
        ".nav", ".navigation", ".header", ".footer",
        ".sidebar", ".related", ".recommend", ".tags",
        ".author-info", ".share", ".comment", ".ad",
        "#footer", "#header", "#nav", "#sidebar",
    ]
    min_content_len = site_config.extra.get("content_min_len", 100)
    pre_process_cb = site_config.extra.get("content_pre_process", None)

    if pre_process_cb:
        pre_result = pre_process_cb(soup, url)
        if pre_result:
            return pre_result

    for selector in content_selectors:
        content_elem = soup.select_one(selector)
        if content_elem:
            for script in content_elem(["script", "style"]):
                script.extract()

            work = BeautifulSoup(str(content_elem), "html.parser").find() or content_elem
            for remove_selector in remove_selectors:
                for elem in work.select(remove_selector):
                    elem.extract()

            raw = work.get_text(separator="\n").strip()

            post_process_cb = site_config.extra.get("content_post_process", None)
            if post_process_cb:
                processed = post_process_cb(raw)
                if processed is not None:
                    raw = processed

            if raw and len(raw) > min_content_len:
                content = raw
                break

    if not content:
        body = soup.find("body")
        if body:
            for script in body(["script", "style"]):
                script.extract()
            content = body.get_text(separator="\n").strip()

    if content:
        content = re.sub(r"\s+", " ", content).strip()
        if len(content) < 50:
            content = None
        elif is_error_page_content(content):
            content = None
    return content


def _extract_list_skeleton(html_content, site_config, time_filter=None):
    soup = BeautifulSoup(html_content, "html.parser")
    news_list = []
    seen_urls = set()
    base_url = site_config.base_url

    excluded_keywords = site_config.extra.get("list_title_excluded_keywords", [])
    case_insensitive = site_config.extra.get("list_title_case_insensitive", False)
    title_strategy = site_config.extra.get("list_title_strategy", "substring")
    is_news_link_cb = site_config.is_news_link_cb
    list_extract_cb = site_config.extra.get("list_extract_cb", None)

    if list_extract_cb:
        return list_extract_cb(soup, base_url, seen_urls, excluded_keywords, case_insensitive, title_strategy, is_news_link_cb, time_filter)

    item_selectors = site_config.extra.get("list_item_selectors", ["article"])
    link_selector = site_config.extra.get("list_link_selector", None)
    per_item_cb = site_config.extra.get("list_per_item_cb", None)

    items = []
    for sel in item_selectors:
        items.extend(soup.select(sel))

    for index, item in enumerate(items, 1):
        try:
            link_tag = None
            if link_selector:
                link_tag = item.select_one(link_selector) if hasattr(item, "select_one") else None
                if not link_tag and item.name == "a" and item.get("href"):
                    link_tag = item
            else:
                if item.name == "a" and item.get("href"):
                    link_tag = item
                else:
                    link_tag = item.find("a", href=True)
            if not link_tag:
                continue

            url = link_tag.get("href", "").strip()
            url = url.strip('"').strip("'")
            if not url:
                continue

            if url.startswith("//"):
                url = "https:" + url
            elif url.startswith("/"):
                if base_url:
                    url = base_url.rstrip("/") + url
            elif not url.startswith("http"):
                continue

            if is_news_link_cb and not is_news_link_cb(url):
                continue

            if url in seen_urls:
                continue
            seen_urls.add(url)

            if per_item_cb:
                result = per_item_cb(item, link_tag, url, base_url, index, len(items), excluded_keywords, case_insensitive, title_strategy)
                if result is None:
                    continue
                title, news_time, summary = result
            else:
                title = link_tag.get_text().strip()
                if excluded_keywords and is_title_excluded(
                    title,
                    excluded_keywords,
                    case_insensitive=case_insensitive,
                    strategy=title_strategy,
                ):
                    continue
                if len(title) < 10:
                    continue
                news_time = "未知时间"
                summary = ""

            news_list.append({
                "title": title or "未知标题",
                "time": news_time,
                "url": url,
                "content": summary or "无摘要",
            })
        except Exception:
            continue

    return news_list


def _is_autohome_news_link(url):
    url_lower = url.lower()
    if url_lower.startswith("data:"):
        return False
    if re.search(r"/news/\d{6}/\d+\.html", url_lower):
        return True
    if re.search(r"/news/\d+/?$", url_lower):
        return False
    if re.search(r"/\d+/\d+/\d+/", url_lower):
        return False
    for path in ["/bestauto/", "/chejiahao/", "/v.", "/hangye/list/"]:
        if path in url_lower:
            return False
    if re.search(r"/news/\d{6}/\d+\.html", url_lower):
        return True
    return False


def _autohome_list_extract(soup, base_url, seen_urls, excluded_keywords, case_insensitive, title_strategy, is_news_link_cb, time_filter):
    autohome_excluded = [
        "发布作品", "找论坛", "登录", "注册", "更多",
        "移动App", "触屏版", "小程序", "i车商", "本地服务",
        "下载App", "选择城市", "搜索", "点赞", "评论",
        "收藏", "分享", "问编辑", "当前位置", "首页",
        "车闻中心", "人物对话", "正文", "关注", "原创",
        "浏览", "所有标签", "试试其他标签", "商业模式",
        "新车预告", "整车", "企业/品牌事件", "海外售价",
        "生产研发", "企业财报", "企业营收", "配置/售价调整",
        "行业视角",
    ]
    news_list = []
    all_li = soup.find_all("li")
    news_items = [li for li in all_li if li.find("h2")]
    for item in news_items:
        try:
            h2_tag = item.find("h2")
            if not h2_tag:
                continue
            link_tag = h2_tag.find("a", href=True)
            if not link_tag:
                continue
            url = link_tag["href"]
            if url.startswith("//"):
                url = "https:" + url
            elif not url.startswith("http"):
                continue
            if not re.search(r"/news/\d{6}/\d+\.html", url):
                continue
            if url in seen_urls:
                continue
            seen_urls.add(url)
            title = link_tag.get_text().strip()
            if is_title_excluded(title, autohome_excluded, case_insensitive=False, strategy="substring"):
                continue
            if len(title) < 10:
                continue
            summary = ""
            p_tag = item.find("p")
            if p_tag:
                summary = p_tag.get_text().strip()
            news_time = "未知时间"
            if p_tag:
                date_match = re.search(r"(\d{4}年\d{1,2}月\d{1,2}日)", summary)
                if date_match:
                    news_time = date_match.group(1)
            news_list.append({
                "title": title or "未知标题",
                "time": news_time,
                "url": url,
                "content": summary or "无摘要",
            })
        except Exception:
            continue
    return news_list


def _autonews_is_news_link(url):
    url_lower = url.lower()
    if url_lower.startswith("data:"):
        return False
    if "autonews.com" not in url_lower:
        return None
    if re.search(r"[?&]page=", url_lower):
        return False
    if "?" in url_lower and not re.search(r"[?&](ref|share|fbclid|utm_source)=", url_lower):
        return False
    if "/download" in url_lower or "/pdf" in url_lower or "/excel" in url_lower:
        return False
    if "/top-150" in url_lower or "/data-center" in url_lower:
        return False
    if re.search(r"/news/?$", url_lower) or re.search(r"/events/?$", url_lower):
        return False
    if re.search(r"/an[a-z]*-", url_lower):
        return True
    if re.search(r"-\d{4}/$", url_lower):
        return True
    if re.search(r"/news/\d+/", url_lower):
        return True
    if "congress" in url_lower:
        return True
    return False


def _autonews_list_extract(soup, base_url, seen_urls, excluded_keywords, case_insensitive, title_strategy, is_news_link_cb, time_filter):
    autonews_excluded = [
        "Subscribe", "Log in", "Sign up", "Menu", "Search",
        "Topics", "Industries", "Companies", "Opinion", "Data",
        "Subscribe to Automotive News", "Newsletter", "Follow us",
        "Most Read", "Most Emailed",
        "Top 150 Dealership Groups",
        "Download", "PDF", "Excel",
    ]
    news_list = []
    all_links = soup.find_all("a", href=True)
    news_links = [a for a in all_links if "story" in " ".join(a.get("class", []))]
    for index, link_tag in enumerate(news_links, 1):
        try:
            url = link_tag["href"]
            if url.startswith("//"):
                url = "https:" + url
            elif not url.startswith("http"):
                url = "https://www.autonews.com" + url
            if url in seen_urls:
                continue
            seen_urls.add(url)
            title = link_tag.get_text().strip()
            if is_title_excluded(title, autonews_excluded, case_insensitive=True, strategy="substring"):
                continue
            if len(title) < 10:
                continue
            summary = ""
            parent = link_tag.parent
            if parent:
                p_tags = parent.find_all("p")
                for p_tag in p_tags:
                    text = p_tag.get_text().strip()
                    if text and len(text) > 20 and not any(kw in text.lower() for kw in ["subscribe", "log in", "sign up", "menu", "search", "topics", "industries", "companies", "opinion", "data", "trending", "latest", "most read", "most emailed"]):
                        summary = text
                        break
                if not summary:
                    siblings = parent.find_next_siblings()
                    for sibling in siblings:
                        p_tags = sibling.find_all("p")
                        for p_tag in p_tags:
                            text = p_tag.get_text().strip()
                            if text and len(text) > 20 and not any(kw in text.lower() for kw in ["subscribe", "log in", "sign up", "menu", "search", "topics", "industries", "companies", "opinion", "data", "trending", "latest", "most read", "most emailed"]):
                                summary = text
                                break
                        if summary:
                            break
                if not summary:
                    grandparent = parent.parent
                    if grandparent:
                        all_p_tags = grandparent.find_all("p")
                        for p_tag in all_p_tags:
                            text = p_tag.get_text().strip()
                            if text and len(text) > 20 and not any(kw in text.lower() for kw in ["subscribe", "log in", "sign up", "menu", "search", "topics", "industries", "companies", "opinion", "data", "trending", "latest", "most read", "most emailed"]):
                                summary = text
                                break
            news_time = "未知时间"
            if parent and news_time == "未知时间":
                time_elem = parent.find("time")
                if time_elem:
                    datetime_attr = time_elem.get("datetime")
                    if datetime_attr:
                        try:
                            dt = datetime.fromisoformat(datetime_attr.replace("Z", "+00:00"))
                            news_time = dt.strftime("%Y-%m-%d %H:%M")
                        except Exception:
                            pass
                    if news_time == "未知时间":
                        parsed = _parse_american_month_date(time_elem.get_text()) or time_elem.get_text().strip()
                        if parsed and parsed != "未知时间":
                            news_time = parsed
            if parent and news_time == "未知时间":
                for sibling in parent.find_next_siblings():
                    time_elem = sibling.find("time")
                    if time_elem:
                        datetime_attr = time_elem.get("datetime")
                        if datetime_attr:
                            try:
                                dt = datetime.fromisoformat(datetime_attr.replace("Z", "+00:00"))
                                news_time = dt.strftime("%Y-%m-%d %H:%M")
                            except Exception:
                                pass
                        if news_time == "未知时间":
                            parsed = _parse_american_month_date(time_elem.get_text()) or time_elem.get_text().strip()
                            if parsed and parsed != "未知时间":
                                news_time = parsed
                        break
            if parent and news_time == "未知时间":
                for elem in parent.find_all(class_=re.compile(r"time|date", re.I)):
                    text = elem.get_text().strip()
                    if text and re.search(r"\d{4}", text):
                        parsed = _parse_american_month_date(text)
                        news_time = parsed or text
                        break
            if news_time == "未知时间":
                story_card = _find_ancestor_by_attr(link_tag, "data-testid", "story", max_levels=10)
                if story_card:
                    candidate_texts = []
                    for el in story_card.find_all("div", class_=re.compile(r"u-whitespace-nowrap|u-font-secondary")):
                        txt = el.get_text(" ", strip=True)
                        if txt and re.search(r"\d{4}", txt):
                            candidate_texts.append(txt)
                    if not candidate_texts:
                        for s in story_card.find_all(string=re.compile(r"\d{4}")):
                            candidate_texts.append(str(s))
                    for ct in candidate_texts:
                        parsed = _parse_american_month_date(ct)
                        if parsed:
                            news_time = parsed
                            break
            if news_time == "未知时间":
                slug_date = _parse_date_from_autonews_url_slug(url)
                if slug_date:
                    news_time = slug_date
            news_list.append({
                "title": title or "未知标题",
                "time": news_time,
                "url": url,
                "content": summary or "无摘要",
            })
        except Exception:
            continue
    if not news_list:
        for heading_tag in soup.find_all(["h2", "h3"]):
            try:
                link_tag = heading_tag.find("a", href=True)
                if not link_tag:
                    parent = heading_tag.parent
                    if parent:
                        link_tag = parent.find("a", href=True)
                if not link_tag:
                    siblings = heading_tag.find_next_siblings()
                    for sibling in siblings:
                        link_tag = sibling.find("a", href=True)
                        if link_tag:
                            break
                if not link_tag:
                    continue
                url = link_tag["href"]
                if url.startswith("//"):
                    url = "https:" + url
                elif url.startswith("/"):
                    url = "https://www.autonews.com" + url
                elif not url.startswith("http"):
                    continue
                has_news_path = "/news/" in url
                has_article_id = bool(re.search(r"/an[a-z]*-", url))
                if not has_news_path and not has_article_id:
                    continue
                if url.endswith("/news/") or url.endswith("/news"):
                    continue
                if re.search(r"[?&]page=", url):
                    continue
                if has_news_path and not has_article_id:
                    if not re.search(r"/news/\d+/", url) and not re.search(r"/news/[a-z0-9-]+", url):
                        continue
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                title = link_tag.get_text().strip()
                if any(keyword.lower() in title.lower() for keyword in autonews_excluded):
                    continue
                if len(title) < 10:
                    continue
                summary = ""
                parent = heading_tag.parent
                if parent:
                    p_tags = parent.find_all("p")
                    for p_tag in p_tags:
                        text = p_tag.get_text().strip()
                        if text and len(text) > 20:
                            summary = text
                            break
                news_time = "未知时间"
                if parent:
                    time_elem = parent.find("time")
                    if time_elem:
                        datetime_attr = time_elem.get("datetime")
                        if datetime_attr:
                            try:
                                dt = datetime.fromisoformat(datetime_attr.replace("Z", "+00:00"))
                                news_time = dt.strftime("%Y-%m-%d %H:%M")
                            except Exception:
                                pass
                        if news_time == "未知时间":
                            news_time = time_elem.get_text().strip()
                    else:
                        for elem in parent.find_all(class_=re.compile(r"time|date", re.I)):
                            text = elem.get_text().strip()
                            if text and re.search(r"\d{4}", text):
                                news_time = text
                                break
                news_list.append({
                    "title": title or "未知标题",
                    "time": news_time,
                    "url": url,
                    "content": summary or "无摘要",
                })
            except Exception:
                continue
    return news_list


def _electrek_is_news_link(url):
    url_lower = url.lower()
    if url_lower.startswith("data:"):
        return False
    if "electrek.co" not in url_lower:
        return None
    url_path = url_lower.split("?")[0].split("#")[0]
    if re.search(r"/\d{4}/\d{2}/\d{2}/[a-z0-9-]+/?$", url_path):
        return True
    for path in ["/guides/", "/page/", "/author/", "/about/", "/contact/", "/advertise/", "/privacy/", "/terms/", "/category/", "/tag/"]:
        if path in url_lower:
            return False
    return False


def _electrek_list_extract(soup, base_url, seen_urls, excluded_keywords, case_insensitive, title_strategy, is_news_link_cb, time_filter):
    electrek_excluded = [
        "Subscribe", "Log in", "Sign up", "Menu", "Search",
        "About", "Contact", "Advertise", "Privacy", "Terms",
        "Newsletter", "Follow us", "Most Popular", "Guides",
        "Download", "Podcast",
    ]
    news_list = []
    articles = soup.find_all("article")
    for index, article in enumerate(articles, 1):
        try:
            link_tag = article.find("a", class_="article__title-link")
            if not link_tag:
                continue
            url = link_tag["href"]
            url = url.strip('"').strip("'")
            if url.startswith("//"):
                url = "https:" + url
            elif not url.startswith("http"):
                if url.startswith("/"):
                    url = "https://electrek.co" + url
                else:
                    continue
            if url in seen_urls:
                continue
            seen_urls.add(url)
            title = link_tag.get_text().strip()
            if is_title_excluded(
                title,
                electrek_excluded,
                case_insensitive=True,
                strategy="exact_or_short_substring",
                short_title_max_len=30,
                short_title_extra=5,
            ):
                continue
            if len(title) < 10:
                continue
            news_time = "未知时间"
            time_elem = article.find("span", class_="meta__post-date")
            if time_elem:
                news_time = time_elem.get_text().strip()
            if news_time == "未知时间" or "ago" in news_time.lower():
                date_match = re.search(r"/(\d{4})/(\d{2})/(\d{2})/", url)
                if date_match:
                    news_time = f"{date_match.group(1)}-{date_match.group(2)}-{date_match.group(3)}"
            summary = ""
            excerpt_elem = article.find("p", class_="article__excerpt")
            if excerpt_elem:
                summary = excerpt_elem.get_text().strip()
            news_list.append({
                "title": title or "未知标题",
                "time": news_time,
                "url": url,
                "content": summary or "无摘要",
            })
        except Exception:
            continue
    return news_list


def _electrek_url_date_cb(url):
    date_match = re.search(r"/(\d{4})/(\d{2})/(\d{2})/", url.lower() if url else "")
    if date_match:
        return f"{date_match.group(1)}-{date_match.group(2)}-{date_match.group(3)}"
    return None


def _automotive_messefrankfurt_is_news_link(url):
    url_lower = url.lower()
    if url_lower.startswith("data:"):
        return False
    if "automotive.messefrankfurt.com" not in url_lower:
        return None
    url_path = url_lower.split("?")[0].split("#")[0]
    if "/news-insights/newsroom/" in url_path and (url_path.endswith(".html") or re.search(r"/news-insights/newsroom/[^/]+/?$", url_path)):
        return True
    return False


def _automotive_messefrankfurt_list_extract(soup, base_url, seen_urls, excluded_keywords, case_insensitive, title_strategy, is_news_link_cb, time_filter):
    news_list = []
    items = soup.select('div.m-blogroll-item[data-t-name="BlogrollItem"]')
    for index, item in enumerate(items, 1):
        try:
            link_tag = item.find("a", class_="a-link", href=True)
            if not link_tag:
                continue
            url = link_tag.get("href", "").strip()
            if not url:
                continue
            if url.startswith("//"):
                url = "https:" + url
            elif url.startswith("/"):
                url = "https://automotive.messefrankfurt.com" + url
            if url in seen_urls:
                continue
            seen_urls.add(url)
            title = ""
            h3 = item.find("h3", class_="m-blogroll-item__title")
            if h3:
                spans = h3.find_all("span")
                title_candidates = []
                for span in spans:
                    classes = span.get("class", []) or []
                    if "m-blogroll-item__badge--language" in classes:
                        continue
                    text = span.get_text(" ", strip=True)
                    if text:
                        title_candidates.append(text)
                if title_candidates:
                    title = title_candidates[-1].strip()
                else:
                    title = h3.get_text(" ", strip=True)
            news_time = "未知时间"
            pretitle = item.find("div", class_="m-blogroll-item__pretitle")
            if pretitle:
                first_span = pretitle.find("span")
                if first_span:
                    date_text = first_span.get_text(" ", strip=True)
                    if date_text:
                        parsed = None
                        for fmt in ("%d %b %Y", "%d %B %Y"):
                            try:
                                parsed = datetime.strptime(date_text, fmt)
                                break
                            except ValueError:
                                continue
                        if parsed:
                            news_time = parsed.strftime("%Y-%m-%d")
                        else:
                            news_time = date_text
            summary = ""
            desc = item.find("p", class_="m-blogroll-item__description")
            if desc:
                summary = desc.get_text(" ", strip=True)
            news_list.append({
                "title": title or "未知标题",
                "time": news_time,
                "url": url,
                "content": summary or "无摘要",
            })
        except Exception:
            continue
    return news_list


def _insideevs_is_news_link(url):
    url_lower = url.lower()
    if url_lower.startswith("data:"):
        return False
    if "insideevs.com" not in url_lower:
        return None
    url_path = url_lower.split("?")[0].split("#")[0]
    if re.search(r"/news/\d+/[a-z0-9-]+/?$", url_path):
        return True
    for path in ["/info/", "/reviews/", "/features/", "/topic/", "/category/", "/photos/", "/videos/", "/podcasts/", "/author/"]:
        if path in url_lower:
            return False
    return False


def _insideevs_list_extract(soup, base_url, seen_urls, excluded_keywords, case_insensitive, title_strategy, is_news_link_cb, time_filter):
    insideevs_excluded = [
        "Subscribe", "Log in", "Sign up", "Menu", "Search",
        "About", "Contact", "Advertise", "Privacy", "Terms",
        "Newsletter", "Follow us", "Most Popular", "Guides",
        "Download", "Podcast", "Featured News", "Videos",
        "Photos", "Best EVs", "Reviews", "Features",
    ]
    news_list = []
    articles = soup.find_all("article")
    for index, article in enumerate(articles, 1):
        try:
            heading = article.find("h2") or article.find("h3")
            if not heading:
                continue
            link_tag = heading.find("a", href=True)
            if not link_tag:
                continue
            url = link_tag["href"]
            url = url.strip('"').strip("'")
            if url.startswith("//"):
                url = "https:" + url
            elif not url.startswith("http"):
                if url.startswith("/"):
                    url = "https://insideevs.com" + url
                else:
                    continue
            if url in seen_urls:
                continue
            seen_urls.add(url)
            title = link_tag.get_text().strip()
            if is_title_excluded(
                title,
                insideevs_excluded,
                case_insensitive=True,
                strategy="exact_or_short_substring",
                short_title_max_len=30,
                short_title_extra=5,
            ):
                continue
            if len(title) < 10:
                continue
            news_time = "未知时间"
            time_elem = article.find("time")
            if time_elem:
                datetime_attr = time_elem.get("datetime")
                if datetime_attr:
                    try:
                        dt = datetime.fromisoformat(datetime_attr.replace("Z", "+00:00"))
                        news_time = dt.strftime("%Y-%m-%d %H:%M")
                    except Exception:
                        pass
                if news_time == "未知时间":
                    raw_time = time_elem.get_text().strip()
                    if raw_time:
                        parsed = _parse_american_month_date(raw_time)
                        if parsed:
                            news_time = parsed
                        else:
                            rel_str, _ = _parse_relative_time_to_absolute(raw_time)
                            news_time = rel_str or raw_time
            if news_time == "未知时间":
                for cls in ["meta", "date", "time"]:
                    for el in article.find_all(class_=re.compile(r"\b" + cls + r"\b", re.I)):
                        text = el.get_text(" ", strip=True)
                        if text and ("ago" in text.lower() or re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", text, re.I)):
                            parsed = _parse_american_month_date(text)
                            if parsed:
                                news_time = parsed
                            else:
                                rel_str, _ = _parse_relative_time_to_absolute(text)
                                news_time = rel_str or text
                            break
                    if news_time != "未知时间":
                        break
            summary = ""
            all_links = article.find_all("a", href=True)
            for a in all_links:
                if a is link_tag:
                    continue
                txt = a.get_text(" ", strip=True)
                if txt and len(txt) > 30 and not txt.startswith("By"):
                    summary = txt
                    break
            if not summary:
                for p in article.find_all(["p", "span", "div"]):
                    text = p.get_text(" ", strip=True)
                    if text and len(text) > 40:
                        classes = " ".join(p.get("class", []))
                        if "author" in classes.lower():
                            continue
                        summary = text
                        break
            news_list.append({
                "title": title or "未知标题",
                "time": news_time,
                "url": url,
                "content": summary or "无摘要",
            })
        except Exception:
            continue
    return news_list


def _nottesla_is_news_link(url):
    url_lower = url.lower()
    if url_lower.startswith("data:"):
        return False
    if "notateslaapp.com" not in url_lower:
        return None
    url_path = url_lower.split("?")[0].split("#")[0]
    if re.search(r"/news/\d+/[a-z0-9-]+/?$", url_path):
        return True
    if re.search(r"/software-updates/version/[^/]+/release-notes/?$", url_path):
        return True
    for path in ["/about", "/contact-us", "/privacy-policy", "/sponsor", "/rss", "/tesla-newsletter", "/dashboard", "/community/"]:
        if path in url_lower:
            return False
    return False


def _nottesla_list_extract(soup, base_url, seen_urls, excluded_keywords, case_insensitive, title_strategy, is_news_link_cb, time_filter):
    nottesla_excluded = [
        "Subscribe", "Log in", "Sign up", "Menu", "Search",
        "About", "Contact", "Advertise", "Privacy", "Terms",
        "Newsletter", "Follow us", "Most Popular", "Guides",
        "Download", "Podcast", "Featured News", "Videos",
        "Photos", "Reviews", "Features",
    ]
    news_list = []
    card_selectors = [
        ".card", ".card-featured", ".carousel-card", ".carousel-card-side", ".carousel-card-square",
        ".news-card", ".news-card--standard", ".news-card--featured",
        ".top-news-item",
    ]
    cards = []
    for sel in card_selectors:
        cards.extend(soup.select(sel))
    for index, card in enumerate(cards, 1):
        try:
            link_tag = None
            if card.name == "a" and card.get("href"):
                link_tag = card
            else:
                link_tag = card.find("a", href=True)
            if not link_tag:
                continue
            url = link_tag["href"]
            url = url.strip('"').strip("'")
            if url.startswith("//"):
                url = "https:" + url
            elif not url.startswith("http"):
                if url.startswith("/"):
                    url = "https://www.notateslaapp.com" + url
                else:
                    continue
            if not (re.search(r"/news/\d+/", url) or re.search(r"/software-updates/version/[^/]+/release-notes/?$", url)):
                continue
            if url in seen_urls:
                continue
            seen_urls.add(url)
            title = None
            h1 = card.find("h1")
            if h1:
                title = h1.get_text(" ", strip=True)
            if not title:
                h3 = card.find("h3")
                if h3:
                    title = h3.get_text(" ", strip=True)
            if not title:
                h2 = card.find("h2")
                if h2:
                    title = h2.get_text(" ", strip=True)
            if not title:
                headline = card.find(class_=re.compile(r"card-headline__content|card-featured__content", re.I))
                if headline:
                    t = headline.get_text(" ", strip=True)
                    cleaned = re.sub(r"^[A-Z][A-Z0-9/\s]+\s+", "", t)
                    cleaned = re.sub(r"\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2}(,\s*\d{4})?\s*$", "", cleaned, flags=re.I)
                    cleaned = cleaned.strip()
                    if cleaned and len(cleaned) >= max(8, len(t) / 2):
                        title = cleaned
            if not title:
                img = card.find("img", alt=True)
                if img and img.get("alt"):
                    t = img["alt"].strip()
                    if t and len(t) > 5:
                        title = t
            if not title:
                title = link_tag.get_text(" ", strip=True)
                if title:
                    title = re.sub(r"^[A-Z][A-Z0-9/\s]+\s+", "", title)
                    title = re.sub(r"\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2}(,\s*\d{4})?\s*$", "", title, flags=re.I)
                    title = title.strip()
            if is_title_excluded(
                title,
                nottesla_excluded,
                case_insensitive=True,
                strategy="exact_or_short_substring",
                short_title_max_len=30,
                short_title_extra=5,
            ):
                continue
            if len(title) < 10:
                continue
            news_time = "未知时间"
            meta_class_re = re.compile(
                r"card-meta|news-card__date|news-card__meta|top-news-item__time|date|time",
                re.I,
            )
            meta_elem = card.find(class_=meta_class_re)
            if meta_elem:
                raw_time = meta_elem.get_text(" ", strip=True)
                if raw_time:
                    parsed = _parse_american_month_date(raw_time)
                    if not parsed and re.match(r"^[A-Z][a-z]{2,8}\s+\d{1,2}$", raw_time.strip()):
                        fixed = f"{raw_time.strip()}, {datetime.now().year}"
                        parsed = _parse_american_month_date(fixed)
                    if not parsed:
                        rel_str, _ = _parse_relative_time_to_absolute(raw_time)
                        if rel_str:
                            parsed = rel_str
                    if parsed:
                        news_time = parsed
                    elif "ago" in raw_time.lower() or re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", raw_time, re.I):
                        news_time = raw_time
            if news_time == "未知时间":
                for el in card.find_all(["div", "span", "p", "time"], class_=meta_class_re):
                    text = el.get_text(" ", strip=True)
                    if text and len(text) < 60:
                        parsed = _parse_american_month_date(text)
                        if not parsed and re.match(r"^[A-Z][a-z]{2,8}\s+\d{1,2}$", text.strip()):
                            fixed = f"{text.strip()}, {datetime.now().year}"
                            parsed = _parse_american_month_date(fixed)
                        if not parsed:
                            rel_str, _ = _parse_relative_time_to_absolute(text)
                            if rel_str:
                                parsed = rel_str
                        if parsed:
                            news_time = parsed
                            break
                        if re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b", text, re.I):
                            news_time = text
                            break
            if news_time in ("未知时间", ""):
                row_date = _extract_nottesla_row_date(card)
                if row_date:
                    news_time = row_date
            elif not re.match(r"^\d{4}-\d{2}-\d{2}", news_time):
                row_date = _extract_nottesla_row_date(card)
                if row_date:
                    rel_str, _ = _parse_relative_time_to_absolute(news_time)
                    if rel_str:
                        news_time = rel_str
                    else:
                        news_time = row_date
            summary = ""
            summary_source = card.find(class_=re.compile(r"subhead|subtitle|description|excerpt|summary|lede|dek", re.I))
            if summary_source:
                st = summary_source.get_text(" ", strip=True)
                if st and 20 < len(st) < 500:
                    cleaned = re.sub(r"^[A-Z][A-Z0-9/\s]+\s+", "", st)
                    cleaned = re.sub(r"\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2}(,\s*\d{4})?\s*$", "", cleaned, flags=re.I)
                    cleaned = cleaned.strip()
                    if len(cleaned) >= max(10, len(st) / 2):
                        summary = cleaned
            news_list.append({
                "title": title or "未知标题",
                "time": news_time,
                "url": url,
                "content": summary or "无摘要",
            })
        except Exception:
            continue
    return news_list


def _nottesla_time_extra_cb(soup, current_news_time):
    news_time = current_news_time
    if news_time == "未知时间":
        date_elem = soup.find(class_=re.compile(r"mod-article__attribution__date|article-date|post-date|published", re.I))
        if date_elem:
            time_text = date_elem.get_text(" ", strip=True)
            if time_text:
                parsed = _parse_american_month_date(time_text)
                if parsed:
                    news_time = parsed
                elif "ago" in time_text.lower() or re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", time_text, re.I):
                    news_time = time_text
    if news_time == "未知时间":
        overview_texts = []
        for sel in [".mod-release-notes", ".mod-update-overview", ".mod-update-features"]:
            for el in soup.select(sel):
                overview_texts.append(el.get_text(" ", strip=True))
        combined_text = "\n".join(overview_texts)
        if combined_text:
            date_match = re.search(
                r"Release\s+Date\s+((?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+\d{1,2},?\s*\d{4})",
                combined_text, re.I,
            )
            if date_match:
                release_date_text = date_match.group(1).strip()
                parsed = _parse_american_month_date(release_date_text)
                if not parsed and re.match(r"^[A-Z][a-z]{2,8}\.?\s+\d{1,2}$", release_date_text):
                    parsed = _parse_american_month_date(f"{release_date_text}, {datetime.now().year}")
                if parsed:
                    news_time = parsed
            if news_time == "未知时间":
                loose_date = re.search(
                    r"((?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+\d{1,2},?\s*\d{4})",
                    combined_text, re.I,
                )
                if loose_date:
                    parsed = _parse_american_month_date(loose_date.group(1))
                    if parsed:
                        news_time = parsed
    if news_time == "未知时间":
        feature_elems = soup.select(
            ".mod-update-overview-feature-description, .mod-update-overview-feature-details, .mod-update-feature-description, .mod-update-feature-details",
        )
        for s in feature_elems:
            st = s.get_text(" ", strip=True)
            if st and re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", st, re.I):
                parsed = _parse_american_month_date(st)
                if parsed:
                    news_time = parsed
                    break
    return news_time if news_time != "未知时间" else None


def _nottesla_content_pre_process(soup, url):
    release_notes_url = bool(re.search(r"/software-updates/version/[^/]+/release-notes/?$", url.lower() if url else ""))
    if not release_notes_url:
        return None
    parts = []
    overview = soup.select_one(".mod-release-notes") or soup.select_one(".mod-update-overview")
    if overview:
        for script in overview(["script", "style"]):
            script.extract()
        remove_selectors_top = [
            '[class*="stats-overview"]', ".mod-no-padding",
            ".button-container", ".section-footer-details",
            ".mod-update-overview-feature-icon", ".sticky-sidebar-X",
            ".mod-list-versions", '[class*="-nav"]',
        ]
        work = BeautifulSoup(str(overview), "html.parser").find() or overview
        for rs in remove_selectors_top:
            for elem in work.select(rs):
                elem.extract()
        t = work.get_text(separator="\n").strip()
        if t and len(t) > 30:
            parts.append(t)
    features_text = []
    for feat in soup.select(".col-bc > .mod-update-feature, .mod-update-feature"):
        feat_work = BeautifulSoup(str(feat), "html.parser").find() or feat
        for script in feat_work(["script", "style"]):
            script.extract()
        for rs in [
            ".mod-stats-overview-horizontal", ".mod-update-feature-requirements",
            ".mod-update-feature-image", ".mod-update-feature-section-1",
            ".requirement-name-feature", ".requirements-features",
            ".mod-update-feature-requirement", ".mod-update-feature-requirement-label",
            ".mod-update-feature-requirement-name", '[class*="-image"]',
        ]:
            for elem in feat_work.select(rs):
                elem.extract()
        ft = feat_work.get_text(separator="\n").strip()
        if ft and len(ft) > 120:
            features_text.append(ft)
    if features_text:
        parts.append("\n\n".join(features_text))
    if parts:
        content = "\n\n".join([p for p in parts if p]).strip()
        if content and len(content) < 100:
            return None
        return content
    return None


def _autohome_content_post_process(raw_content):
    if not raw_content:
        return raw_content
    content_start = 0
    for keyword in ["正文", "关注", "原创", "浏览"]:
        pos = raw_content.find(keyword)
        if pos != -1 and pos > content_start:
            content_start = pos
    if content_start > 0:
        raw_content = raw_content[content_start:].strip()
    nav_keywords = [
        "登录", "注册", "发布作品", "找论坛", "下载App",
        "小程序", "移动App", "触屏版", "i车商", "本地服务",
        "选择城市", "搜索", "点赞", "评论", "收藏", "分享",
        "所有标签", "试试其他标签", "商业模式", "新车预告",
        "当前位置", "首页", "车闻中心", "人物对话", "正文",
        "关注", "原创", "浏览", "全部车系", "全部地区",
        "全部主题", "摩托车论坛", "资讯文章", "最新", "车闻",
        "导购", "试驾评测", "用车", "文化", "游记", "技术",
        "改装赛事", "新能源", "行业", "全部", "行业动态",
        "热点追踪", "车闻轶事", "国产新车", "进口新车",
        "召回碰撞", "市场分析", "用户调研", "高端对话",
        "零部件", "智能网联", "行业政策", "整车", "后市场",
        "热门文章", "精彩分类", "编辑博客", "合作媒体报道",
    ]
    footer_keywords = [
        "文章标签", "向编辑", "询底价",
        "作者其他作品",
        "进入主页", "相关视频", "论坛推荐",
        "大家都在问", "扫码下载汽车之家App",
        "京公网安备", "京ICP备", "信息网络传播视听节目许可证",
        "广播电视节目制作经营许可证", "中央网信办",
        "违法和不良信息举报中心", "举报电话", "举报邮箱", "隐私协议",
        "万 播放",
        "www.autohome.com.cn",
        "公司名称：北京车之家信息技术有限公司",
        "©", "京公网安备",
        "信息网络传播视听节目许可证:", "广播电视节目制作经营许可证:",
        "中央网信办违法和不良信息举报中心",
        "违法和不良信息举报电话:", "举报邮箱:",
        "隐私协议", "汽车之家 www.autohome.com.cn",
        "共创团队",
    ]
    return _extract_body_with_footer_truncation(raw_content, nav_keywords, footer_keywords)


def _fallback_generic_is_news_link(url):
    url_lower = url.lower()
    if url_lower.startswith("data:"):
        return False
    excluded_extensions = [".jpg", ".jpeg", ".png", ".gif", ".svg", ".ico", ".css", ".js", ".woff", ".woff2", ".ttf", ".eot", ".webp", ".avif", ".otf", ".mp4", ".mp3", ".wav", ".flac", ".webm", ".ogg", ".pdf", ".zip", ".gz", ".tar", ".rar", ".7z", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"]
    for ext in excluded_extensions:
        if url_lower.endswith(ext):
            return False
    excluded_paths = ["/static/", "/assets/", "/images/", "/img/", "/css/", "/js/", "/thumbnail/", "/uploads/", "/fonts/", "/font/", "/icons/", "/favicon/", "/media/", "/video/", "/audio/"]
    for path in excluded_paths:
        if path in url_lower:
            return False
    excluded_params = ["format=jpg", "format=png", "format=gif", "format=svg", "format=webp", "format=avif", "x-bce-process=image", "fvd=", "primer=", "ver="]
    for param in excluded_params:
        if param in url_lower:
            return False
    def get_domain_part(url_str):
        url_without_protocol = url_str.split("://")[-1] if "://" in url_str else url_str
        first_slash_pos = url_without_protocol.find("/")
        return url_without_protocol[:first_slash_pos] if first_slash_pos != -1 else url_without_protocol
    excluded_domains = ["img.", "image.", "static.", "assets.", "cdn.", "hm.baidu.com", "fonts.", "font."]
    for domain in excluded_domains:
        if domain in url_lower:
            domain_part = get_domain_part(url_lower)
            if domain in domain_part:
                return False
    excluded_font_domains = [
        "typekit.net", "use.typekit.net", "fonts.googleapis.com", "fonts.gstatic.com",
        "cdn.jsdelivr.net", "fast.fonts.net", "cloud.typography.com",
    ]
    for domain in excluded_font_domains:
        if domain in url_lower:
            domain_part = get_domain_part(url_lower)
            if domain in domain_part:
                return False
    excluded_avatar_domains = ["gravatar.com", "secure.gravatar.com", "avatar", "identicon"]
    for domain in excluded_avatar_domains:
        if domain in url_lower:
            domain_part = get_domain_part(url_lower)
            if domain in domain_part:
                return False
    excluded_ad_domains = [
        "fundingchoicesmessages.google.com", "pagead2.googlesyndication.com",
        "adservice.google.com", "googleads.g.doubleclick.net",
        "tpc.googlesyndication.com", "ad.doubleclick.net",
        "ads.pubmatic.com", "bid.g.doubleclick.net",
        "cm.g.doubleclick.net", "googleadservices.com",
        "adnxs.com", "ads.yahoo.com", "amazon-adsystem.com",
        "aax.amazon-adsystem.com", "c.amazon-adsystem.com",
    ]
    for domain in excluded_ad_domains:
        if domain in url_lower:
            domain_part = get_domain_part(url_lower)
            if domain in domain_part:
                return False
    excluded_embed_domains = [
        "videoplayerhub.com", "player.vimeo.com", "youtube.com/embed",
        "youtube-nocookie.com", "players.brightcove.net",
        "cdn.jwplayer.com", "content.jwplatform.com",
    ]
    for domain in excluded_embed_domains:
        if domain in url_lower:
            domain_part = get_domain_part(url_lower)
            if domain in domain_part:
                return False
    excluded_tracking_domains = [
        "analytics.", "tracking.", "stats.", "metrics.", "clarity.ms",
        "twitter.com", "t.co", "facebook.com", "linkedin.com",
        "doubleclick.net", "google-analytics.com", "googletagmanager.com",
        "adobe.com", "hotjar.com", "segment.io", "mixpanel.com",
        "connect.facebook.net", "pixel.", "beacon.", "sentry.io",
        "newrelic.com", "nr-data.net",
    ]
    for domain in excluded_tracking_domains:
        if domain in url_lower:
            domain_part = get_domain_part(url_lower)
            if domain in domain_part:
                return False
    excluded_paths_news = ["/tougao/", "/?page=", "/register", "/login", "/search", "/icp.html", "/homepage", "/dd_number/", "/special/", "/special_category/", "/creator/", "/new-tech/C-", "/mikecrm.com/", "/avatar/", "/gallery.js", "/embed/"]
    for path in excluded_paths_news:
        if path in url_lower:
            return False
    if re.search(r"/\d+\.jspx$", url_lower):
        return False
    excluded_sites = ["beian.miit.gov.cn", "beian.gov.cn"]
    for site in excluded_sites:
        if site in url_lower:
            return False
    if url_lower.endswith("/") or re.search(r"https?://[^/]+/?$", url_lower):
        return False
    parsed_path = url_lower.split("://")[-1] if "://" in url_lower else url_lower
    slash_count = parsed_path.count("/")
    if slash_count < 2:
        return False
    if re.search(r"/\d+", url_lower):
        return True
    news_paths = ["/news/", "/article/", "/post/", "/story/", "/detail/", "/view/"]
    for path in news_paths:
        if path in url_lower:
            return True
    return False


SITE_AUTOHOME = SiteConfig(
    key="autohome",
    domain_patterns=["autohome.com.cn"],
    base_url="https://www.autohome.com.cn",
    list_page_indicators=["autohome.com.cn/news/"],
    is_news_link_cb=_is_autohome_news_link,
    content_selectors=[
        "#articlewrap", ".article-content", "#content",
        ".content", ".article-body", "#article-content",
        ".article-text", ".news-content", "#article-text",
    ],
    remove_selectors=[
        ".nav", ".navigation", ".header", ".footer",
        ".sidebar", ".related", ".recommend", ".tags",
        ".author-info", ".share", ".comment", ".ad",
        "#footer", "#header", "#nav", "#sidebar",
        ".article-tags", ".article-footer", ".related-news",
        ".author-works", ".enter-homepage", ".related-videos",
        ".forum-recommend", ".q-and-a", ".download-app",
    ],
    extra={
        "title_excluded_keywords": [
            "发布作品", "找论坛", "数据分析", "新车上市/价格",
            "登录", "注册", "更多", "移动App", "触屏版",
            "小程序", "i车商", "本地服务", "下载App",
            "选择城市", "搜索", "点赞", "评论", "收藏",
            "分享", "问编辑", "当前位置", "首页", "车闻中心",
            "人物对话", "正文", "关注", "原创", "浏览",
            "所有标签", "试试其他标签", "商业模式", "新车预告",
            "整车", "企业/品牌事件", "海外售价", "生产研发",
            "企业财报", "企业营收", "配置/售价调整", "行业视角",
            "全部车系", "全部地区", "全部主题", "摩托车论坛",
            "资讯文章", "最新", "车闻", "导购", "试驾评测",
            "用车", "文化", "游记", "技术", "改装赛事",
            "新能源", "行业", "全部", "行业动态", "热点追踪",
            "车闻轶事", "国产新车", "进口新车", "召回碰撞",
            "市场分析", "用户调研", "高端对话", "零部件",
            "智能网联", "行业政策", "整车", "新能源", "后市场",
            "热门文章", "精彩分类", "编辑博客", "合作媒体报道",
        ],
        "title_case_insensitive": False,
        "title_strategy": "substring",
        "title_min_len": 10,
        "title_fallback_selectors": [".article-title", ".news-title", ".title", "h2"],
        "content_post_process": _autohome_content_post_process,
        "list_extract_cb": _autohome_list_extract,
    },
)

SITE_AUTONEWS = SiteConfig(
    key="autonews",
    domain_patterns=["autonews.com"],
    base_url="https://www.autonews.com",
    list_page_indicators=["autonews.com", "/news/"],
    is_news_link_cb=_autonews_is_news_link,
    content_selectors=[
        ".article-content", ".content", ".article-body",
        ".news-content", ".post-content", "#content",
        "#article-content", "article", ".main-content",
        ".entry-content", ".story-content",
    ],
    remove_selectors=[
        ".nav", ".navigation", ".header", ".footer",
        ".sidebar", ".related", ".recommend", ".tags",
        ".author-info", ".share", ".comment", ".ad",
        "#footer", "#header", "#nav", "#sidebar",
        ".article-tags", ".article-footer", ".related-news",
        ".author-works", ".newsletter", ".subscribe-box",
        ".trending", ".most-read", ".most-emailed",
    ],
    extra={
        "title_excluded_keywords": [
            "Subscribe", "Log in", "Sign up", "Menu", "Search",
            "Topics", "Industries", "Companies", "Opinion", "Data",
            "Subscribe to Automotive News", "Newsletter", "Follow us",
            "Trending", "Latest", "Most Read", "Most Emailed",
            "Home", "News", "Features", "Opinion", "Data",
            "Industries", "Companies", "Events", "More", "Contact",
        ],
        "title_case_insensitive": True,
        "title_strategy": "substring",
        "title_min_len": 10,
        "title_fallback_selectors": [".article-title", ".news-title", ".title", "h1"],
        "time_url_cb": _parse_date_from_autonews_url_slug,
        "list_extract_cb": _autonews_list_extract,
    },
)

SITE_ELECTREK = SiteConfig(
    key="electrek",
    domain_patterns=["electrek.co"],
    base_url="https://electrek.co",
    list_page_indicators=["electrek.co"],
    is_news_link_cb=_electrek_is_news_link,
    content_selectors=[
        ".article-content", ".post-content", ".entry-content",
        "article .content", ".article__body", ".post-body",
        "article", ".main-content",
    ],
    remove_selectors=[
        ".nav", ".navigation", ".header", ".footer",
        ".sidebar", ".related", ".recommend", ".tags",
        ".author-info", ".share", ".comment", ".ad",
        "#footer", "#header", "#nav", "#sidebar",
        ".article-tags", ".article-footer", ".related-news",
        ".newsletter", ".subscribe-box", ".trending",
        ".most-popular", ".social-share", ".post-meta",
        ".article__meta-guides", ".article__share",
    ],
    extra={
        "title_excluded_keywords": [
            "Subscribe", "Log in", "Sign up", "Menu", "Search",
            "About", "Contact", "Advertise", "Privacy", "Terms",
            "Newsletter", "Follow us", "Most Popular", "Guides",
            "Home", "Electric Vehicle", "EV", "Solar", "Battery",
        ],
        "title_case_insensitive": True,
        "title_strategy": "substring",
        "title_min_len": 10,
        "title_fallback_selectors": [".article-title", ".news-title", ".title", "h2"],
        "time_url_cb": _electrek_url_date_cb,
        "list_extract_cb": _electrek_list_extract,
    },
)

SITE_AUTOMOTIVE_MESSEFRANKFURT = SiteConfig(
    key="automotive_messefrankfurt",
    domain_patterns=["automotive.messefrankfurt.com"],
    base_url="https://automotive.messefrankfurt.com",
    list_page_indicators=["automotive.messefrankfurt.com", "newsroom"],
    is_news_link_cb=_automotive_messefrankfurt_is_news_link,
    content_selectors=[
        ".article-content", ".content", ".article-body",
        ".news-content", ".post-content", "#content",
        "#article-content", "article", ".main-content",
        ".entry-content",
    ],
    remove_selectors=[
        ".nav", ".navigation", ".header", ".footer",
        ".sidebar", ".related", ".recommend", ".tags",
        ".author-info", ".share", ".comment", ".ad",
        "#footer", "#header", "#nav", "#sidebar",
    ],
    extra={
        "list_extract_cb": _automotive_messefrankfurt_list_extract,
    },
)

SITE_INSIDEEVS = SiteConfig(
    key="insideevs",
    domain_patterns=["insideevs.com"],
    base_url="https://insideevs.com",
    list_page_indicators=["insideevs.com", "/news/"],
    is_news_link_cb=_insideevs_is_news_link,
    content_selectors=[
        "main article", "article", ".article-content",
        ".post-content", ".entry-content", "article .content",
        ".article__body", ".post-body", ".main-content",
    ],
    remove_selectors=[
        ".nav", ".navigation", ".header", ".footer",
        ".sidebar", ".related", ".recommend", ".tags",
        ".author-info", ".share", ".comment", ".ad",
        "#footer", "#header", "#nav", "#sidebar",
        ".article-tags", ".article-footer", ".related-news",
        ".newsletter", ".subscribe-box", ".trending",
        ".most-popular", ".social-share", ".post-meta",
        ".article__meta-guides", ".article__share",
        ".gallery", ".image-caption", '[role="complementary"]',
        "nav", "aside", "figure figcaption",
        ".widget-newsletter", ".widget-newsletter__wrapper",
        '[class*="newsletter"]', '[class*="widget-newsletter"]',
        ".relatedContent-new", ".relatedContent",
        ".apInarticleSmallRes", ".outstream_partner",
        ".m1-ap-native", ".m1-ap-native-mobile",
        ".content-area-box-outbrain", '[id*="taboola"]', '[id*="outbrain"]',
        '[class*="outbrain"]', '[class*="taboola"]',
        "#comments-block-wrapper", ".comments-hider",
        ".comment-wrapper", '[id*="comment"]',
        ".tip-us-email-container", ".isBottomShare",
        ".common-hider-bottom", ".m1-survey-promo",
        ".group", "form",
    ],
    extra={
        "title_excluded_keywords": [
            "Subscribe", "Log in", "Sign up", "Menu", "Search",
            "About", "Contact", "Advertise", "Privacy", "Terms",
            "Newsletter", "Follow us", "Most Popular", "Guides",
            "Home", "Electric Vehicle", "EV", "Solar", "Battery",
            "Reviews", "Features", "Videos", "Podcasts", "Photos",
        ],
        "title_case_insensitive": True,
        "title_strategy": "substring",
        "title_min_len": 10,
        "title_fallback_selectors": [".article-title", ".news-title", ".title", "h2"],
        "time_text_replace": [("at ", ""), (" ET", ""), (" EDT", ""), (" EST", "")],
        "list_extract_cb": _insideevs_list_extract,
    },
)

SITE_NOTTESLA = SiteConfig(
    key="nottesla",
    domain_patterns=["notateslaapp.com"],
    base_url="https://www.notateslaapp.com",
    list_page_indicators=["notateslaapp.com"],
    is_news_link_cb=_nottesla_is_news_link,
    content_selectors=[
        ".col-bc", ".software-updates-individual-page",
        ".mod-release-notes", ".mod-update-features",
        ".mod-article__content", ".mod-article__body",
        "article.mod-article", ".mod-article__text",
        ".article-content", ".content", ".post-content",
        ".entry-content", "article", ".main-content",
    ],
    remove_selectors=[
        ".nav", ".navigation", ".header", ".footer",
        ".sidebar", ".related", ".recommend", ".tags",
        ".author-info", ".share", ".comment", ".ad",
        "#footer", "#header", "#nav", "#sidebar",
        ".article-tags", ".article-footer", ".related-news",
        ".newsletter", ".subscribe-box", ".trending",
        ".most-popular", ".social-share", ".post-meta",
        ".mod--share", ".mod--carousel", ".mod--carousel__content",
        ".mod--carousel__nav", ".mod--list", ".mod--iframely",
        ".aside-right", ".video-player-module",
        ".mod-article__header", ".mod-article__attribution",
        ".mod-article__subhead", ".mod-content__header",
        ".active-effect", ".article-image", ".picture-wrapper",
        ".text-overlay", '[class*="carousel"]', '[class*="share"]',
        '[role="complementary"]', "nav", "aside", "figure figcaption",
        ".mod-stats-overview", ".mod-stats-overview-horizontal",
        ".sticky-sidebar-X", ".mod-no-padding", ".button-container",
        ".section-footer-details", ".mod-update-overview-feature-icon",
        ".mod-update-overview-horizontal",
        ".update-statistics-section", '[class*="stats-overview"]',
        ".mod-list-versions", ".col-a", ".col-b",
        ".mod-update-feature-requirements",
        ".mod-update-feature-image",
        ".mod-update-feature-section-1",
        ".requirement-name-feature", ".requirements-features",
        ".mod-update-feature-requirement",
        ".mod-update-feature-requirement-label",
        ".mod-update-feature-requirement-name",
    ],
    extra={
        "title_excluded_keywords": [
            "Subscribe", "Log in", "Sign up", "Menu", "Search",
            "About", "Contact", "Advertise", "Privacy", "Terms",
            "Newsletter", "Follow us", "Most Popular", "Guides",
            "Home", "Tesla News", "Software Updates", "Tesla Tips",
            "Reviews", "Features", "Videos", "Podcasts", "Photos",
        ],
        "title_case_insensitive": True,
        "title_strategy": "substring",
        "title_min_len": 10,
        "title_fallback_selectors": [".article-title", ".news-title", ".title", "article h1", "h2"],
        "title_clean_regex": [
            (r"\s*-\s*Not a Tesla App\s*$", ""),
            (r"\s*-\s*Software Updates\s*$", ""),
        ],
        "time_extra_cb": _nottesla_time_extra_cb,
        "content_pre_process": _nottesla_content_pre_process,
        "list_extract_cb": _nottesla_list_extract,
    },
)

def _ithome_time_extra_cb(soup: BeautifulSoup, current_time: str) -> Optional[str]:
    if current_time and current_time != "未知时间":
        return current_time
    slash_re = re.compile(r"(\d{4}/\d{1,2}/\d{1,2}\s+\d{1,2}:\d{1,2}:\d{1,2})")
    slash_formats = ["%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"]

    meta_time = soup.find("meta", property="article:published_time")
    if meta_time and meta_time.get("content"):
        try:
            dt = datetime.fromisoformat(str(meta_time["content"]).strip().replace("Z", "+00:00"))
            return dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass

    html_str = str(soup)
    m = slash_re.search(html_str)
    if m:
        ts = m.group(1)
        for fmt in slash_formats:
            try:
                return datetime.strptime(ts, fmt).strftime("%Y-%m-%d %H:%M")
            except Exception:
                continue

    body = soup.find("body")
    if body:
        body_text = body.get_text()
        m = slash_re.search(body_text)
        if m:
            ts = m.group(1)
            for fmt in slash_formats:
                try:
                    return datetime.strptime(ts, fmt).strftime("%Y-%m-%d %H:%M")
                except Exception:
                    continue

    title_elem = soup.find("h1")
    if title_elem:
        nxt = title_elem.find_next_sibling()
        while nxt is not None:
            m = slash_re.search(nxt.get_text())
            if m:
                ts = m.group(1)
                for fmt in slash_formats:
                    try:
                        return datetime.strptime(ts, fmt).strftime("%Y-%m-%d %H:%M")
                    except Exception:
                        continue
            nxt = nxt.find_next_sibling()
    return None


def _normalize_cn_datetime(text: str) -> Optional[str]:
    if not text:
        return None
    s = text.strip()
    m = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?[\sT]*(\d{1,2})?:?(\d{1,2})?:?(\d{1,2})?", s)
    if m:
        Y, Mo, D, h, mi, se = m.groups()
        h = int(h or 0); mi = int(mi or 0);
        ts = f"{int(Y):04d}-{int(Mo):02d}-{int(D):02d} {h:02d}:{mi:02d}"
        return ts
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})[\sT]*(\d{1,2})?:?(\d{1,2})?:?(\d{1,2})?", s)
    if m:
        Y, Mo, D, h, mi, se = m.groups()
        h = int(h or 0); mi = int(mi or 0);
        return f"{int(Y):04d}-{int(Mo):02d}-{int(D):02d} {h:02d}:{mi:02d}"
    parsed = _parse_news_time_str(s)
    if parsed and hasattr(parsed, "strftime"):
        return parsed.strftime("%Y-%m-%d %H:%M")
    return None


def _gasgoo_time_extra_cb(soup: BeautifulSoup, current_time: str) -> Optional[str]:
    if current_time and current_time != "未知时间":
        return current_time
    user_info = soup.find("div", class_="userInfo")
    if user_info:
        for span in user_info.find_all("span"):
            text = span.get_text().strip()
            if re.search(r"\d{4}[-年]\d{1,2}[-月]\d{1,2}", text):
                norm = _normalize_cn_datetime(text)
                if norm:
                    return norm
    meta_time = soup.find("meta", property="article:published_time")
    if meta_time and meta_time.get("content"):
        try:
            dt = datetime.fromisoformat(str(meta_time["content"]).strip().replace("Z", "+00:00"))
            return dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass
    for selector in [".time", ".date", ".publish-time", ".article-time", ".news-time", "time", ".pub-time"]:
        te = soup.select_one(selector)
        if te:
            text = te.get_text().strip()
            if re.search(r"\d{4}[-年]\d{1,2}[-月]\d{1,2}", text):
                norm = _normalize_cn_datetime(text)
                if norm:
                    return norm
    cn_any_re = re.compile(r"(\d{4}[-年]\d{1,2}[-月]\d{1,2}[^\s<]{0,20})")
    m = cn_any_re.search(str(soup))
    if m:
        norm = _normalize_cn_datetime(m.group(1))
        if norm:
            return norm
    return None


def _autor_time_extra_cb(soup: BeautifulSoup, current_time: str) -> Optional[str]:
    if current_time and current_time != "未知时间":
        return current_time
    tt1 = soup.find("span", class_="tt1")
    if tt1:
        text = tt1.get_text().strip()
        m = re.search(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})", text)
        if m:
            return m.group(1)
    return None


def _gasgoo_extract_title(soup: BeautifulSoup, url: Optional[str] = None) -> Optional[str]:
    h1 = soup.find("h1")
    if h1:
        title = h1.get_text().strip()
        if title:
            return title
    return _extract_title_skeleton(soup, SITE_GASGOO, url)


def _gasgoo_extract_content(soup: BeautifulSoup, url: Optional[str] = None) -> Optional[str]:
    content_elem = soup.select_one("#ArticleContent") or soup.select_one(".contentDetailed")
    if content_elem:
        for script in content_elem(["script", "style"]):
            script.extract()
        text = content_elem.get_text(separator="\n").strip()
        if text and not (len(text) < 50 and "盖世汽车产业大数据" in text):
            return text
    return _extract_content_skeleton(soup, SITE_GASGOO, url)


SITE_ITHOME = SiteConfig(
    key="ithome",
    domain_patterns=["ithome.com"],
    base_url="https://www.ithome.com",
    list_page_indicators=["ithome.com"],
    is_news_link_cb=lambda url: bool(re.search(r"/0/\d+/", url or "")),
    content_selectors=[
        ".post_content", ".post-content", "#paragraph", ".content",
        ".article-content", ".news-content", "article", ".main-content",
    ],
    remove_selectors=[
        ".nav", ".navigation", ".header", ".footer",
        ".sidebar", ".related", ".recommend", ".tags",
        ".author-info", ".share", ".comment", ".ad",
        "#footer", "#header", "#nav", "#sidebar",
        ".ggbox", ".source", ".tags", ".author", ".editor",
    ],
    extra={
        "title_min_len": 1,
        "title_fallback_selectors": ["h1", ".title", "#title", ".article-title", ".news-title", "[class*='title']", "h2"],
        "time_extra_cb": _ithome_time_extra_cb,
    },
)


SITE_GASGOO = SiteConfig(
    key="gasgoo",
    domain_patterns=["gasgoo.com"],
    base_url="https://auto.gasgoo.com",
    list_page_indicators=["gasgoo.com"],
    extract_title=_gasgoo_extract_title,
    extract_content=_gasgoo_extract_content,
    content_selectors=[
        "#ArticleContent", ".contentDetailed",
        ".article-content", ".content", ".article-body",
        ".news-content", ".post-content", "#content",
        "article", ".main-content",
    ],
    remove_selectors=[
        ".nav", ".navigation", ".header", ".footer",
        ".sidebar", ".related", ".recommend", ".tags",
        ".author-info", ".share", ".comment", ".ad",
        "#footer", "#header", "#nav", "#sidebar",
        ".userInfo", ".article-tags", ".article-footer",
    ],
    extra={
        "title_min_len": 1,
        "title_fallback_selectors": ["h1", ".title", ".article-title", ".news-title", "h2"],
        "time_extra_cb": _gasgoo_time_extra_cb,
    },
)


SITE_AUTOR = SiteConfig(
    key="autor",
    domain_patterns=["autor.com.cn"],
    base_url="https://www.autor.com.cn",
    list_page_indicators=["autor.com.cn"],
    content_selectors=[
        ".article-content", ".content", ".article-body",
        ".news-content", ".post-content", "#content",
        ".article_text", "#article_content", "article", ".main-content",
    ],
    remove_selectors=[
        ".nav", ".navigation", ".header", ".footer",
        ".sidebar", ".related", ".recommend", ".tags",
        ".author-info", ".share", ".comment", ".ad",
        "#footer", "#header", "#nav", "#sidebar",
    ],
    extra={
        "title_min_len": 1,
        "title_fallback_selectors": ["h1", ".title", ".article-title", ".news-title", "h2"],
        "time_extra_cb": _autor_time_extra_cb,
    },
)


SITE_FALLBACK_GENERIC = SiteConfig(
    key="fallback_generic",
    domain_patterns=[],
    base_url="",
    list_page_indicators=[],
    is_news_link_cb=_fallback_generic_is_news_link,
    content_selectors=[
        ".article-content", ".content", ".article-body",
        ".news-content", ".post-content", "#content",
        "#article-content", "article", ".main-content",
    ],
    remove_selectors=[
        ".nav", ".navigation", ".header", ".footer",
        ".sidebar", ".related", ".recommend", ".tags",
        ".author-info", ".share", ".comment", ".ad",
        "#footer", "#header", "#nav", "#sidebar",
    ],
    extra={
        "title_fallback_selectors": ["h1", "h2", ".title", "#title", ".article-title", ".news-title", '[class*="title"]'],
    },
)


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
    "fallback_generic": SITE_FALLBACK_GENERIC,
}


def detect_site(url: str) -> Optional[SiteConfig]:
    if not url:
        return None
    url_lower = url.lower()
    for key, site in SITE_REGISTRY.items():
        if key == "fallback_generic":
            continue
        for pattern in site.domain_patterns:
            if pattern in url_lower:
                return site
    return SITE_FALLBACK_GENERIC


def get_site(key: str) -> Optional[SiteConfig]:
    return SITE_REGISTRY.get(key)


def _resolve_site(url_or_site):
    if isinstance(url_or_site, SiteConfig):
        return url_or_site
    if isinstance(url_or_site, str):
        site = get_site(url_or_site)
        if site:
            return site
        return detect_site(url_or_site)
    return None


def extract_title_for(soup, url_or_site, url: Optional[str] = None) -> Optional[str]:
    site = _resolve_site(url_or_site)
    if site is None:
        site = SITE_FALLBACK_GENERIC
    if site.extract_title:
        return site.extract_title(soup, url)
    return _extract_title_skeleton(soup, site, url)


def extract_time_for(soup, url_or_site, url: Optional[str] = None) -> str:
    site = _resolve_site(url_or_site)
    if site is None:
        site = SITE_FALLBACK_GENERIC
    if site.extract_time:
        return site.extract_time(soup, url)
    return _extract_time_skeleton(soup, site, url)


def extract_content_for(soup, url_or_site, url: Optional[str] = None) -> Optional[str]:
    site = _resolve_site(url_or_site)
    if site is None:
        site = SITE_FALLBACK_GENERIC
    if site.extract_content:
        return site.extract_content(soup, url)
    return _extract_content_skeleton(soup, site, url)


def extract_list_for(html_content: str, url_or_site, time_filter=None) -> List[Dict[str, str]]:
    site = _resolve_site(url_or_site)
    if site is None:
        site = SITE_FALLBACK_GENERIC
    if site.extract_list:
        return site.extract_list(html_content, time_filter)
    return _extract_list_skeleton(html_content, site, time_filter)
