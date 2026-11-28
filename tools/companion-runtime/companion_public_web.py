"""Read text from explicitly allowlisted official public HTTPS pages."""

from __future__ import annotations

from html.parser import HTMLParser
import http.client
from email.message import Message
import ipaddress
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit
import ssl


_TRUSTED_HOSTS = frozenset({"science.nasa.gov", "iana.org", "www.iana.org", "plato.stanford.edu"})
_MAX_BYTES = 512 * 1024
_MAX_CHARS = 20_000
_MAX_LINKS = 50
_MAX_LOCAL_FILTER_LINKS = 4096
_TIMEOUT_SECONDS = 8
_USER_AGENT = "CodexTeam-CompanionPublicWeb/1.0"
_SKIP_TAGS = frozenset({
    "head", "title", "script", "style", "noscript", "svg", "template",
    "nav", "header", "footer", "menu",
})
_BLOCK_TAGS = frozenset({
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl",
    "dt", "figcaption", "figure", "footer", "h1", "h2", "h3", "h4", "h5",
    "h6", "header", "hr", "li", "main", "nav", "ol", "p", "section", "td",
    "th", "tr", "ul",
})


def _hostname(value: str) -> str:
    if not isinstance(value, str) or not value or value.endswith("."):
        raise ValueError("host_invalid")
    try:
        host = value.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ValueError("host_invalid") from None
    if len(host) > 253 or any(not label or len(label) > 63 for label in host.split(".")):
        raise ValueError("host_invalid")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise ValueError("ip_literal_refused")
    return host


def _normalize_allowlist(allowed_hosts) -> tuple[str, ...]:
    if isinstance(allowed_hosts, (str, bytes)):
        raise ValueError("allowlist_invalid")
    try:
        hosts = {_hostname(host) for host in allowed_hosts}
    except (TypeError, ValueError):
        raise ValueError("allowlist_invalid") from None
    # The caller may narrow the scope, but cannot add arbitrary hosts to this reader.
    hosts.intersection_update(_TRUSTED_HOSTS)
    if not hosts:
        raise ValueError("allowlist_not_trusted")
    return tuple(sorted(hosts))


def _parse_url(url: str, allowed: tuple[str, ...]) -> tuple[str, str, int, str]:
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise ValueError("url_invalid")
    try:
        parts = urlsplit(url)
        host = _hostname(parts.hostname or "")
        port = parts.port
    except (UnicodeError, ValueError):
        raise ValueError("url_invalid") from None
    if parts.scheme.lower() != "https":
        raise ValueError("https_required")
    if parts.username is not None or parts.password is not None:
        raise ValueError("credentials_refused")
    if port not in (None, 443):
        raise ValueError("port_refused")
    if host not in allowed:
        raise ValueError("host_not_allowed")
    path = parts.path or "/"
    if not path.startswith("/"):
        raise ValueError("url_invalid")
    source = urlunsplit(("https", host, path, parts.query, ""))
    target = path + ("?" + parts.query if parts.query else "")
    return source, host, 443, target


def _public_addresses(host: str, port: int):
    try:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise ValueError("dns_lookup_failed") from None
    addresses = []
    seen = set()
    for family, socktype, proto, _canonname, sockaddr in records:
        address = sockaddr[0]
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            raise ValueError("dns_address_invalid") from None
        if not parsed.is_global:
            raise ValueError("nonpublic_address_refused")
        key = (family, sockaddr)
        if key not in seen:
            addresses.append((family, socktype, proto, sockaddr))
            seen.add(key)
    if not addresses:
        raise ValueError("dns_no_address")
    return addresses


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect to one vetted DNS result while retaining hostname TLS verification."""

    def __init__(self, host: str, family: int, socktype: int, proto: int, sockaddr):
        super().__init__(host, port=443, timeout=_TIMEOUT_SECONDS,
                         context=ssl.create_default_context())
        self._address = (family, socktype, proto, sockaddr)

    def connect(self):
        family, socktype, proto, sockaddr = self._address
        raw = socket.socket(family, socktype, proto)
        raw.settimeout(self.timeout)
        try:
            raw.connect(sockaddr)
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            raw.close()
            raise


class _TextExtractor(HTMLParser):
    def __init__(self, source: str, allowed: tuple[str, ...], *, collect_link_text: bool = False):
        super().__init__(convert_charrefs=True)
        self.source = source
        self.allowed = allowed
        self.parts: list[str] = []
        self.links: list[str] = []
        self.main_parts: list[str] = []
        self.main_links: list[str] = []
        self.link_labels: dict[str, str] = {}
        self._collect_link_text = collect_link_text
        self._active_link: str | None = None
        self._active_link_parts: list[str] = []
        self._skip_depth = 0
        self._main_depth = 0

    def _append(self, text):
        self.parts.append(text)
        if self._main_depth:
            self.main_parts.append(text)

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "main":
            self._main_depth += 1
        if tag in _BLOCK_TAGS:
            self._append(" ")
        links = self.main_links if self._main_depth else self.links
        if tag == "a" and len(links) < (_MAX_LOCAL_FILTER_LINKS if self._collect_link_text else _MAX_LINKS):
            href = next((value for name, value in attrs if name.lower() == "href"), None)
            if href:
                try:
                    link, _host, _port, _target = _parse_url(urljoin(self.source, href), self.allowed)
                except ValueError:
                    return
                if link not in links:
                    links.append(link)
                    if self._collect_link_text:
                        self._active_link = link
                        self._active_link_parts = []
                elif self._collect_link_text:
                    self._active_link = link
                    self._active_link_parts = []

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
        elif not self._skip_depth:
            if tag.lower() == "a" and self._collect_link_text and self._active_link:
                self.link_labels[self._active_link] = " ".join(" ".join(self._active_link_parts).split())[:300]
                self._active_link = None
                self._active_link_parts = []
            if tag in _BLOCK_TAGS:
                self._append(" ")
            if tag == "main" and self._main_depth:
                self._main_depth -= 1

    def handle_data(self, data):
        if not self._skip_depth and data:
            self._append(data)
            if self._collect_link_text and self._active_link:
                self._active_link_parts.append(data)

    def result(self) -> str:
        main = " ".join(" ".join(self.main_parts).split())
        return main or " ".join(" ".join(self.parts).split())


def _decode_html(data: bytes, content_type: str) -> str:
    metadata = Message()
    metadata["content-type"] = content_type
    charset = metadata.get_param("charset", header="content-type")
    try:
        return data.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def _failure(source: str, reason: str) -> dict:
    return {
        "status": "error",
        "source": source,
        "content_kind": None,
        "truncated": False,
        "reason": reason,
    }


def open_public_page(url: str, *, allowed_hosts, link_terms=None) -> dict:
    """Fetch one public HTML page without redirects, credentials, or subresources.

    ``allowed_hosts`` narrows a built-in trusted official-host set and matches
    exact hostnames. The socket timeout applies to connection/read operations;
    DNS resolution has no separate total deadline. Only the requested page is
    fetched; HTML links are returned as same-host candidates. Optional
    ``link_terms`` are applied locally to the returned page's anchor labels and
    URLs; they are never included in the request URL or headers.
    """
    if link_terms is not None:
        if (isinstance(link_terms, (str, bytes)) or not isinstance(link_terms, (list, tuple))
                or len(link_terms) > 8
                or any(not isinstance(term, str) or not term.strip() or len(term) > 80 for term in link_terms)):
            return _failure("", "link_filter_invalid")
        terms = tuple(term.casefold().strip() for term in link_terms)
    else:
        terms = ()
    source = ""
    try:
        allowed = _normalize_allowlist(allowed_hosts)
        source, host, port, target = _parse_url(url, allowed)
        addresses = _public_addresses(host, port)
    except (TypeError, ValueError) as exc:
        return _failure(source, str(exc) or "request_refused")

    response = None
    connection = None
    try:
        family, socktype, proto, sockaddr = addresses[0]
        connection = _PinnedHTTPSConnection(host, family, socktype, proto, sockaddr)
        connection.request("GET", target, headers={
            "Accept": "text/html,application/xhtml+xml",
            "User-Agent": _USER_AGENT,
            "Connection": "close",
        })
        response = connection.getresponse()
        if 300 <= response.status < 400:
            return _failure(source, "redirect_refused")
        if response.status < 200 or response.status >= 300:
            return _failure(source, f"http_status_{response.status}")
        content_type = response.getheader("Content-Type", "")
        metadata = Message()
        metadata["content-type"] = content_type
        media_type = (metadata.get_content_type() or "").lower()
        if media_type not in {"text/html", "application/xhtml+xml"}:
            return _failure(source, "content_type_not_html")
        raw = response.read(_MAX_BYTES + 1)
        byte_truncated = len(raw) > _MAX_BYTES
        html = _decode_html(raw[:_MAX_BYTES], content_type)
        parser = _TextExtractor(source, allowed, collect_link_text=link_terms is not None)
        parser.feed(html)
        parser.close()
        content = parser.result()
        if not content:
            return _failure(source, "empty_html_text")
        char_truncated = len(content) > _MAX_CHARS
        result = {
            "status": "ok",
            "source": source,
            "content_kind": "html_text",
            "content": content[:_MAX_CHARS],
            "truncated": byte_truncated or char_truncated,
            "reason": "",
        }
        links = parser.main_links or parser.links
        if terms:
            links = [link for link in links if any(
                term in (parser.link_labels.get(link, "") + " " + link).casefold()
                for term in terms)]
            links = links[:_MAX_LINKS]
        elif link_terms is None:
            links = links[:_MAX_LINKS]
        if links:
            result["links"] = links
        return result
    except (OSError, http.client.HTTPException, ssl.SSLError):
        return _failure(source, "network_or_tls_error")
    finally:
        if response is not None:
            response.close()
        if connection is not None:
            connection.close()

