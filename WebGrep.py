import argparse
import base64
import os
import plistlib
import random
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import BytesIO
from typing import Optional

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from OutputReport import parse_news_file, analyze_news, generate_report
from sites import SITE_REGISTRY, detect_site, extract_title_for, extract_time_for, extract_content_for, extract_list_for
from webgrep_utils import *
from webgrep_utils import _create_retry_session, is_error_page_title, is_error_page_content


@dataclass
class ScrapeContext:
    autonews_list_cache: list
    electrek_list_cache: list
    list_page_meta_cache: dict
    cache_lock: threading.Lock
    session: Optional[object] = None


_DEFAULT_CTX = ScrapeContext([], [], {}, threading.Lock())

_autonews_list_cache = _DEFAULT_CTX.autonews_list_cache
_electrek_list_cache = _DEFAULT_CTX.electrek_list_cache
_list_page_meta_cache = _DEFAULT_CTX.list_page_meta_cache
_cache_lock = _DEFAULT_CTX.cache_lock

_retry_session = _create_retry_session()


def _write_meta_cache(news_list, ctx: Optional[ScrapeContext] = None):
    ctx = ctx or _DEFAULT_CTX
    with ctx.cache_lock:
        for news in news_list:
            url = news.get('url', '')
            if not url:
                continue
            title = news.get('title', '')
            t = news.get('time', '')
            summary = news.get('content', '')
            if summary == '无摘要':
                summary = ''
            ctx.list_page_meta_cache[url] = {'title': title, 'time': t, 'summary': summary}


def extract_news_from_autohome_list(html_content, ctx: Optional[ScrapeContext] = None):
    news_list = extract_list_for(html_content, 'autohome', None)
    _write_meta_cache(news_list, ctx)
    return news_list


def extract_news_from_electrek_list(html_content, time_filter=None, ctx: Optional[ScrapeContext] = None):
    news_list = extract_list_for(html_content, 'electrek', time_filter)
    _write_meta_cache(news_list, ctx)
    return news_list


def extract_news_from_automotive_messefrankfurt_list(html_content, time_filter=None, ctx: Optional[ScrapeContext] = None):
    news_list = extract_list_for(html_content, 'automotive_messefrankfurt', time_filter)
    _write_meta_cache(news_list, ctx)
    return news_list


def extract_news_from_insideevs_list(html_content, time_filter=None, ctx: Optional[ScrapeContext] = None):
    news_list = extract_list_for(html_content, 'insideevs', time_filter)
    _write_meta_cache(news_list, ctx)
    return news_list


def extract_news_from_nottesla_list(html_content, time_filter=None, ctx: Optional[ScrapeContext] = None):
    news_list = extract_list_for(html_content, 'nottesla', time_filter)
    _write_meta_cache(news_list, ctx)
    return news_list


def extract_news_from_autonews_list(html_content, time_filter=None, ctx: Optional[ScrapeContext] = None):
    news_list = extract_list_for(html_content, 'autonews', time_filter)
    _write_meta_cache(news_list, ctx)
    return news_list


def is_news_link(url):
    url_lower = url.lower()

    if url_lower.startswith('data:'):
        return False

    excluded_extensions = ['.jpg', '.jpeg', '.png', '.gif', '.svg', '.ico', '.css', '.js', '.woff', '.woff2', '.ttf', '.eot', '.webp', '.avif', '.otf', '.mp4', '.mp3', '.wav', '.flac', '.webm', '.ogg', '.pdf', '.zip', '.gz', '.tar', '.rar', '.7z', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx']
    for ext in excluded_extensions:
        if url_lower.endswith(ext):
            return False

    excluded_paths = ['/static/', '/assets/', '/images/', '/img/', '/css/', '/js/', '/thumbnail/', '/uploads/', '/fonts/', '/font/', '/icons/', '/favicon/', '/media/', '/video/', '/audio/']
    for path in excluded_paths:
        if path in url_lower:
            return False

    excluded_params = ['format=jpg', 'format=png', 'format=gif', 'format=svg', 'format=webp', 'format=avif', 'x-bce-process=image', 'fvd=', 'primer=', 'ver=']
    for param in excluded_params:
        if param in url_lower:
            return False

    def get_domain_part(url_str):
        url_without_protocol = url_str.split('://')[-1] if '://' in url_str else url_str
        first_slash_pos = url_without_protocol.find('/')
        return url_without_protocol[:first_slash_pos] if first_slash_pos != -1 else url_without_protocol

    excluded_domains = ['img.', 'image.', 'static.', 'assets.', 'cdn.', 'hm.baidu.com', 'fonts.', 'font.']
    for domain in excluded_domains:
        if domain in url_lower:
            domain_part = get_domain_part(url_lower)
            if domain in domain_part:
                return False

    excluded_font_domains = [
        'typekit.net', 'use.typekit.net', 'fonts.googleapis.com', 'fonts.gstatic.com',
        'cdn.jsdelivr.net', 'fast.fonts.net', 'cloud.typography.com'
    ]
    for domain in excluded_font_domains:
        if domain in url_lower:
            domain_part = get_domain_part(url_lower)
            if domain in domain_part:
                return False

    excluded_avatar_domains = ['gravatar.com', 'secure.gravatar.com', 'avatar', 'identicon']
    for domain in excluded_avatar_domains:
        if domain in url_lower:
            domain_part = get_domain_part(url_lower)
            if domain in domain_part:
                return False

    excluded_ad_domains = [
        'fundingchoicesmessages.google.com', 'pagead2.googlesyndication.com',
        'adservice.google.com', 'googleads.g.doubleclick.net',
        'tpc.googlesyndication.com', 'ad.doubleclick.net',
        'ads.pubmatic.com', 'bid.g.doubleclick.net',
        'cm.g.doubleclick.net', 'googleadservices.com',
        'adnxs.com', 'ads.yahoo.com', 'amazon-adsystem.com',
        'aax.amazon-adsystem.com', 'c.amazon-adsystem.com'
    ]
    for domain in excluded_ad_domains:
        if domain in url_lower:
            domain_part = get_domain_part(url_lower)
            if domain in domain_part:
                return False

    excluded_embed_domains = [
        'videoplayerhub.com', 'player.vimeo.com', 'youtube.com/embed',
        'youtube-nocookie.com', 'players.brightcove.net',
        'cdn.jwplayer.com', 'content.jwplatform.com'
    ]
    for domain in excluded_embed_domains:
        if domain in url_lower:
            domain_part = get_domain_part(url_lower)
            if domain in domain_part:
                return False

    excluded_tracking_domains = [
        'analytics.', 'tracking.', 'stats.', 'metrics.', 'clarity.ms',
        'twitter.com', 't.co', 'facebook.com', 'linkedin.com',
        'doubleclick.net', 'google-analytics.com', 'googletagmanager.com',
        'adobe.com', 'hotjar.com', 'segment.io', 'mixpanel.com',
        'connect.facebook.net', 'pixel.', 'beacon.', 'sentry.io',
        'newrelic.com', 'nr-data.net'
    ]
    for domain in excluded_tracking_domains:
        if domain in url_lower:
            domain_part = get_domain_part(url_lower)
            if domain in domain_part:
                return False

    excluded_paths_news = ['/tougao/', '/?page=', '/register', '/login', '/search', '/icp.html', '/homepage', '/dd_number/', '/special/', '/special_category/', '/creator/', '/new-tech/C-', '/mikecrm.com/', '/avatar/', '/gallery.js', '/embed/']
    for path in excluded_paths_news:
        if path in url_lower:
            return False

    if re.search(r'/\d+\.jspx$', url_lower):
        return False

    excluded_sites = ['beian.miit.gov.cn', 'beian.gov.cn']
    for site in excluded_sites:
        if site in url_lower:
            return False

    site = detect_site(url)
    if site and site.key in ('autonews', 'electrek', 'automotive_messefrankfurt', 'insideevs', 'nottesla', 'autohome'):
        if site.is_news_link_cb:
            result = site.is_news_link_cb(url)
            if result is not None:
                return result

    if url_lower.endswith('/') or re.search(r'https?://[^/]+/?$', url_lower):
        return False

    parsed_path = url_lower.split('://')[-1] if '://' in url_lower else url_lower
    slash_count = parsed_path.count('/')
    if slash_count < 2:
        return False

    if re.search(r'/\d+', url_lower):
        return True

    news_paths = ['/news/', '/article/', '/post/', '/story/', '/detail/', '/view/']
    for path in news_paths:
        if path in url_lower:
            return True

    return False


def extract_links_from_file(filename, time_filter=None, ctx: Optional[ScrapeContext] = None):
    if filename.endswith('.webarchive'):
        return extract_links_from_webarchive(filename, time_filter, ctx)
    else:
        with open(filename, 'r', encoding='utf-8') as f:
            content = f.read()
        url_pattern = r'https?://[^\s<>"{}|\^`\[\]]+'
        links = re.findall(url_pattern, content)
        return list(set(links))


def extract_links_from_webarchive(filename, time_filter=None, ctx: Optional[ScrapeContext] = None):
    global _autonews_list_cache
    global _electrek_list_cache
    ctx = ctx or _DEFAULT_CTX
    if ctx.session is None:
        ctx.session = _retry_session
    try:
        with open(filename, 'rb') as f:
            plist = plistlib.load(f)

        links = []
        is_autohome_list = False
        is_autonews_list = False
        is_electrek_list = False
        is_automotive_messefrankfurt_list = False
        is_insideevs_list = False
        is_nottesla_list = False

        if 'WebMainResource' in plist:
            if 'WebResourceURL' in plist['WebMainResource']:
                main_url = plist['WebMainResource']['WebResourceURL']
                links.append(main_url)

                if 'autohome.com.cn/news/' in main_url:
                    is_autohome_list = True
                if 'autonews.com' in main_url and ('/news/' in main_url or main_url.endswith('autonews.com/') or main_url.endswith('autonews.com')):
                    is_autonews_list = True
                if 'electrek.co' in main_url:
                    is_electrek_list = True
                if 'automotive.messefrankfurt.com' in main_url and 'newsroom' in main_url:
                    is_automotive_messefrankfurt_list = True
                if 'insideevs.com' in main_url and ('/news/' in main_url or main_url.endswith('insideevs.com/') or main_url.endswith('insideevs.com')):
                    is_insideevs_list = True
                if 'notateslaapp.com' in main_url:
                    is_nottesla_list = True

        if 'WebMainResource' in plist and 'WebResourceData' in plist['WebMainResource']:
            try:
                data = plist['WebMainResource']['WebResourceData']
                if isinstance(data, bytes):
                    try:
                        html_content = data.decode('utf-8')
                    except UnicodeDecodeError:
                        try:
                            html_content = data.decode('gbk')
                        except UnicodeDecodeError:
                            html_content = data.decode('latin-1')

                    if is_autohome_list:
                        print("检测到autohome新闻列表页，直接提取新闻信息...")
                        news_list = extract_news_from_autohome_list(html_content, ctx)
                        if news_list:
                            work_dir = "work"
                            if not os.path.exists(work_dir):
                                os.makedirs(work_dir)
                            output_file = os.path.join(work_dir, f"autohome_news_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt")
                            save_news_to_file(news_list, output_file)
                            print(f"已从autohome新闻列表页提取 {len(news_list)} 条新闻并保存到 {output_file}")
                        soup = BeautifulSoup(html_content, 'html.parser')
                        for a_tag in soup.find_all('a', href=True):
                            href = a_tag['href']
                            if href.startswith('http'):
                                links.append(href)
                            elif href.startswith('//'):
                                links.append('https:' + href)
                            elif href.startswith('/') and not href.startswith('//'):
                                base_url = plist['WebMainResource']['WebResourceURL']
                                parsed = base_url.split('/')
                                if len(parsed) >= 3:
                                    links.append(f"{parsed[0]}//{parsed[2]}{href}")
                    elif is_autonews_list:
                        print("检测到autonews.com新闻列表页，直接提取新闻信息...")
                        news_list = extract_news_from_autonews_list(html_content, time_filter, ctx)
                        if news_list:
                            ctx.autonews_list_cache = news_list
                            for news in news_list:
                                links.append(news['url'])
                            print(f"已从autonews.com新闻列表页提取 {len(news_list)} 条新闻元信息，URL已加入统一处理队列")
                        else:
                            print("警告：未能从autonews.com新闻列表页提取到新闻，可能是因为新闻内容是通过JavaScript动态加载的")
                    elif is_electrek_list:
                        print("检测到electrek.co新闻列表页，直接提取新闻信息...")
                        news_list = extract_news_from_electrek_list(html_content, time_filter, ctx)
                        if news_list:
                            ctx.electrek_list_cache = news_list
                            for news in news_list:
                                links.append(news['url'])
                            print(f"已从electrek.co新闻列表页提取 {len(news_list)} 条新闻元信息，URL已加入统一处理队列")
                        else:
                            print("警告：未能从electrek.co新闻列表页提取到新闻")
                    elif is_automotive_messefrankfurt_list:
                        print("检测到automotive.messefrankfurt.com新闻列表页，直接提取新闻信息...")
                        news_list = extract_news_from_automotive_messefrankfurt_list(html_content, time_filter, ctx)
                        if news_list:
                            links = [news['url'] for news in news_list]
                            print(f"已从automotive.messefrankfurt.com新闻列表页提取 {len(news_list)} 条新闻元信息，URL已加入统一处理队列")
                        else:
                            print("警告：未能从automotive.messefrankfurt.com新闻列表页提取到新闻")
                    elif is_insideevs_list:
                        print("检测到insideevs.com新闻列表页，直接提取新闻信息...")
                        news_list = extract_news_from_insideevs_list(html_content, time_filter, ctx)
                        if news_list:
                            for news in news_list:
                                links.append(news['url'])
                            print(f"已从insideevs.com新闻列表页提取 {len(news_list)} 条新闻元信息，URL已加入统一处理队列")
                        else:
                            print("警告：未能从insideevs.com新闻列表页提取到新闻")
                    elif is_nottesla_list:
                        print("检测到notateslaapp.com新闻列表页，直接提取新闻信息...")
                        news_list = extract_news_from_nottesla_list(html_content, time_filter, ctx)
                        if news_list:
                            for news in news_list:
                                links.append(news['url'])
                            print(f"已从notateslaapp.com新闻列表页提取 {len(news_list)} 条新闻元信息，URL已加入统一处理队列")
                        else:
                            print("警告：未能从notateslaapp.com新闻列表页提取到新闻")
                    else:
                        soup = BeautifulSoup(html_content, 'html.parser')
                        for a_tag in soup.find_all('a', href=True):
                            href = a_tag['href']
                            if href.startswith('http'):
                                links.append(href)
                            elif href.startswith('//'):
                                links.append('https:' + href)
                            elif href.startswith('/') and not href.startswith('//'):
                                base_url = plist['WebMainResource']['WebResourceURL']
                                parsed = base_url.split('/')
                                if len(parsed) >= 3:
                                    links.append(f"{parsed[0]}//{parsed[2]}{href}")
            except Exception as e:
                print(f"解析HTML内容时出错: {str(e)}")

        valid_links = []
        for link in links:
            if is_news_link(link):
                valid_links.append(link)
        return list(set(valid_links))
    except Exception as e:
        print(f"解析webarchive文件时出错: {str(e)}")
        return []


def extract_news_content(url):
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
    }

    try:
        response = _retry_session.get(url, headers=headers, timeout=_retry_session._timeout)
        response.encoding = response.apparent_encoding
        soup = BeautifulSoup(response.text, 'html.parser')

        is_gasgoo = 'gasgoo.com' in url.lower()
        site = detect_site(url)
        site_key = site.key if site else 'fallback_generic'

        title = extract_title_for(soup, site_key, url)
        if (not title) and is_gasgoo:
            title_elem = soup.find('h1')
            if title_elem:
                title = title_elem.get_text().strip()

        need_skip_sites = ('autonews', 'electrek', 'insideevs', 'nottesla', 'autohome')
        if site_key in need_skip_sites and (not title or title == "未知标题" or is_error_page_title(title)):
            return None

        news_time = extract_time_for(soup, site_key, url)
        content = extract_content_for(soup, site_key, url)

        if not content:
            body = soup.find('body')
            if body:
                for script in body(['script', 'style']):
                    script.extract()
                content = body.get_text(separator='\n').strip()

        if content:
            content = re.sub(r'\s+', ' ', content).strip()
            if len(content) < 50 or "盖世汽车产业大数据" in content:
                content = None
            elif is_error_page_content(content):
                content = None

        return {
            'title': title or "未知标题",
            'time': news_time,
            'url': url,
            'content': content or "无法提取内容"
        }
    except Exception as e:
        return {
            'title': "获取失败",
            'time': "未知时间",
            'url': url,
            'content': f"获取内容时出错: {str(e)}"
        }


def process_link(link, index, total, lock, ctx: Optional[ScrapeContext] = None):
    ctx = ctx or _DEFAULT_CTX
    with lock:
        print(f"正在处理第 {index}/{total} 个链接: {link}")
    news = extract_news_content(link)

    with ctx.cache_lock:
        meta = ctx.list_page_meta_cache.get(link)

    if meta:
        meta_title = meta.get('title', '')
        meta_time = meta.get('time', '')
        meta_summary = meta.get('summary', '')

        if news is None:
            return {
                'title': meta_title or "未知标题",
                'time': meta_time or "未知时间",
                'url': link,
                'content': meta_summary or "无摘要",
            }

        title_is_invalid = (
            not news.get('title')
            or news.get('title') == "未知标题"
            or is_error_page_title(news.get('title'))
        )
        if title_is_invalid and meta_title:
            news['title'] = meta_title

        time_is_invalid = (
            not news.get('time')
            or news.get('time') == "未知时间"
        )
        if time_is_invalid and meta_time:
            news['time'] = meta_time

        content_is_invalid = (
            not news.get('content')
            or news.get('content') in ("无法提取内容", "无摘要")
            or is_error_page_content(news.get('content'))
        )
        if meta_summary:
            if content_is_invalid:
                news['content'] = meta_summary
            else:
                news['content'] = meta_summary + news['content']

    return news


def show_help():
    parser = argparse.ArgumentParser(description='WebGrep - 从webarchive文件中提取新闻内容')
    parser.add_argument('files', nargs='*', help='指定一个或多个webarchive文件')
    parser.add_argument('--dir', dest='directory', help='指定包含webarchive文件的目录，脚本会自动遍历该目录及其子目录中的所有.webarchive文件')
    parser.add_argument('--after', dest='after', help='只抓取指定时间之后的新闻，格式：YYYY-MM-DD HH:MM 或 YYYY-MM-DD')
    parser.add_argument('--before', dest='before', help='只抓取指定时间及之前的新闻，格式：YYYY-MM-DD HH:MM 或 YYYY-MM-DD')
    parser.print_help()
    print("")
    print("示例:")
    print("  python WebGrep.py web1.webarchive web2.webarchive web3.webarchive")
    print("  python WebGrep.py --dir /path/to/webarchives")
    print('  python WebGrep.py --after "2025-01-01 00:00"')
    print('  python WebGrep.py --after "2025-01-01"')
    print('  python WebGrep.py --before "2025-01-01 23:59"')
    print('  python WebGrep.py --before "2025-01-01"')
    print("  python WebGrep.py --help")
    print("")
    print("功能说明:")
    print("  - 从webarchive文件中提取新闻文章链接")
    print("  - 自动过滤掉非新闻链接（如图片、CSS、JS等资源）")
    print("  - 从新闻链接中提取标题、时间和正文内容")
    print("  - 支持多线程处理，提高效率")
    print("  - 支持按时间过滤新闻，只抓取指定时间之后的新闻")
    print("  - 支持按截止时间过滤新闻，只抓取指定时间及之前的新闻")
    print("  - 如果新闻时间无法解析，默认保留该新闻")
    print("  - 结果保存到work目录下的文本文件中")


def main():
    parser = argparse.ArgumentParser(description='WebGrep - 从webarchive文件中提取新闻内容')
    parser.add_argument('files', nargs='*', help='指定一个或多个webarchive文件')
    parser.add_argument('--dir', dest='directory', help='指定包含webarchive文件的目录')
    parser.add_argument('--after', dest='after', help='只抓取指定时间之后的新闻，格式：YYYY-MM-DD HH:MM 或 YYYY-MM-DD')
    parser.add_argument('--before', dest='before', help='只抓取指定时间及之前的新闻，格式：YYYY-MM-DD HH:MM 或 YYYY-MM-DD')

    args = parser.parse_args()
    run_webgrep(
        files=args.files,
        directory=args.directory,
        after=args.after,
        before=args.before,
    )


def run_webgrep(files=None, directory=None, after=None, before=None, work_dir="work", source_dir=None) -> dict:
    """返回 {"output_file": str, "news_count": int, "failed_count": int, "errors": list[str]} 等元数据。"""
    errors = []
    input_files = list(files) if files else []
    after_time_filter = None
    before_time_filter = None
    local_source_dir = source_dir

    ctx = ScrapeContext([], [], {}, threading.Lock())
    ctx.session = _retry_session

    if directory:
        if not os.path.isdir(directory):
            msg = f"错误: 目录 '{directory}' 不存在或不是一个目录"
            print(msg)
            errors.append(msg)
            return {"output_file": None, "news_count": 0, "failed_count": 0, "errors": errors}
        local_source_dir = directory
        input_files = find_webarchive_files(directory)
        if not input_files:
            msg = f"在目录 '{directory}' 中未找到任何.webarchive文件"
            print(msg)
            errors.append(msg)
            return {"output_file": None, "news_count": 0, "failed_count": 0, "errors": errors}
        print(f"在目录 '{directory}' 中找到 {len(input_files)} 个.webarchive文件")

    if after:
        time_str = after
        after_time_filter = parse_time_filter(time_str)
        if not after_time_filter:
            msg = f"错误: 无法解析时间参数 '{time_str}'，请使用格式：YYYY-MM-DD HH:MM 或 YYYY-MM-DD"
            print(msg)
            errors.append(msg)
            return {"output_file": None, "news_count": 0, "failed_count": 0, "errors": errors}
        print(f"时间过滤: 只抓取 {after_time_filter.strftime('%Y-%m-%d %H:%M')} 之后的新闻")

    if before:
        time_str = before
        before_time_filter = parse_time_filter(time_str, end_of_day=True)
        if not before_time_filter:
            msg = f"错误: 无法解析时间参数 '{time_str}'，请使用格式：YYYY-MM-DD HH:MM 或 YYYY-MM-DD"
            print(msg)
            errors.append(msg)
            return {"output_file": None, "news_count": 0, "failed_count": 0, "errors": errors}
        print(f"时间过滤: 只抓取 {before_time_filter.strftime('%Y-%m-%d %H:%M')} 及之前的新闻")

    if not input_files:
        print("使用方法: python WebGrep.py <文件1> [文件2] [文件3] ...")
        print("       或: python WebGrep.py --dir <目录>")
        print("       或: python WebGrep.py --after <日期时间>")
        print("       或: python WebGrep.py --before <日期时间>")
        print("       或: python WebGrep.py --help")
        print("示例: python WebGrep.py web1.webarchive web2.webarchive web3.webarchive")
        print("      : python WebGrep.py --dir /path/to/webarchives")
        print("      : python WebGrep.py --after '2025-01-01 00:00'")
        print("      : python WebGrep.py --before '2025-01-01'")
        print("      : python WebGrep.py --help")
        msg = "未提供任何输入文件或目录"
        errors.append(msg)
        return {"output_file": None, "news_count": 0, "failed_count": 0, "errors": errors}

    if after_time_filter and before_time_filter and after_time_filter > before_time_filter:
        msg = "错误: `--after` 时间不能晚于 `--before` 时间"
        print(msg)
        errors.append(msg)
        return {"output_file": None, "news_count": 0, "failed_count": 0, "errors": errors}

    for input_file in input_files:
        if not os.path.exists(input_file):
            msg = f"错误: 文件 '{input_file}' 不存在"
            print(msg)
            errors.append(msg)
            return {"output_file": None, "news_count": 0, "failed_count": 0, "errors": errors}

    all_links = []
    if len(input_files) > 1:
        with ThreadPoolExecutor(max_workers=min(len(input_files), 5)) as executor:
            file_futures = {
                executor.submit(extract_links_from_file, input_file, after_time_filter, ctx): input_file
                for input_file in input_files
            }
            for future in as_completed(file_futures):
                input_file = file_futures[future]
                try:
                    links = future.result()
                    print(f"从 '{input_file}' 找到 {len(links)} 个链接")
                    all_links.extend(links)
                except Exception as e:
                    msg = f"处理文件 '{input_file}' 时出错: {str(e)}"
                    print(msg)
                    errors.append(msg)
    else:
        for input_file in input_files:
            print(f"正在从文件 '{input_file}' 中提取链接...")
            links = extract_links_from_file(input_file, after_time_filter, ctx)
            print(f"从 '{input_file}' 找到 {len(links)} 个链接")
            all_links.extend(links)

    all_links = list(set(all_links))
    print(f"总共找到 {len(all_links)} 个唯一链接")

    news_list = []
    failed_count = 0

    if all_links:
        max_workers = 10
        print_lock = threading.Lock()

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(process_link, link, i+1, len(all_links), print_lock, ctx): link
                for i, link in enumerate(all_links)
            }

            for future in as_completed(futures):
                link = futures[future]
                try:
                    news = future.result()
                    if news and news.get('title') == "获取失败":
                        failed_count += 1
                        reason = news.get('content', '未知原因')
                        print(f"跳过失败链接: {link}")
                        print(f"  标题: {news.get('title', '未知标题')}")
                        print(f"  时间: {news.get('time', '未知时间')}")
                        print(f"  链接: {link}")
                        print(f"  失败原因: {reason}")
                    elif news:
                        if news.get('content') == "无法提取内容" or news.get('title') == "未知标题":
                            failed_count += 1
                            reason_parts = []
                            if news.get('title') == "未知标题":
                                reason_parts.append("标题未知")
                            if news.get('content') == "无法提取内容":
                                reason_parts.append("内容无法提取")
                            reason = "、".join(reason_parts)
                            print(f"跳过无效新闻: {link}")
                            print(f"  标题: {news.get('title', '未知标题')}")
                            print(f"  时间: {news.get('time', '未知时间')}")
                            print(f"  链接: {link}")
                            print(f"  失败原因: {reason}")
                        elif (
                            is_news_after_time(news.get('time'), after_time_filter)
                            and is_news_before_time(news.get('time'), before_time_filter)
                        ):
                            news_list.append(news)
                        else:
                            print(f"跳过新闻（不在时间范围内）: {news.get('title', '未知标题')}")
                except Exception as e:
                    failed_count += 1
                    msg = f"处理链接出错: {link}, 失败原因: {str(e)}"
                    print(msg)
                    errors.append(msg)
    else:
        print("未找到任何链接")
        return {"output_file": None, "news_count": 0, "failed_count": 0, "errors": errors}

    if not os.path.exists(work_dir):
        os.makedirs(work_dir)

    output_file = os.path.join(work_dir, f"news_output_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt")
    print(f"正在保存结果到 '{output_file}'...")
    save_news_to_file(news_list, output_file)
    print(f"完成! 已保存 {len(news_list)} 条新闻到 '{output_file}'")

    if failed_count > 0:
        print(f"\n警告: 共有 {failed_count} 个新闻抓取失败，可能是网络问题或链接无效")

    print("\n" + "=" * 50)
    print("正在生成新闻抓取统计报告...")
    print("=" * 50)
    try:
        report_news_list = parse_news_file(output_file)
        if report_news_list:
            report_analysis = analyze_news(report_news_list)
            generate_report(output_file, report_analysis)
        else:
            print("文件中未找到任何新闻条目，跳过统计报告生成。")
    except Exception as e:
        msg = f"生成统计报告时出错: {e}"
        print(msg)
        errors.append(msg)

    concat_input_file = output_file
    if local_source_dir:
        print("\n" + "=" * 50)
        print("正在拼接目录中的历史新闻txt作为补充输入...")
        print("=" * 50)

        supplemental_txt_files = []
        for root, _, filenames in os.walk(local_source_dir):
            for filename in filenames:
                if not filename.lower().endswith(".txt"):
                    continue
                file_path = os.path.abspath(os.path.join(root, filename))
                if os.path.abspath(output_file) == file_path:
                    continue
                try:
                    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                        sample = f.read(4096)
                    if "===== 新闻" not in sample:
                        continue
                except Exception:
                    continue
                supplemental_txt_files.append(file_path)

        if supplemental_txt_files:
            supplemental_txt_files.sort(key=os.path.getmtime)
            concat_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ConcatNews.py")
            concat_start_time = time.time()
            result = subprocess.run(
                [sys.executable, concat_script, output_file, *supplemental_txt_files],
                capture_output=False,
                text=True,
            )

            work_dir_for_concat = os.path.abspath(os.path.dirname(output_file) or work_dir)
            concat_outputs = []
            if result.returncode == 0 and os.path.isdir(work_dir_for_concat):
                for name in os.listdir(work_dir_for_concat):
                    if not (name.startswith("CONCAT_news_summary_") and name.endswith(".txt")):
                        continue
                    path = os.path.join(work_dir_for_concat, name)
                    try:
                        if os.path.getmtime(path) >= concat_start_time - 1:
                            concat_outputs.append(path)
                    except OSError:
                        continue

            if concat_outputs:
                concat_input_file = max(concat_outputs, key=os.path.getmtime)
                print(f"拼接完成，合并文件: {concat_input_file}")
            else:
                print("拼接失败或未找到合并输出文件，跳过拼接步骤")
        else:
            print("未在目录中找到可用的历史新闻txt，跳过拼接步骤")

    print("\n" + "=" * 50)
    print("正在进行新闻去重处理...")
    print("=" * 50)
    try:
        base_name = os.path.basename(output_file)
        dedup_name = base_name.replace("news_output_", "dedup_news_output_")
        dedup_output_file = os.path.join(os.path.dirname(output_file), dedup_name)

        dedup_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "DeduplicateNews.py")
        result = subprocess.run(
            [sys.executable, dedup_script, concat_input_file, "-o", dedup_output_file],
            capture_output=False,
            text=True
        )

        if result.returncode == 0 and os.path.exists(dedup_output_file):
            print("\n" + "=" * 50)
            print("正在生成去重后文件的统计报告（用于对比）...")
            print("=" * 50)
            dedup_report_news_list = parse_news_file(dedup_output_file)
            if dedup_report_news_list:
                dedup_report_analysis = analyze_news(dedup_report_news_list)
                generate_report(dedup_output_file, dedup_report_analysis)
            else:
                print("去重后文件中未找到任何新闻条目，跳过统计报告生成。")
        elif not os.path.exists(dedup_output_file):
            print("未发现重复新闻，去重文件未生成。")
    except Exception as e:
        msg = f"新闻去重处理时出错: {e}"
        print(msg)
        errors.append(msg)

    return {
        "output_file": output_file,
        "news_count": len(news_list),
        "failed_count": failed_count,
        "errors": errors,
    }


if __name__ == "__main__":
    main()
