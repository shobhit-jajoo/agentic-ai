"""HTML version of an outgoing email: the same text, with a line of links (portfolio, LinkedIn, GitHub)
shown as small buttons. The plain-text version is always sent too; this only changes how links look."""

import html
import re

from app.utils import URL_RE

_SEPARATORS = re.compile(r"[\s|·•,/–-]+")
_KNOWN = {"linkedin.com": "LinkedIn", "github.com": "GitHub"}
_LABELS = {"linkedin": "LinkedIn", "github": "GitHub", "portfolio": "Portfolio", "website": "Website"}

_BUTTON = ("display:inline-block;padding:5px 14px;margin:0 6px 6px 0;border:1px solid #d0d7de;"
           "border-radius:6px;background:#f6f8fa;color:#1f2328;text-decoration:none;font-size:13px")
_WRAPPER = "font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.5;color:#222"


def _href(url: str) -> str:
    return url if url.lower().startswith(("http://", "https://")) else f"https://{url}"


def _key(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", url.lower()).rstrip("/")


def _label(url: str, labels: dict[str, str]) -> str:
    if (lab := labels.get(_key(url))):
        return _LABELS.get(lab.lower(), lab.strip().title())
    host = _key(url).split("/")[0]
    return _KNOWN.get(host, "Portfolio")


def render_html(body: str, profile_links: list[dict] | None = None) -> str:
    labels = {_key(link["url"]): link.get("label") or "" for link in (profile_links or []) if link.get("url")}
    out = []
    for line in body.split("\n"):
        urls = URL_RE.findall(line)
        if urls and not _SEPARATORS.sub("", URL_RE.sub("", line)):
            # a line made only of links -> buttons
            out.append("".join(
                f'<a href="{html.escape(_href(u), quote=True)}" style="{_BUTTON}">{html.escape(_label(u, labels))}</a>'
                for u in urls))
            continue
        parts, pos = [], 0
        for m in URL_RE.finditer(line):  # links inside a sentence stay as visible URLs
            parts.append(html.escape(line[pos:m.start()]))
            parts.append(f'<a href="{html.escape(_href(m.group()), quote=True)}">{html.escape(m.group())}</a>')
            pos = m.end()
        parts.append(html.escape(line[pos:]))
        out.append("".join(parts))
    return f'<div style="{_WRAPPER}">' + "<br>\n".join(out) + "</div>"
