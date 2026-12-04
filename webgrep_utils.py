import os
import re
import threading
from datetime import datetime, timedelta

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


_MONTH_NAME_TO_NUM = {
    'january': 1, 'february': 2, 'march': 3, 'april': 4, 'may': 5, 'june': 6, 'july': 7,
    'august': 8, 'september': 9, 'october': 10, 'november': 11, 'december': 12,
    'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'jun': 6, 'jul': 7, 'aug': 8,
    'sep': 9, 'sept': 9, 'oct': 10, 'nov': 11, 'dec': 12,
}
_LONG_DATE_RE = re.compile(
    r'(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\s+(\d{1,2}),?\s+(\d{4})(?:\s+(\d{1,2}):(\d{2})\s*([AP]M))?'
    , re.I
)

# Matches 'Nov 26' or 'Nov 26, 3:33am' — no year. Used when the page omits the
# year (e.g. InsideEVs list/detail <time> text). Year is inferred relative to
# "now" with a rollover guard so 'Dec 31' in January maps to last year.
_MONTH_NAME_GROUP = (
    r'January|February|March|April|May|June|July|August|September|October|'
    r'November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec'
)
_SHORT_DATE_NO_YEAR_RE = re.compile(
    r'(?P<month>' + _MONTH_NAME_GROUP + r')\s+(?P<day>\d{1,2})'
    r'(?:,?\s+(?P<hour>\d{1,2}):(?P<minute>\d{2})\s*(?P<ampm>[AP]M))?',
    re.I,
)

_RELATIVE_TIME_RE = re.compile(
    r'^\s*(?P<num>\d+|a|an)\s*'
    r'(?P<unit>seconds?|minutes?|hours?|days?|weeks?|months?|years?|'
    r'secs?|mins?|hrs?|h|m|s|d|w|mo|y)\s+ago\s*$',
    re.I
)

_NEWS_TIME_FORMATS = (
    '%Y-%m-%d %H:%M:%S',
    '%Y-%m-%d %H:%M',
    '%Y-%m-%d',
    '%Y年%m月%d日',
    '%Y/%m/%d',
    '%Y/%m/%d %H:%M',
)

_ISO_DATETIME_RE = re.compile(
    r'(\d{4}-\d{2}-\d{2}[T\s]\d{1,2}:\d{1,2}:\d{1,2})'
)


def _parse_news_time_str(news_time_str):
    """Parse a news timestamp string using the shared NEWS_TIME_FORMATS list.

    Returns a datetime object on success, or None. Used by both is_news_after_time
    and is_news_before_time to eliminate duplicated format-loop logic.
    """
    if not news_time_str or news_time_str == "未知时间":
        return None
    for fmt in _NEWS_TIME_FORMATS:
        try:
            return datetime.strptime(news_time_str, fmt)
        except ValueError:
            continue
    return None


def _parse_american_month_date(text, now=None):
    """Parse 'August 07, 2026  04:01 PM EDT' / 'August 07, 2026' style strings.

    Also supports year-less forms like 'Nov 26' or 'Nov 26, 3:33am' (used by
    InsideEVs). When the year is absent it is inferred from ``now`` with a
    rollover guard: if the parsed month is ahead of ``now``'s month, the date
    is assumed to belong to the previous year.

    Returns datetime formatted string (YYYY-MM-DD or YYYY-MM-DD HH:MM), or None.
    """
    if not text:
        return None
    if now is None:
        now = datetime.now()
    cleaned = re.sub(r'\s+', ' ', text.strip())

    m = _LONG_DATE_RE.search(cleaned)
    if m:
        month_s, day_s, year_s, hour_s, minute_s, ampm_s = m.groups()
        mnum = _MONTH_NAME_TO_NUM.get(month_s.lower())
        if not mnum:
            return None
        day = int(day_s)
        year = int(year_s)
        try:
            if hour_s:
                hour = int(hour_s)
                minute = int(minute_s or 0)
                if (ampm_s or '').lower() == 'pm' and hour < 12:
                    hour += 12
                if (ampm_s or '').lower() == 'am' and hour == 12:
                    hour = 0
                return datetime(year, mnum, day, hour, minute).strftime('%Y-%m-%d %H:%M')
            return datetime(year, mnum, day).strftime('%Y-%m-%d')
        except ValueError:
            return None

    # Year-less form: 'Nov 26' / 'Nov 26, 3:33am'
    m2 = _SHORT_DATE_NO_YEAR_RE.search(cleaned)
    if m2:
        month_s = m2.group('month')
        day_s = m2.group('day')
        hour_s = m2.group('hour')
        minute_s = m2.group('minute')
        ampm_s = m2.group('ampm')
        mnum = _MONTH_NAME_TO_NUM.get(month_s.lower())
        if not mnum:
            return None
        day = int(day_s)
        year = now.year
        # Rollover guard: if the page shows a future month relative to today,
        # it must belong to the previous year (news listings never show future
        # articles).
        if mnum > now.month:
            year -= 1
        elif mnum == now.month and day > now.day:
            year -= 1
        try:
            if hour_s:
                hour = int(hour_s)
                minute = int(minute_s or 0)
                if (ampm_s or '').lower() == 'pm' and hour < 12:
                    hour += 12
                if (ampm_s or '').lower() == 'am' and hour == 12:
                    hour = 0
                return datetime(year, mnum, day, hour, minute).strftime('%Y-%m-%d %H:%M')
            return datetime(year, mnum, day).strftime('%Y-%m-%d')
        except ValueError:
            return None

    return None


def _parse_date_from_autonews_url_slug(url, default_year=None):
    """Extract date from autonews URL slug patterns.

    - Pattern A: /august-3-2026/ or /august-03-2026/  -> explicit full date
    - Pattern B: /...-MMDD/  e.g. /ford/an-ford-xxx-0807/  -> month=08 day=07;
                 assume `default_year` or current year
    """
    if not url:
        return None
    url_str = url.strip()
    if not url_str:
        return None

    if default_year is None:
        default_year = datetime.now().year

    full_m = re.search(
        r'/(january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)-(\d{1,2})-(\d{4})(?:[^0-9]|$)',
        url_str, re.I
    )
    if full_m:
        month_s, day_s, year_s = full_m.groups()
        mnum = _MONTH_NAME_TO_NUM.get(month_s.lower())
        if mnum:
            try:
                return datetime(int(year_s), mnum, int(day_s)).strftime('%Y-%m-%d')
            except ValueError:
                pass

    mmdd_m = re.search(r'-(\d{2})(\d{2})/?$', url_str)
    if mmdd_m:
        mm, dd = mmdd_m.groups()
        try:
            m = int(mm); d = int(dd)
            if 1 <= m <= 12 and 1 <= d <= 31:
                return datetime(default_year, m, d).strftime('%Y-%m-%d')
        except ValueError:
            pass
    return None


def _parse_relative_time_to_absolute(text, now=None):
    """Parse relative time strings like '3 hours ago', 'Yesterday', '2 days ago'
    to an absolute datetime formatted string (YYYY-MM-DD HH:MM / YYYY-MM-DD).

    Returns (formatted_str, datetime_obj) tuple, or (None, None) on failure.
    """
    if not text:
        return None, None
    stripped = text.strip()
    if not stripped:
        return None, None
    if now is None:
        now = datetime.now()

    low = stripped.lower()

    if low.startswith('yesterday'):
        dt = now - timedelta(days=1)
        return dt.strftime('%Y-%m-%d'), dt

    if low in ('today', 'just now', 'moments ago'):
        return now.strftime('%Y-%m-%d %H:%M'), now
    if low.startswith('today'):
        return now.strftime('%Y-%m-%d'), now

    m = _RELATIVE_TIME_RE.match(stripped)
    if m:
        num_s = m.group('num').lower()
        unit = m.group('unit').lower()
        # Normalize plural ("hours") and abbreviated ("h", "hr", "m") unit forms
        _unit_aliases = {
            'sec': 'second', 'secs': 'second', 's': 'second',
            'min': 'minute', 'mins': 'minute', 'm': 'minute',
            'hr': 'hour', 'hrs': 'hour', 'h': 'hour',
            'd': 'day', 'w': 'week', 'mo': 'month', 'y': 'year',
        }
        unit = _unit_aliases.get(unit, unit.rstrip('s'))
        if num_s in ('a', 'an'):
            num = 1
        else:
            try:
                num = int(num_s)
            except ValueError:
                return None, None

        kwargs = {}
        if unit == 'second':
            kwargs['seconds'] = num
        elif unit == 'minute':
            kwargs['minutes'] = num
        elif unit == 'hour':
            kwargs['hours'] = num
        elif unit == 'day':
            kwargs['days'] = num
        elif unit == 'week':
            kwargs['weeks'] = num
        elif unit == 'month':
            kwargs['days'] = num * 30
        elif unit == 'year':
            kwargs['days'] = num * 365

        if not kwargs:
            return None, None

        dt = now - timedelta(**kwargs)
        if unit in ('day', 'week', 'month', 'year'):
            return dt.strftime('%Y-%m-%d'), dt
        return dt.strftime('%Y-%m-%d %H:%M'), dt

    prefix_re = re.compile(r'^[A-Z][A-Z0-9&\s/\-]*[A-Z]\s+')
    sub = prefix_re.sub('', stripped, count=1)
    if sub != stripped and sub:
        m2 = _RELATIVE_TIME_RE.match(sub)
        sub_fixed = None
        if m2:
            sub_fixed = sub
        else:
            low_sub = sub.lower()
            if low_sub.startswith('yesterday') or low_sub in (
                'today', 'just now', 'moments ago'
            ) or low_sub.startswith('today'):
                sub_fixed = sub
            else:
                for kw in ('yesterday', 'today', 'just now', 'moments ago'):
                    idx = low_sub.find(kw)
                    if idx >= 0:
                        sub_fixed = sub[idx:]
                        break
        if m2 or sub_fixed != sub:
            return _parse_relative_time_to_absolute(sub_fixed or sub, now=now)

    return None, None


def _extract_nottesla_row_date(card_tag):
    """从 notateslaapp 卡片的父容器 news-row 中提取显式日期 (SEP 11)。

    Returns 'YYYY-MM-DD' or None.
    """
    if card_tag is None:
        return None
    row = None
    cur = card_tag.parent
    for _ in range(6):
        if cur is None:
            break
        cls = cur.get('class', []) or []
        cls_str = ' '.join(cls).lower()
        if 'news-row' in cls_str:
            row = cur
            break
        cur = cur.parent
    if row is None:
        return None
    date_elem = row.find(class_=re.compile(r'news-date(?!.*spacer)', re.I))
    if not date_elem:
        return None
    month_short = date_elem.find(class_=re.compile(r'news-date__month-short', re.I))
    month_long = date_elem.find(class_=re.compile(r'news-date__month-long', re.I))
    day_elem = date_elem.find(class_=re.compile(r'news-date__day', re.I))
    month_name = None
    if month_short:
        month_name = month_short.get_text(' ', strip=True)
    if (not month_name) and month_long:
        month_name = month_long.get_text(' ', strip=True)
    day_str = None
    if day_elem:
        day_str = day_elem.get_text(' ', strip=True)
    if not month_name or not day_str:
        return None
    mnum = _MONTH_NAME_TO_NUM.get(month_name.lower())
    if not mnum:
        return None
    try:
        day = int(day_str)
    except ValueError:
        return None
    try:
        dt = datetime(datetime.now().year, mnum, day)
    except ValueError:
        return None
    return dt.strftime('%Y-%m-%d')


def _find_ancestor_by_attr(tag, attr_name, attr_value, max_levels=10):
    """Walk up DOM ancestors looking for the first element where tag[attr_name]==attr_value."""
    if tag is None:
        return None
    cur = tag
    for _ in range(max_levels):
        try:
            if cur.get(attr_name) == attr_value:
                return cur
        except Exception:
            pass
        if cur.parent:
            cur = cur.parent
        else:
            return None
    return None


def is_title_excluded(
    title,
    excluded_keywords,
    *,
    case_insensitive=False,
    strategy="substring",
    short_title_max_len=30,
    short_title_extra=5,
):
    """Check whether a news title matches any excluded keyword using the given strategy.

    Strategies:
      - "exact":  title == keyword (after whitespace normalization)
      - "exact_or_short_substring": exact match OR, for short titles, substring match
      - "substring" (default): keyword in title (substring)
    """
    if not title or not excluded_keywords:
        return False

    title_norm = re.sub(r'\s+', ' ', str(title)).strip()
    title_cmp = title_norm.lower() if case_insensitive else title_norm

    for kw in excluded_keywords:
        if not kw:
            continue
        kw_norm = re.sub(r'\s+', ' ', str(kw)).strip()
        kw_cmp = kw_norm.lower() if case_insensitive else kw_norm

        if strategy == "exact":
            if title_cmp == kw_cmp:
                return True
            continue

        if strategy == "exact_or_short_substring":
            if title_cmp == kw_cmp:
                return True
            limit = max(short_title_max_len, len(kw_cmp) + short_title_extra)
            if len(title_cmp) <= limit and kw_cmp in title_cmp:
                return True
            continue

        if kw_cmp in title_cmp:
            return True

    return False


_ERROR_PAGE_TITLE_KEYWORDS = (
    "Access Denied",
    "Forbidden",
    "403 Forbidden",
    "404 Not Found",
    "401 Unauthorized",
    "Permission Denied",
    "Request Blocked",
    "Blocked",
    "Security Check",
    "Just a moment",
    "Attention Required",
    "Cloudflare",
    "Error 403",
    "Error 404",
    "Access to this page is",
)

_ERROR_PAGE_CONTENT_KEYWORDS = (
    "don't have permission to access",
    "do not have permission to access",
    "you don't have permission",
    "you do not have permission",
    "Reference #",
    "errors.edgesuite.net",
    "Access Denied",
    "403 Forbidden",
    "Forbidden",
    "Permission denied",
    "This website is using a security service",
    "security service to protect itself",
    "The owner of this website",
    "Ray ID:",
    "Error code:",
    "blocked you from access",
    "requests from unverified visitors",
    "verify you are human",
    "CAPTCHA",
    "browser will redirect",
)


def is_error_page_title(title):
    """Return True if ``title`` looks like a CDN/WAF error page title.

    Covers Access Denied / Forbidden / 403 / Cloudflare challenge etc.
    Used by detail-page extraction to short-circuit invalid content so that
    the list-page meta cache (title/summary) can be used as fallback.
    """
    if not title:
        return False
    t = str(title).strip()
    if not t:
        return False
    tl = t.lower()
    for kw in _ERROR_PAGE_TITLE_KEYWORDS:
        if kw.lower() in tl:
            return True
    return False


def is_error_page_content(content):
    """Return True if ``content`` body contains strong signals of a WAF/CDN
    error page (Access Denied, Akamai/CloudFront reference numbers, etc).
    """
    if not content:
        return False
    c = str(content)
    if len(c) > 2000:
        c = c[:2000]
    cl = c.lower()
    hit = 0
    for kw in _ERROR_PAGE_CONTENT_KEYWORDS:
        if kw.lower() in cl:
            hit += 1
            if hit >= 2:
                return True
    if "access denied" in cl and "permission" in cl:
        return True
    return False


def parse_time_filter(time_str, end_of_day=False):
    """Parse a --before / --after CLI filter. Supports 'YYYY-MM-DD HH:MM' and 'YYYY-MM-DD'.

    When end_of_day=True (--before) and input has date-only form, return last microsecond
    of that day so the interval is exclusive on the upper bound.
    """
    if not time_str:
        return None

    try:
        return datetime.strptime(time_str, '%Y-%m-%d %H:%M')
    except ValueError:
        pass

    try:
        parsed_time = datetime.strptime(time_str, '%Y-%m-%d')
        if end_of_day:
            return parsed_time + timedelta(days=1) - timedelta(microseconds=1)
        return parsed_time
    except ValueError:
        pass

    return None


def is_news_after_time(news_time_str, filter_time):
    """Return True if news_time_str is on or after filter_time.

    Unknown or unparsable timestamps are treated as "fail" (drop the news).
    When a user explicitly passes ``--after``, a news item whose date cannot be
    determined must not pass the filter — otherwise stale articles leak in.
    """
    if not filter_time:
        return True
    news_time = _parse_news_time_str(news_time_str)
    if not news_time:
        return False
    return news_time >= filter_time


def is_news_before_time(news_time_str, filter_time):
    """Return True if news_time_str is on or before filter_time.

    Unknown or unparsable timestamps are treated as "fail" (drop the news).
    """
    if not filter_time:
        return True
    news_time = _parse_news_time_str(news_time_str)
    if not news_time:
        return False
    return news_time <= filter_time


def find_webarchive_files(directory):
    """Recursively find all .webarchive files under ``directory``."""
    webarchive_files = []
    for root, _, files in os.walk(directory):
        for file in files:
            if file.endswith('.webarchive'):
                webarchive_files.append(os.path.join(root, file))
    return webarchive_files


def _extract_body_with_footer_truncation(content, nav_keywords, footer_keywords):
    """Trim autohome-style nav lines and trailing footer from content text.

    This helper previously lived inline inside the autohome content-extraction branch
    and contained the `final_lines` NameError. It is factored out so the pipeline is
    explicit: apply per-line filters using the same list instance, no undefined vars.
    """
    if not content:
        return ""

    footer_start = len(content)
    for keyword in footer_keywords:
        pos = content.find(keyword)
        if pos != -1 and pos < footer_start:
            footer_start = pos
    if footer_start < len(content):
        content = content[:footer_start].strip()

    if '\n' in content:
        lines = content.split('\n')
    else:
        lines = re.split(r'[\s\t]{2,}', content)
        if len(lines) == 1 and len(content) > 500:
            lines = content.split(' ')

    filtered_lines = []
    for line in lines:
        line_stripped = line.strip()
        if any(keyword in line_stripped for keyword in footer_keywords):
            break
        if not any(keyword in line_stripped for keyword in nav_keywords):
            filtered_lines.append(line)

    return '\n'.join(filtered_lines).strip()


def _apply_generic_footer_truncation(content, high_conf_keywords, low_conf_keywords):
    """Shared footer-truncation logic used by save_news_to_file.

    Scans the tail portion of `content` for high/low confidence footer keywords and
    strips from the left-most match onwards. Returns the (possibly shorter) content.
    """
    if not content:
        return ""
    footer_start = len(content)
    if len(content) > 100:
        high_start = int(len(content) * 4 / 5)
        search_high = content[high_start:]
        for keyword in high_conf_keywords:
            pos = search_high.rfind(keyword)
            if pos != -1:
                actual_pos = high_start + pos
                if actual_pos < footer_start:
                    footer_start = actual_pos
        low_start = int(len(content) * 9 / 10)
        search_low = content[low_start:]
        for keyword in low_conf_keywords:
            pos = search_low.rfind(keyword)
            if pos != -1:
                actual_pos = low_start + pos
                if actual_pos < footer_start:
                    footer_start = actual_pos
    if footer_start < len(content):
        content = content[:footer_start].strip()
    return content


def save_news_to_file(news_list, output_file):
    """Serialize a list of news dicts to the canonical WebGrep .txt output format.

    Also applies a two-tier footer-keyword truncation pass on each article body:
    high-confidence keywords in the last 1/5 and low-confidence keywords in the last
    1/10, so the tail of generic sites doesn't leak footer noise into the output.
    """
    high_conf_keywords = [
        'Featured Stories',
        'Used Cars',
        'Here\'s our 2026 list',
        'Subscribe to Automotive News',
        'Subscribe to Electrek',
        'FTC: We use income earning auto affiliate links',
        'More from Electrek',
        'Share this Story',
        'Sponsored Content',
        'Got a tip for us? Email:',
        'Subscribe to InsideEVs',
        'Motorsport Network. All rights reserved',
        'Add InsideEVs as a preferred source in Google',
        'Top comments',
        'Comment (',
        'Article Sidebar',
        'RECOMMENDED FOR YOU',
        'View all comments',
        'GO TO COMMENTS',
        'Sponsored',
        'Trending Articles',
        'Most Read',
        'Stay informed with our newsletter',
        'Subscribe to Not a Tesla App',
        'Top Stories',
        'Latest Tesla News',
        'Related Articles',
        'About Not a Tesla App',
        'Not a Tesla App on',
        'Tesla News, Software Updates, Rumors and Tips',
    ]
    low_conf_keywords = [
        'Follow us on',
        'Copyright',
        'Privacy Policy',
        'Privacy Request',
        'Terms and Conditions',
        'Return to homepage',
        'Footer',
        'About Us',
        'Advertise',
        'Comments',
        'Guides',
        'More On This',
    ]

    with open(output_file, 'w', encoding='utf-8') as f:
        for i, news in enumerate(news_list, 1):
            if news is None:
                continue
            f.write(f"===== 新闻 {i} =====\n")
            f.write(f"标题: {news.get('title', '未知标题')}\n")
            f.write(f"时间: {news.get('time', '未知时间')}\n")
            f.write(f"链接: {news.get('url', '未知链接')}\n")

            content = news.get('content', '无内容')
            content = content.replace('Skip to main content', '').strip()
            content = _apply_generic_footer_truncation(
                content, high_conf_keywords, low_conf_keywords
            )

            f.write(f"内容:\n{content}\n")
            f.write("\n" + "=" * 50 + "\n\n")


def resolve_path(candidate_path, base_dirs):
    """Resolve a possibly relative path against an ordered list of base directories.

    Returns the first existing absolute path, or the absolute form of the candidate
    if no base yields an existing file. Used by Preflight checks and prompt-file loading.
    """
    if os.path.isabs(candidate_path):
        return candidate_path
    for base in base_dirs:
        abs_path = os.path.abspath(os.path.join(base, candidate_path))
        if os.path.exists(abs_path):
            return abs_path
    return os.path.abspath(candidate_path)


def _create_retry_session(
    retries=7,
    backoff_factor=1,
    status_forcelist=(500, 502, 503, 504),
    timeout=30
):
    """Create a requests.Session with automatic retries and a default timeout.

    - retries: max retry attempts (default 7)
    - backoff_factor: exponential backoff; interval = factor * 2^(retry-1) seconds
    - status_forcelist: HTTP status codes that trigger a retry
    - timeout: default per-request timeout in seconds
    """
    session = requests.Session()

    retry_strategy = Retry(
        total=retries,
        backoff_factor=backoff_factor,
        status_forcelist=status_forcelist,
        allowed_methods=["HEAD", "GET", "OPTIONS", "POST"],
        raise_on_status=False,
    )

    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    session._timeout = timeout
    return session


_retry_session = _create_retry_session()


def parse_news_file_generic(filename):
    """Parse a WebGrep-produced news txt file.

    Kept here as a single source of truth; AnalysisGrepOutput.parse_news_file and
    OutputReport.parse_news_file are currently duplicates but import their own copy
    from AnalysisGrepOutput / WebGrep respectively. Callers may import from either
    location without breaking changes.
    """
    with open(filename, 'r', encoding='utf-8') as f:
        content = f.read()

    content = re.sub(r'\n\s*\n+', '\n\n', content)

    news_pattern = r'===== 新闻 (\d+) ====='
    news_sections = re.split(news_pattern, content)

    news_list = []
    for i in range(1, len(news_sections), 2):
        if i + 1 < len(news_sections):
            news_content = news_sections[i + 1]

            title_match = re.search(r'标题: (.+)', news_content)
            title = title_match.group(1).strip() if title_match else "未知标题"

            time_match = re.search(r'时间: (.+)', news_content)
            news_time = time_match.group(1).strip() if time_match else "未知时间"

            link_match = re.search(r'链接: (.+)', news_content)
            link = link_match.group(1).strip() if link_match else ""

            content_match = re.search(r'内容:\n(.+)', news_content, re.DOTALL)
            news_text = content_match.group(1).strip() if content_match else ""

            news_list.append({
                'title': title,
                'time': news_time,
                'link': link,
                'content': news_text,
            })
    return news_list
