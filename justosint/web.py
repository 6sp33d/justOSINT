"""Plain web requests: fetching pages (with cookies kept for the session) and downloading files."""

from __future__ import annotations

import http.client
import http.cookiejar
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

from . import __version__
from .links import plain_ascii

# What the search engines and the target site are sent, unless --user-agent says otherwise
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/138.0.0.0 Safari/537.36"
)
# What a service that is made to be used by programs (the Internet Archive) is sent
PROGRAM_USER_AGENT = "justOSINT/" + __version__

# No answer is read beyond these sizes: a server must not be able to fill the memory or the disk
MAX_PAGE_BYTES = 64 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024
# ... and no download may take longer than this (the timeout only limits the wait for the next piece)
MAX_DOWNLOAD_SECONDS = 30 * 60

# Everything a broken or hostile server can make urllib, http.client and zlib raise
_REQUEST_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, EOFError, zlib.error)


class FetchError(Exception):
    """A request that did not produce a page. status is the HTTP status, or 0 if there was no answer.
    unreachable is True if the server did not take up the connection before the time ran out: every
    request to it would wait as long. Not for a server that answered with a redirect."""

    def __init__(self, message, status=0, unreachable=False):
        super().__init__(message)
        self.status = status
        self.unreachable = unreachable


class Cancelled(Exception):
    """A download that was called off (see Cancel). Nothing of it is kept."""


class Cancel:
    """Lets one thread call off the downloads that other threads are running. A download that is
    called off stops at its next piece and keeps nothing, and none is completed afterwards."""

    def __init__(self):
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._partials = set()  # the working files of the downloads under way

    def call_off(self):
        with self._lock:
            self._event.set()

    @property
    def called_off(self):
        return self._event.is_set()

    def wait(self, seconds):
        """Wait, but raise Cancelled as soon as the downloads are called off."""
        if self._event.wait(max(0.0, seconds)):
            raise Cancelled()

    def leftovers(self):
        """The working files of downloads that have not yet stopped."""
        with self._lock:
            return set(self._partials)

    def _begin(self, partial):
        with self._lock:
            if self._event.is_set():
                raise Cancelled()
            self._partials.add(partial)

    def _check(self):
        if self._event.is_set():
            raise Cancelled()

    def _complete(self, partial, destination):
        # Under the lock: once call_off has returned, no download is completed any more
        with self._lock:
            self._partials.discard(partial)
            if self._event.is_set():
                raise Cancelled()
            os.replace(partial, destination)

    def _end(self, partial):
        with self._lock:
            self._partials.discard(partial)


class SaveError(Exception):
    """A downloaded file could not be written on this computer (the disk is full, the folder is not
    writable). Unlike FetchError this says nothing about the server."""


class _SavedFile:
    """The file a download is written to. A failure to write it is told apart from a failed request."""

    def __init__(self, path, destination):
        self._destination = destination
        try:
            self._file = open(path, "wb")
        except OSError as error:
            raise SaveError(self._problem(error))

    def _problem(self, error):
        return "%s could not be written (%s)" % (self._destination, error)

    def write(self, block):
        try:
            self._file.write(block)
        except OSError as error:
            raise SaveError(self._problem(error))

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        try:
            self._file.close()
        except OSError as error:
            if kind is None:
                raise SaveError(self._problem(error))


class Page:
    def __init__(self, status, text, url):
        self.status = status
        self.text = text
        self.url = url


def _reason(error):
    """A short, one-line description of what went wrong. Part of it can be text the server sent."""
    if isinstance(error, urllib.error.HTTPError):
        text = "HTTP %s %s" % (error.code, error.reason)
    elif isinstance(error, urllib.error.URLError):
        text = str(error.reason)
    elif isinstance(error, http.client.HTTPException):
        text = "the server's answer could not be read (%s)" % (str(error).strip() or error.__class__.__name__)
    elif isinstance(error, (EOFError, zlib.error)):
        text = "the compressed answer is damaged"
    else:
        text = str(error) or error.__class__.__name__
    text = " ".join(text.split())
    return text if len(text) <= 200 else text[:200] + "..."


def _unreachable(error, request):
    """Whether a failed request timed out before the server took up the connection. A name that is
    not known or a refused connection fail at once, and cost nothing to try again; and a lookup that
    fails can be a passing fault of the network."""
    if not isinstance(error, urllib.error.URLError) or isinstance(error, urllib.error.HTTPError):
        return False
    # urllib notes on the request every redirect it follows: then the server of the link has answered
    if getattr(request, "redirect_dict", None):
        return False
    return isinstance(error.reason, (socket.timeout, TimeoutError))


def _megabytes(size):
    return "%d MB" % (size // (1024 * 1024))


class _WebRedirectsOnly(urllib.request.HTTPRedirectHandler):
    """urllib would also follow a redirect to an ftp: address. Only http and https are wanted here."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() not in ("http", "https"):
            raise urllib.error.HTTPError(newurl, code, "redirect to a link that is not http or https", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Leaves a redirect unfollowed, so that the answer itself can be looked at."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def redirect_target(url, user_agent=PROGRAM_USER_AGENT, timeout=30):
    """Ask for an address and report where the answer points to, without going there.

    Returns (HTTP status, the address the answer redirects to or None). Raises FetchError if there is
    no answer.
    """
    try:
        url = plain_ascii(url.strip())
        if urllib.parse.urlsplit(url).scheme.lower() not in ("http", "https"):
            raise FetchError("not an http or https link")
        request = urllib.request.Request(url)
        if user_agent:
            request.add_header("User-Agent", user_agent)
        opener = urllib.request.build_opener(_NoRedirects())
        try:
            with opener.open(request, timeout=timeout) as response:
                return response.status, None
        except urllib.error.HTTPError as error:
            status, location = error.code, error.headers.get("Location") if error.headers else None
            error.close()
            if status in (301, 302, 303, 307, 308) and location:
                return status, urllib.parse.urljoin(url, location.strip())
            return status, None
    except _REQUEST_ERRORS as error:
        raise FetchError(_reason(error))


def _expected_length(response):
    """The number of bytes the server announced, or None if it did not say."""
    if "chunked" in (response.headers.get("Transfer-Encoding") or "").lower():
        return None
    length = (response.headers.get("Content-Length") or "").strip()
    return int(length) if length.isdigit() else None


def _is_gzip(response):
    return (response.headers.get("Content-Encoding") or "").strip().lower() in ("gzip", "x-gzip")


def _read_page(response, limit):
    body = response.read(limit + 1)
    if len(body) > limit:
        raise FetchError("the answer is larger than %s" % _megabytes(limit))
    expected = _expected_length(response)
    if expected is not None and len(body) < expected:
        raise FetchError("the connection closed after %d of %d bytes" % (len(body), expected))
    if _is_gzip(response):
        unpacker = zlib.decompressobj(16 + zlib.MAX_WBITS)
        body = unpacker.decompress(body, limit + 1)
        if len(body) > limit:
            raise FetchError("the answer unpacks to more than %s" % _megabytes(limit))
        if not unpacker.eof:
            raise FetchError("the compressed answer is cut off")
    return body


class Fetcher:
    """Fetches pages and keeps the cookies a site sets, the way one browser session would."""

    def __init__(self, user_agent=DEFAULT_USER_AGENT, timeout=60):
        self.user_agent = user_agent
        self.timeout = timeout
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), _WebRedirectsOnly()
        )

    def get(self, url, timeout=None):
        return self._open(url, None, timeout)

    def post(self, url, fields, timeout=None):
        """Send the fields the way a web form does."""
        return self._open(url, urllib.parse.urlencode(fields).encode("ascii"), timeout)

    def _open(self, url, data, timeout):
        try:
            request = urllib.request.Request(plain_ascii(url), data=data)
            if self.user_agent:
                request.add_header("User-Agent", self.user_agent)
            with self._opener.open(request, timeout=timeout or self.timeout) as response:
                body = _read_page(response, MAX_PAGE_BYTES)
                charset = response.headers.get_content_charset() or "utf-8"
                try:
                    text = body.decode(charset, errors="replace")
                except LookupError:
                    text = body.decode("utf-8", errors="replace")
                return Page(response.status, text, response.geturl())
        except urllib.error.HTTPError as error:
            reason, status = _reason(error), error.code
            error.close()
            raise FetchError(reason, status)
        except _REQUEST_ERRORS as error:
            raise FetchError(_reason(error))


def download(url, destination, user_agent=DEFAULT_USER_AGENT, verify_certificate=True, timeout=300,
             max_bytes=MAX_DOWNLOAD_BYTES, max_seconds=MAX_DOWNLOAD_SECONDS, cancel=None):
    """Download one address to a file. Raises FetchError (and leaves no partial file) if it fails, if the
    server closes the connection before the whole file has arrived, if the file is larger than max_bytes
    or if it takes longer than max_seconds. Raises SaveError if the file cannot be written on this computer.
    cancel, a Cancel, lets another thread call the download off: it then raises Cancelled.

    Target servers often have expired or self-signed certificates, so the caller can switch the
    certificate check off for them.
    """
    # The working file's name starts with a dot, which the name of a downloaded file never does
    # (see links.safe_file_name), so it cannot be a file that was downloaded before
    folder, name = os.path.split(destination)
    partial = os.path.join(folder, ".part-" + name)
    if cancel is not None:
        cancel._check()
    request = None
    try:
        url = plain_ascii(url.strip())
        if urllib.parse.urlsplit(url).scheme.lower() not in ("http", "https"):
            raise FetchError("not an http or https link")

        context = ssl.create_default_context()
        if not verify_certificate:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE

        request = urllib.request.Request(url)
        if user_agent:
            request.add_header("User-Agent", user_agent)
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), _WebRedirectsOnly())

        with opener.open(request, timeout=timeout) as response:
            expected = _expected_length(response)
            if expected is not None and expected > max_bytes:
                raise FetchError("the file is larger than %s" % _megabytes(max_bytes))
            # A server may compress the file on the way although it was not asked to
            unpacker = zlib.decompressobj(16 + zlib.MAX_WBITS) if _is_gzip(response) else None
            received = written = 0
            started = time.monotonic()
            if cancel is not None:
                cancel._begin(partial)
            with _SavedFile(partial, destination) as target:
                while True:
                    # read1 hands over what has arrived instead of waiting for a full block, so that the
                    # time limit is looked at even when a server sends a byte now and then
                    block = response.read1(1 << 16)
                    if cancel is not None:
                        cancel._check()
                    if not block:
                        break
                    if time.monotonic() - started > max_seconds:
                        raise FetchError("the download took longer than %d minutes" % (max_seconds // 60))
                    received += len(block)
                    if unpacker is not None:
                        block = unpacker.decompress(block)
                    written += len(block)
                    if written > max_bytes:
                        raise FetchError("the file is larger than %s" % _megabytes(max_bytes))
                    target.write(block)
            if expected is not None and received < expected:
                raise FetchError("the connection closed after %d of %d bytes" % (received, expected))
            if unpacker is not None and not unpacker.eof:
                raise FetchError("the compressed file is cut off")
        try:
            if cancel is None:
                os.replace(partial, destination)
            else:
                cancel._complete(partial, destination)
        except OSError as error:
            raise SaveError("%s could not be written (%s)" % (destination, error))
    except urllib.error.HTTPError as error:
        reason, status = _reason(error), error.code
        error.close()
        _remove(partial, cancel)
        raise FetchError(reason, status)
    except _REQUEST_ERRORS as error:
        _remove(partial, cancel)
        raise FetchError(_reason(error), unreachable=_unreachable(error, request))
    except BaseException:
        _remove(partial, cancel)
        raise


def _remove(path, cancel=None):
    try:
        os.remove(path)
    except OSError:
        pass
    if cancel is not None:
        cancel._end(path)
