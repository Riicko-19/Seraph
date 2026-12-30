"""
Agent 1: Discovery & Ingestion
15 Tools for fetching and processing regulatory content.

Security: All tools validate inputs, sanitize URLs, and have rate limits.
"""

import codecs
import hashlib
import re
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from bs4.dammit import EncodingDetector
import feedparser
import pypdf
from pydantic import BaseModel, HttpUrl

from seraphs.resilience import (
    CONNECT_TIMEOUT,
    MAX_PDF_PAGES,
    READ_TIMEOUT,
    USER_AGENT,
    fetch_bytes,
)
from utils.logger import get_logger

logger = get_logger(__name__)


class FetchResult(BaseModel):
    """Result from fetching content"""
    url: str
    status_code: int
    content: bytes
    headers: Dict[str, str]
    content_type: str
    encoding: str
    fetch_time: float


def detect_encoding(body: bytes, content_type: str) -> str:
    """Charset from the header, else from the page's own <meta>, else UTF-8.

    `requests` answers ISO-8859-1 when the header names no charset, which turns
    every rupee sign and curly quote on a UTF-8 page into mojibake. Names Python
    does not know are skipped rather than raising LookupError at decode time.
    """
    header = re.search(r"charset=[\"']?([\w.:-]+)", content_type, re.I)
    for name in (header and header.group(1),
                 EncodingDetector.find_declared_encoding(body, is_html=True)):
        try:
            if name:
                return codecs.lookup(name).name
        except LookupError:
            continue
    return "utf-8"


# =============================================================================
# TOOL 1: fetch_html
# =============================================================================

def fetch_html(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = READ_TIMEOUT,
) -> FetchResult:
    """
    Fetch HTML content from URL, under the Phase 3 fetch guards.

    `timeout` is now the READ timeout only. The connect timeout is separate and
    short: a single `timeout=30` means a server that completes the handshake and
    then dribbles one byte every 29 seconds holds the worker open indefinitely,
    which is exactly what an overloaded government site does.

    `fetch_bytes` additionally enforces robots.txt, one request in flight per
    host with a politeness delay, a global cap of four fetches, a 25 MB
    streamed size limit, and rejection of WAF challenge pages served with
    HTTP 200.

    Raises:
        ValueError: If URL is invalid
        requests.RequestException: If fetch fails
        ContentTooLarge / ChallengePage / RobotsDisallowed: guard tripped
    """
    # Validate URL
    parsed = urlparse(url)
    if not parsed.scheme in ['http', 'https']:
        raise ValueError(f"Invalid URL scheme: {parsed.scheme}")

    logger.info("fetching_html", url=url)
    start_time = time.time()

    try:
        response, body = fetch_bytes(
            url,
            headers=headers or {'User-Agent': USER_AGENT},
            connect_timeout=CONNECT_TIMEOUT,
            read_timeout=timeout,
        )

        fetch_time = time.time() - start_time

        result = FetchResult(
            url=url,
            status_code=response.status_code,
            content=body,
            headers=dict(response.headers),
            content_type=response.headers.get('Content-Type', 'text/html'),
            encoding=detect_encoding(body, response.headers.get('Content-Type', '')),
            fetch_time=fetch_time,
        )

        logger.info("fetch_success", url=url, size=len(body), time=fetch_time)
        return result

    except requests.RequestException as e:
        logger.error("fetch_failed", url=url, error=str(e))
        raise


# =============================================================================
# TOOL 2: fetch_pdf
# =============================================================================

def fetch_pdf(url: str, timeout: int = 60) -> bytes:
    """
    Download PDF file from URL, under the same guards as `fetch_html`.

    The 25 MB streamed cap matters most here: `response.content` on a large
    scanned circular reads the whole thing into memory before anyone can check
    its size, and the OOM kill takes the entire run with it.

    Args:
        url: URL to PDF
        timeout: READ timeout in seconds (connect timeout is separate)

    Returns:
        PDF content as bytes
    """
    logger.info("fetching_pdf", url=url)

    _response, body = fetch_bytes(
        url,
        headers={'User-Agent': USER_AGENT},
        connect_timeout=CONNECT_TIMEOUT,
        read_timeout=timeout,
        check_challenge=False,  # a PDF is not an HTML interstitial
    )

    # Verify it's actually a PDF
    if not body.startswith(b'%PDF'):
        raise ValueError("Response is not a valid PDF")

    logger.info("pdf_fetched", url=url, size=len(body))
    return body


# =============================================================================
# TOOL 3: fetch_api
# =============================================================================

def fetch_api(
    endpoint: str,
    auth_token: Optional[str] = None,
    params: Optional[Dict] = None,
) -> Dict:
    """
    Fetch JSON data from API endpoint.
    
    Args:
        endpoint: API endpoint URL
        auth_token: Optional Bearer token
        params: Query parameters
        
    Returns:
        JSON response as dict
    """
    headers = {'User-Agent': USER_AGENT}
    if auth_token:
        headers['Authorization'] = f'Bearer {auth_token}'

    response = requests.get(
        endpoint, headers=headers, params=params,
        timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
    )
    response.raise_for_status()

    return response.json()


# =============================================================================
# TOOL 4: fetch_rss
# =============================================================================

def fetch_rss(feed_url: str) -> List[Dict]:
    """
    Parse RSS feed and return items.
    
    Args:
        feed_url: URL to RSS feed
        
    Returns:
        List of feed items with title, link, published date
    """
    logger.info("fetching_rss", url=feed_url)

    # The bytes are fetched here rather than by feedparser. `feedparser.parse(url)`
    # fetches through urllib with NO timeout at all -- a regulator's feed server
    # that accepts the connection and then stalls hangs this worker until the
    # process is killed. Fetching first also puts RSS behind the same robots,
    # politeness and size guards as everything else.
    _response, body = fetch_bytes(feed_url, check_challenge=False)
    feed = feedparser.parse(body)

    items = []
    for entry in feed.entries:
        items.append({
            'title': entry.get('title', ''),
            'link': entry.get('link', ''),
            'published': entry.get('published', ''),
            'summary': entry.get('summary', ''),
        })
    
    logger.info("rss_parsed", url=feed_url, items=len(items))
    return items


# =============================================================================
# TOOL 5: extract_text_pdf
# =============================================================================

def extract_text_pdf(pdf_bytes: bytes, max_pages: int = MAX_PDF_PAGES) -> str:
    """
    Extract text from PDF using pypdf, up to `max_pages`.

    The cap is a CPU guard, not a memory one: pypdf extraction is roughly
    linear per page and a 4,000-page annual report would hold the single worker
    for the length of the run window. Truncation is announced in the text and
    logged, because a silently shortened document read as if it were whole is
    the sort of thing that loses an obligation on page 300.

    Args:
        pdf_bytes: PDF content as bytes
        max_pages: Page ceiling

    Returns:
        Extracted text
    """
    import io

    logger.info("extracting_pdf_text", size=len(pdf_bytes))

    pdf_file = io.BytesIO(pdf_bytes)
    pdf_reader = pypdf.PdfReader(pdf_file)
    total_pages = len(pdf_reader.pages)
    truncated = total_pages > max_pages

    text_parts = []
    for page in pdf_reader.pages[:max_pages]:
        text = page.extract_text()
        text_parts.append(text)

    if truncated:
        # Degrade capability, never truthfulness: the reader is told.
        text_parts.append(
            f"[TRUNCATED: {total_pages - max_pages} of {total_pages} pages not extracted "
            f"(page cap {max_pages})]"
        )
        logger.warning("pdf_truncated", pages=total_pages, extracted=max_pages)

    full_text = '\n\n'.join(text_parts)
    logger.info("pdf_text_extracted", pages=min(total_pages, max_pages),
                total_pages=total_pages, truncated=truncated, chars=len(full_text))

    return full_text


# =============================================================================
# TOOL 6: ocr_pdf_scanned (Placeholder - requires Tesseract)
# =============================================================================

def ocr_pdf_scanned(pdf_bytes: bytes, lang: str = 'eng') -> str:
    """
    OCR scanned PDF using Tesseract.
    
    Note: Requires tesseract-ocr to be installed on system.
    For MVP, returns placeholder. Full implementation needed for production.
    
    Args:
        pdf_bytes: PDF content
        lang: Language code (eng, hin, etc.)
        
    Returns:
        OCR'd text
    """
    # Placeholder for MVP
    logger.warning("ocr_not_implemented", message="OCR requires Tesseract setup")
    return "[OCR not implemented in MVP - requires Tesseract installation]"


# =============================================================================
# TOOL 7: list_links
# =============================================================================

def list_links(html: str, base_url: str) -> List[str]:
    """
    Extract all links from HTML.
    
    Args:
        html: HTML content
        base_url: Base URL for resolving relative links
        
    Returns:
        List of absolute URLs
    """
    soup = BeautifulSoup(html, 'lxml')
    links = []
    
    for a_tag in soup.find_all('a', href=True):
        href = a_tag['href']
        # Convert relative to absolute
        absolute_url = urljoin(base_url, href)
        links.append(absolute_url)
    
    logger.debug("links_extracted", count=len(links))
    return links


# =============================================================================
# TOOL 7b: extract_text_html
# =============================================================================

def extract_text_html(html: str) -> str:
    """Visible text from an HTML page, one block per line.

    `Snapshot.text` for html sources used to be `normalize_text(html)` -- the
    raw markup with its whitespace collapsed. Two consequences, both quiet:

      * The extractor's character budget went on `<script>`, `<style>` and
        navigation chrome instead of the regulation.
      * `normalize_text()` collapses every run of whitespace to one space, so
        the text was a SINGLE line and `text_diff()`'s line counts could never
        exceed one added and one removed however much prose changed.

    Line structure is preserved here rather than handed to `normalize_text()`,
    because the line is the unit the diff works in.
    """
    soup = BeautifulSoup(html, 'lxml')
    for tag in soup(['script', 'style', 'noscript']):
        tag.decompose()
    lines = (line.strip() for line in soup.get_text('\n').splitlines())
    return "\n".join(line for line in lines if line)


# =============================================================================
# TOOL 8: normalize_text
# =============================================================================

def normalize_text(raw_text: str) -> str:
    """
    Clean and normalize text.
    
    Removes:
    - Extra whitespace
    - Non-printable characters
    - Normalizes line endings
    
    Args:
        raw_text: Raw text
        
    Returns:
        Cleaned text
    """
    import re
    
    # Remove non-printable characters
    text = ''.join(char for char in raw_text if char.isprintable() or char.isspace())
    
    # Normalize whitespace
    text = re.sub(r'\s+', ' ', text)
    
    # Normalize line endings
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    
    return text.strip()


# =============================================================================
# TOOL 9: compute_sha256
# =============================================================================

def compute_sha256(content: str | bytes) -> str:
    """
    Compute SHA-256 hash of content.
    
    Args:
        content: String or bytes to hash
        
    Returns:
        Hexadecimal hash string
    """
    if isinstance(content, str):
        content = content.encode('utf-8')
    
    hash_obj = hashlib.sha256(content)
    return hash_obj.hexdigest()


# =============================================================================
# TOOL 10: capture_dom_tree
# =============================================================================

def capture_dom_tree(html: str) -> Dict:
    """
    Capture DOM structure for change detection.
    
    Returns simplified tree with:
    - Tag names
    - Hierarchy depth
    - Text content hashes
    
    Args:
        html: HTML content
        
    Returns:
        Dict representing DOM structure
    """
    soup = BeautifulSoup(html, 'lxml')
    
    def _build_tree(element, depth=0):
        if not hasattr(element, 'name'):
            return None
        
        node = {
            'tag': element.name,
            'depth': depth,
            'children_count': len(list(element.children)),
        }
        
        # Hash text content for comparison
        text = element.get_text(strip=True)
        if text:
            node['text_hash'] = compute_sha256(text)[:16]  # First 16 chars
        
        return node
    
    tree = _build_tree(soup.html if soup.html else soup)
    
    return tree or {}


# =============================================================================
# TOOL 11-15: Storage & Version Detection
# =============================================================================

# store_ipfs() removed in Phase 1: zero callers, and IPFS is gone from the
# ingest path. Raw bytes now go to a local blob named by their SHA-256
# (`Store.write_blob`) -- same content addressing, no daemon.


def detect_new_version(current_hash: str, last_hash: Optional[str]) -> bool:
    """
    Check if content has changed by comparing hashes.
    
    Args:
        current_hash: SHA-256 of current content
        last_hash: SHA-256 of previous content
        
    Returns:
        True if changed, False if same
    """
    if last_hash is None:
        return True  # First fetch
    
    return current_hash != last_hash


def validate_url(url: str) -> str:
    """
    Validate and sanitize URL.
    
    Security checks:
    - Must be HTTP/HTTPS
    - No file:// or javascript: schemes
    - Must have valid domain
    
    Args:
        url: URL to validate
        
    Returns:
        Sanitized URL
        
    Raises:
        ValueError: If URL is invalid
    """
    parsed = urlparse(url)
    
    if parsed.scheme not in ['http', 'https']:
        raise ValueError(f"Invalid URL scheme: {parsed.scheme}")
    
    if not parsed.netloc:
        raise ValueError(f"Invalid URL: missing domain")
    
    return url


def extract_metadata(html: str, content_type: str) -> Dict:
    """
    Extract document metadata (title, date, author, etc.).
    
    Args:
        html: HTML content
        content_type: MIME type
        
    Returns:
        Dict with metadata
    """
    soup = BeautifulSoup(html, 'lxml')
    
    metadata = {
        'title': None,
        'author': None,
        'date': None,
        'keywords': [],
    }
    
    # Extract title
    title_tag = soup.find('title')
    if title_tag:
        metadata['title'] = title_tag.get_text(strip=True)
    
    # Extract meta tags
    for meta in soup.find_all('meta'):
        name = meta.get('name', '').lower()
        content = meta.get('content', '')
        
        if name == 'author':
            metadata['author'] = content
        elif name == 'date':
            metadata['date'] = content
        elif name == 'keywords':
            metadata['keywords'] = [k.strip() for k in content.split(',')]
    
    return metadata
