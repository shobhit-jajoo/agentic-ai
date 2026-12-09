import re
import unicodedata
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from app.config import get_settings

_SUFFIXES = re.compile(
    r"\b(private limited|pvt\.? ltd\.?|limited|ltd\.?|inc\.?|llc|technologies|technology|labs|ai|hq)\b"
)


def normalize_name(name: str) -> str:
    n = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    n = n.replace("&", " and ")
    n = _SUFFIXES.sub(" ", n)
    n = re.sub(r"[^a-z0-9]+", "", n)
    return n or name.lower().strip()


def normalize_domain(url_or_domain: str | None) -> str | None:
    if not url_or_domain:
        return None
    s = url_or_domain.strip().lower()
    if "://" not in s:
        s = "http://" + s
    host = urlparse(s).hostname or ""
    host = host.removeprefix("www.")
    if "." not in host:
        return None
    return host


def normalize_url(url: str | None) -> str | None:
    if not url or not url.strip():
        return None
    url = url.strip()
    return url if "://" in url else "https://" + url


def email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].lower().strip()


def http_client(timeout: float = 20.0) -> httpx.Client:
    return httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": get_settings().user_agent, "Accept-Language": "en"},
    )


def html_to_text(html: str, max_chars: int = 15000) -> str:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
        tag.decompose()
    text = soup.get_text("\n", strip=True)
    text = re.sub(r"\n{2,}", "\n", text)
    return text[:max_chars]


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_INTERESTING_LINK = re.compile(r"about|team|company|careers|jobs|founder|people|product|platform", re.I)


def fetch_site(url: str, max_pages: int = 3) -> dict:
    """Fetch a homepage plus a few relevant same-site pages.

    Returns {"pages": [{"url", "text"}], "emails": [...], "final_url": str}.
    """
    pages, emails = [], set()
    with http_client() as client:
        resp = client.get(url)
        resp.raise_for_status()
        final_url = str(resp.url)
        home_domain = normalize_domain(final_url)
        soup = BeautifulSoup(resp.text, "lxml")
        pages.append({"url": final_url, "text": html_to_text(resp.text)})
        emails.update(_emails_from(resp.text, home_domain))

        candidates = []
        for a in soup.find_all("a", href=True):
            href = urljoin(final_url, a["href"]).split("#")[0]
            if normalize_domain(href) != home_domain or href.rstrip("/") == final_url.rstrip("/"):
                continue
            label = f"{a.get_text(' ', strip=True)} {href}"
            if _INTERESTING_LINK.search(label) and href not in candidates:
                candidates.append(href)
        for href in candidates[: max_pages - 1]:
            try:
                r = client.get(href)
                if r.status_code == 200 and "html" in r.headers.get("content-type", ""):
                    pages.append({"url": str(r.url), "text": html_to_text(r.text, 8000)})
                    emails.update(_emails_from(r.text, home_domain))
            except httpx.HTTPError:
                continue
    return {"pages": pages, "emails": sorted(emails), "final_url": final_url}


def _emails_from(html: str, domain: str | None) -> set[str]:
    found = set()
    for m in EMAIL_RE.findall(html):
        m = m.lower().strip(".")
        if domain and email_domain(m).endswith(domain) and not m.endswith((".png", ".jpg", ".webp")):
            found.add(m)
    return found


NUMBER_RE = re.compile(r"(?<![\w.])(\d+(?:[.,]\d+)*)\s*(%|x|k|m|mn|million|cr|crore|ms|\+)?", re.I)


def extract_numbers(text: str) -> set[str]:
    """Numbers as normalized strings (commas removed); ignores single digits 0-9."""
    out = set()
    for num, _unit in NUMBER_RE.findall(text or ""):
        n = num.replace(",", "")
        if len(n.replace(".", "")) >= 2:
            out.add(n)
    return out


URL_RE = re.compile(r"https?://[^\s)>\]]+|(?:github\.com|linkedin\.com)/[^\s)>\]]+", re.I)


def extract_urls(text: str) -> set[str]:
    return {u.rstrip(".,;").lower().removeprefix("https://").removeprefix("http://").removeprefix("www.")
            for u in URL_RE.findall(text or "")}
