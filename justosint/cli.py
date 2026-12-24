"""The command line: search, download, extract."""

from __future__ import annotations

import argparse
import atexit
import datetime
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse

try:
    import termios
except ImportError:  # Windows has no such thing, and no need of it
    termios = None

from . import BANNER, NAME, __version__, exif, links, sources
from .web import DEFAULT_USER_AGENT, PROGRAM_USER_AGENT, Cancel, Cancelled, FetchError, Fetcher, SaveError, download

SOURCES = ("archive", "bing", "duckduckgo")
BROWSER_ENGINES = ("google", "bing", "duckduckgo")
SOURCE_NAMES = {"archive": "Internet Archive", "bing": "Bing", "duckduckgo": "DuckDuckGo", "google": "Google"}

# Control characters, and the characters that reverse the direction of text
_UNPRINTABLE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


class _CtrlC:
    """Whether Ctrl+C is listened to.

    It is while something goes on that can take long and can be cut short: the search, a list of
    links being printed, a question, the downloads, the reading of metadata. It is not while what a
    search found is put together and stored, nor from the summary on. There Ctrl+C would stop
    nothing that takes long - it could only cost what the run was for. A second Ctrl+C typed right
    after the first is what lands in those moments, and with thousands of files they are not short.

    A terminal does something of its own when Ctrl+C is typed, whatever the program makes of it: it
    throws away the output that is still on its way to the screen. Lines printed an instant before,
    the summary among them, would never be seen. While Ctrl+C is unheard, the terminal is told to
    keep its output. When the program ends the terminal is put back as it was - after an interrupted
    run (see linger) only a moment later, because that is when a second Ctrl+C comes, and a slow
    screen may still be drawing the summary.
    """

    def __init__(self):
        self._listened = None  # what listened to Ctrl+C before it was turned away
        self._terminal = None  # the terminal that was told to keep its output
        self._at_exit = False  # whether the terminal is seen to when the program ends
        self.linger = 0.0  # seconds the terminal keeps its output after the program has ended
        self.output_gone = False  # the program that read the output has ended (see _output_gone)

    def unheard(self):
        """From now on Ctrl+C does nothing. If it was typed an instant ago and has not yet had its
        effect, KeyboardInterrupt is raised from here, and nothing is changed."""
        if self._listened is not None:
            return
        listened = signal.getsignal(signal.SIGINT)
        if listened is None:
            return  # not set from Python, so it could not be put back
        try:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        except ValueError:
            return  # not the main thread, which is the only one Ctrl+C reaches
        self._listened = listened
        self._terminal_keeps_output(True)

    def heard(self):
        """From now on Ctrl+C is listened to again, as it was before."""
        if self._listened is not None:
            self._terminal_keeps_output(False)
            listened, self._listened = self._listened, None
            signal.signal(signal.SIGINT, listened)

    def _terminal_keeps_output(self, keep):
        """Tell the terminal the output goes to not to throw output away when Ctrl+C is typed (its
        setting NOFLSH), or to do so again. Only a setting this program changed is changed back, and
        where there is no such terminal nothing happens."""
        if termios is None:
            return
        try:
            if keep and self._terminal is None:
                fd = sys.stdout.fileno()
                # Only the program in the foreground of a terminal has a say in its settings
                if not os.isatty(fd) or os.tcgetpgrp(fd) != os.getpgrp():
                    return
                settings = termios.tcgetattr(fd)
                if settings[3] & termios.NOFLSH:
                    return  # it keeps its output already, and that is not this program's to undo
                settings[3] |= termios.NOFLSH
                termios.tcsetattr(fd, termios.TCSANOW, settings)
                self._terminal = fd
                if not self._at_exit:
                    # The terminal is not left changed when the program ends
                    self._at_exit = True
                    atexit.register(self._at_the_end)
            elif not keep and self._terminal is not None:
                fd, self._terminal = self._terminal, None
                settings = termios.tcgetattr(fd)
                settings[3] &= ~termios.NOFLSH
                # A program that has been put in the background meanwhile would be stopped for changing
                # the terminal. With that signal held back it is not: what it changed, it changes back.
                blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
                try:
                    termios.tcsetattr(fd, termios.TCSANOW, settings)
                finally:
                    signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
        except (AttributeError, OSError, ValueError, termios.error):
            pass  # no terminal, or one that cannot be asked: nothing is changed

    def _at_the_end(self):
        # A terminal cannot be asked whether the screen has taken what was printed, so it is given a
        # moment. Ctrl+C is not listened to meanwhile.
        if self._terminal is not None and self.linger > 0:
            time.sleep(self.linger)
        self._terminal_keeps_output(False)

    @property
    def listened_to(self):
        """Whether Ctrl+C is listened to now, as far as this switch goes."""
        return self._listened is None


ctrl_c = _CtrlC()


def log(message=""):
    # Much of what is printed comes from outside: addresses, metadata, the error text of a server.
    # None of it may steer the terminal, so control characters are shown as "?".
    try:
        print(_UNPRINTABLE.sub("?", str(message)), flush=True)
    except BrokenPipeError:
        _output_gone()


def _output_gone():
    """The program that read the output has ended: "| tee run.log", which Ctrl+C ends as well, or
    "| head". Nothing more can be shown, but the run must not end in an error and lose what it found.
    From now on the output goes nowhere, and the run stops as after Ctrl+C. While Ctrl+C is not
    listened to, the run finishes what it is doing (storing what was found, the summary) and stops at
    the next step that could be cut short, before a question nobody would see."""
    ctrl_c.output_gone = True
    try:
        nowhere = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(nowhere, sys.stdout.fileno())
        finally:
            os.close(nowhere)
    except (AttributeError, OSError, ValueError):
        pass
    if ctrl_c.listened_to:
        raise KeyboardInterrupt


def counted(count, noun="file", verb=False):
    """A number with its noun: "1 file", "3 files". With verb: "1 file was", "3 files were"."""
    text = "%d %s" % (count, noun if count == 1 else noun + "s")
    if verb:
        text += " was" if count == 1 else " were"
    return text


def log_settings(rows):
    """Lines of the form "[*] Target domain : example.com", with the colons under each other."""
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        log("[*] %-*s : %s" % (width, name, value))


def log_table(title, rows, numbers=False, indent=4):
    """A title, and under it one indented line per row with the values in a column of their own.
    numbers=True puts the values against the right edge of their column, as in a table of counts."""
    log(title)
    if not rows:
        return
    names = max(len(str(name)) for name, _ in rows)
    values = max(len(str(value)) for _, value in rows)
    for name, value in rows:
        if numbers:
            log("%s%-*s  %*s" % (" " * indent, names, name, values, value))
        else:
            log("%s%-*s : %s" % (" " * indent, names, name, value))


def files_by_type(file_links, file_types):
    """How many of the links there are of each wanted file type: a list of (type, number), in the order
    the types were asked for. Links of no wanted type (a list of links can hold them) come last, as "other"."""
    counts = dict.fromkeys(file_types, 0)
    other = 0
    for link in file_links:
        file_type = links.file_type_of(link, file_types)
        if file_type is None:
            other += 1
        else:
            counts[file_type] += 1
    rows = [(file_type, counts[file_type]) for file_type in file_types]
    if other:
        rows.append(("other", other))
    return rows


def log_summary(subject, rows, by_type=(), by_source=(), files=0):
    """The closing summary of a run, made to fit in one screenshot: a few "name : value" rows, then how
    many files there are of each type, then how many each source gave.

    by_source holds (name, number of files, remark) and files is the number of different files found.
    """
    log_table("[*] Summary for %s" % subject, rows)
    if by_type:
        log()
        log_table("    Files by type", by_type, numbers=True, indent=8)
    if by_source:
        log()
        log("    Files by source")
        names = max(len(name) for name, _, _ in by_source)
        numbers = max(len(str(count)) for _, count, _ in by_source)
        for name, count, remark in by_source:
            log("        %-*s  %*d%s" % (names, name, numbers, count, "  (%s)" % remark if remark else ""))
        # Two sources often know the same file, so their numbers can add up to more than there are files
        if sum(count for _, count, _ in by_source) > files:
            log("        (a file that several sources gave is counted for each of them)")


def ask_yes_no(question):
    """Ask a yes/no question. Without a terminal nothing can be asked, and the answer is no."""
    if sys.stdin is None or not sys.stdin.isatty():
        log("[?] %s Not asked, because there is no terminal: answered no." % question)
        return False
    while True:
        try:
            answer = input("[?] " + question + " [Y/n] ").strip().lower()
        except EOFError:
            return False
        except BrokenPipeError:
            _output_gone()
            return False
        if answer in ("", "y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


def ask_person(question):
    """Put a question of the browser search to the person at the keyboard. Without a terminal nobody can
    be asked: that is said, and EOFError tells the caller to go on without an answer."""
    if sys.stdin is None or not sys.stdin.isatty():
        log("%sNot asked, because there is no terminal." % question)
        raise EOFError
    try:
        return input(question)
    except BrokenPipeError:
        _output_gone()
        raise EOFError


def _name_list(text, allowed, option, parser):
    names = []
    for entry in str(text).split(","):
        name = entry.strip().lower()
        if not name:
            continue
        if name not in allowed:
            parser.error("%s: '%s' is not one of %s" % (option, entry.strip(), ", ".join(allowed)))
        if name not in names:
            names.append(name)
    return names


def find_files(domain, file_types, http_sources, browser_engines, user_agent=None, max_pages=5, delay=2,
               browser_name="chrome", google_lookup="click"):
    """Ask every chosen source.

    Returns (sorted links, {link: address of the Internet Archive's copy}, interrupted, tallies).
    interrupted is True if Ctrl+C ended the search early; what had been found by then is still returned.
    When this returns, Ctrl+C is no longer listened to (see ctrl_c): the caller has to store what
    was found before it listens again.
    tallies says for each source what it gave: a list of (name, number of files, remark), where the
    remark tells of a source that did not get through ("left out", "stopped early", "did not answer",
    "incomplete": see sources.tally_row).
    """
    by_key, archive_copies = {}, {}

    def keep(link):
        # Links are compared without "http://" or "https://": the Internet Archive often knows a file
        # under its old http address while a search engine gives today's https one
        key = links.link_key(link)
        if key not in by_key:
            by_key[key] = link
        return by_key[key]

    archive_entries, archive_remark, archive_asked = [], "", False
    from_archive, from_bing, from_duckduckgo = set(), set(), set()
    left_out = set()
    # For each search of a search engine that has ended, what it left unanswered ("", "all" or "part").
    # An engine was asked to the end when there is an entry for every file type.
    unanswered = {"bing": [], "duckduckgo": []}
    browser_tallies = []
    interrupted = False
    # An engine that is searched through the browser is not also asked with plain requests
    engines = [name for name in ("bing", "duckduckgo") if name in http_sources and name not in browser_engines]
    asked = list(engines)
    try:
        # The Internet Archive answers for all file types in a single request. Its index is a service
        # for programs, so it is told who is asking unless another User-Agent was asked for.
        if "archive" in http_sources:
            archive_entries, archive_remark = sources.search_archive(
                Fetcher(user_agent or PROGRAM_USER_AGENT), domain, file_types, log=log
            )
            archive_asked = True

        # One session per search engine, so that the cookies it sets are sent back as a browser would
        bing = Fetcher(user_agent or DEFAULT_USER_AGENT)
        duckduckgo = Fetcher(user_agent or DEFAULT_USER_AGENT)
        duckduckgo_blocked = False
        first = True
        # Bing is first asked for the site alone. If it does not keep to the site, it is not asked for files.
        if "bing" in engines:
            first = False
            if not sources.bing_knows_site(bing, domain, log):
                engines.remove("bing")
                left_out.add("bing")
        for file_type in file_types:
            ask_bing = "bing" in engines
            ask_duckduckgo = "duckduckgo" in engines and not duckduckgo_blocked
            if not ask_bing and not ask_duckduckgo:
                break
            # The pause also applies between the last request for one file type and the first for the next
            if not first and delay > 0:
                time.sleep(delay)
            first = False

            if ask_bing:
                result, gap = sources.search_bing(bing, domain, file_type, max_pages, delay, log)
                for link in result:
                    from_bing.add(keep(link))
                unanswered["bing"].append(gap)
            if ask_duckduckgo:
                # DuckDuckGo is left alone for the rest of the run once it has refused to answer
                result, duckduckgo_blocked, gap = sources.search_duckduckgo(duckduckgo, domain, file_type, max_pages, delay, log)
                for link in result:
                    from_duckduckgo.add(keep(link))
                unanswered["duckduckgo"].append(gap)
                if duckduckgo_blocked:
                    left_out.add("duckduckgo")

        if browser_engines:
            from . import browser

            # Each link is handed over as soon as it is found, so that nothing is lost if the search is cut short
            found_in_browser = browser.search(
                browser_engines, domain, file_types, max_pages, delay, browser_name, log, ask=ask_person,
                on_link=keep, lookup=google_lookup, user_agent=user_agent, tallies=browser_tallies,
            )
            for link in found_in_browser:
                keep(link)
    except KeyboardInterrupt:
        interrupted = True

    # What follows only puts together what was found, and Ctrl+C must not cost that. It is no longer
    # listened to; one that still arrives (it was typed an instant ago) is taken as said: the search
    # counts as interrupted, and these lines, which can be run any number of times, are run again.
    told = False
    while True:
        try:
            ctrl_c.unheard()
            if interrupted and not told:
                told = True
                log()
                log("[!] Interrupted: the search stops here. What was found so far is kept.")

            # The Archive's files are added last, so that for a file both know the search engine's
            # current address is the one kept. Either way the Archive's copy is remembered for it.
            for entry in archive_entries:
                kept = keep(entry.link)
                from_archive.add(kept)
                archive_copies.setdefault(kept, entry.archive_copy)

            # Every source is counted by the different files it gave. A source that was not asked to
            # the end (left out, or cut short by Ctrl+C) is marked as such, and so is one that left
            # requests unanswered.
            tallies = []
            if "archive" in http_sources:
                tallies.append(sources.tally_row(SOURCE_NAMES["archive"], len(from_archive), not archive_asked, archive_remark))
            for name, links_found in (("bing", from_bing), ("duckduckgo", from_duckduckgo)):
                if name in asked:
                    stopped = name in left_out or len(unanswered[name]) < len(file_types)
                    tallies.append(sources.tally_row(SOURCE_NAMES[name], len(links_found), stopped, unanswered=unanswered[name]))
            if browser_engines and not browser_tallies:
                # The search was cut short before the browser search had begun
                browser_tallies = [sources.tally_row(SOURCE_NAMES[name] + " (browser)", 0, True) for name in browser_engines]
            return sorted(by_key.values()), archive_copies, interrupted, tallies + browser_tallies
        except KeyboardInterrupt:
            interrupted = True


# How many files are downloaded at the same time, unless --threads says otherwise
DOWNLOAD_THREADS = 8
# The Internet Archive's copies are asked for one at a time and at most one a second: the pace its staff
# agreed to with the makers of the "wayback" library. It answers more with HTTP 429 ("too many requests").
ARCHIVE_GAP = 1.0
ARCHIVE_PAUSE = 60.0
# After Ctrl+C, the seconds the downloads under way get to stop; then they are left, and their working files removed
STOP_WAIT = 2.0


class _ArchivePace:
    """Keeps the requests for the Internet Archive's copies at its pace, across all download threads. When
    it answers HTTP 429 all of them wait, the pace is halved, and the copy is asked for once more."""

    def __init__(self, cancel, note):
        self._cancel = cancel
        self._note = note
        self._lock = threading.Lock()
        self._one_at_a_time = threading.Lock()
        self._gap = ARCHIVE_GAP
        self._next = 0.0
        self._slowed = False

    def fetch(self, get):
        with self._one_at_a_time:
            for attempt in (1, 2):
                with self._lock:
                    start = max(time.monotonic(), self._next)
                    self._next = start + self._gap
                self._cancel.wait(start - time.monotonic())
                try:
                    return get()
                except FetchError as error:
                    if error.status != 429 or attempt == 2:
                        raise
                    with self._lock:
                        self._gap = min(self._gap * 2, 8 * ARCHIVE_GAP)
                        self._next = max(self._next, time.monotonic() + ARCHIVE_PAUSE)
                        said, self._slowed = self._slowed, True
                    if not said:
                        self._note("[!] The Internet Archive asks for fewer requests (HTTP 429). Its copies are fetched more slowly from now on.")


def _file_names(file_links, output_dir, file_types):
    """The name each link is saved under, given out in the order of the links: a name that is taken (in
    the folder, or by an earlier link) gets a number. Names are told apart regardless of upper and lower
    case, as the file systems of Windows and macOS do. The name of the CSV file for the metadata is
    never given out: that file would overwrite the download."""
    taken, names = {exif.CSV_NAME.casefold()}, []
    next_number = {}  # {name: the first number not yet tried for it}, so that many links of one name do not take long
    for link in file_links:
        name = links.safe_file_name(link, file_types)
        base, extension = os.path.splitext(name)
        candidate, number = name, next_number.get(name.casefold(), 1)
        while candidate.casefold() in taken or os.path.exists(os.path.join(output_dir, candidate)):
            candidate = "%s-%d%s" % (base, number, extension)
            number += 1
        next_number[name.casefold()] = number
        taken.add(candidate.casefold())
        names.append(candidate)
    return names


def _flag_ctrl_c(pressed):
    """Let Ctrl+C set pressed instead of raising KeyboardInterrupt. Returns what listened to it before,
    to be put back with _put_back_ctrl_c, or None if nothing was changed: Ctrl+C is not listened to
    now, or this is not the main thread."""
    if threading.current_thread() is not threading.main_thread():
        return None
    listened = signal.getsignal(signal.SIGINT)
    if not callable(listened):
        return None
    signal.signal(signal.SIGINT, lambda number, frame: pressed.set())
    return listened


def _put_back_ctrl_c(listened):
    if listened is not None:
        signal.signal(signal.SIGINT, listened)
    return None


def download_files(file_links, output_dir, user_agent=None, archive_copies=None, file_types=None, threads=1):
    """Download every link into output_dir, threads of them at the same time. Returns (downloaded,
    failed, interrupted).

    file_types are the wanted file types: every saved file gets a name that ends in one of them.
    interrupted is True if Ctrl+C ended the downloads early; the files saved by then are whole and are kept.
    """
    file_links = [link.strip() for link in file_links if link and link.strip()]
    file_types = file_types or links.DEFAULT_FILE_TYPES
    archive_copies = archive_copies or {}
    if not file_links:
        log("[-] There are no files to download.")
        return 0, 0, False

    if not os.path.isdir(output_dir):
        os.makedirs(output_dir, exist_ok=True)
    total = len(file_links)
    workers = max(1, min(threads, total))
    names = _file_names(file_links, output_dir, file_types)
    log("[*] Downloading %s to %s%s" % (counted(total), os.path.abspath(output_dir), " (%d at a time)" % workers if workers > 1 else ""))

    # Only this thread prints. The download threads hand over what there is to say through results.
    work, results = queue.Queue(), queue.Queue()
    for index, (link, name) in enumerate(zip(file_links, names)):
        work.put((index, link, os.path.join(output_dir, name)))
    cancel = Cancel()
    archive = _ArchivePace(cancel, lambda text: results.put(("note", text)))
    unreachable = {}  # {host: why it could not be reached}
    answered = set()  # hosts that have answered in this run
    # What became of each download, kept by the download threads: Ctrl+C, which comes to the main
    # thread, can cut the main thread short between two of its steps, but never them
    outcomes = []
    unreachable_lock = threading.Lock()

    def host_of(link):
        try:
            parts = urllib.parse.urlsplit(link)
            return "%s:%s" % ((parts.hostname or "").lower(), parts.port or parts.scheme)
        except ValueError:
            return ""

    def fetch(link, destination):
        """Returns (from the Internet Archive, what went wrong with the site), or raises FetchError."""
        host = host_of(link)
        with unreachable_lock:
            problem = unreachable.get(host)
        if problem is None:
            try:
                # Target servers often have expired or self-signed certificates, so certificate errors are
                # ignored for them - and only for them
                download(link, destination, user_agent or DEFAULT_USER_AGENT, verify_certificate=False, cancel=cancel)
                with unreachable_lock:
                    answered.add(host)
                return False, None
            except FetchError as error:
                problem = str(error)
                with unreachable_lock:
                    if not error.unreachable and error.status:
                        answered.add(host)
                    # A server that has not answered once in this run, and let a connection time out: its
                    # other files are not asked for again, as each would wait as long for nothing
                    first = error.unreachable and host and host not in answered and host not in unreachable
                    if first:
                        unreachable[host] = "%s did not answer earlier" % urllib.parse.urlsplit(link).hostname
                if first:
                    results.put(("note", "[!] %s does not answer (%s). Its other files are not asked for again; "
                                 "the Internet Archive's copy is fetched where there is one." % (urllib.parse.urlsplit(link).hostname, problem)))
        # A file that is gone from the site may still be in the Internet Archive
        if link not in archive_copies:
            raise FetchError(problem)
        try:
            archive.fetch(lambda: download(archive_copies[link], destination, user_agent or PROGRAM_USER_AGENT,
                                           verify_certificate=True, cancel=cancel))
        except FetchError as error:
            raise FetchError("%s; the Internet Archive's copy: %s" % (problem, error))
        return True, problem

    def worker():
        while not cancel.called_off:
            try:
                index, link, destination = work.get_nowait()
            except queue.Empty:
                return
            try:
                from_archive, problem = fetch(link, destination)
                outcomes.append("saved")
                results.put(("saved", link, from_archive, problem))
            except Cancelled:
                results.put(("stopped", link))
            except FetchError as error:
                outcomes.append("failed")
                results.put(("failed", link, str(error)))
            except SaveError as error:
                # Every download stops: no other may begin before the main thread has seen this
                cancel.call_off()
                results.put(("unsaved", link, str(error)))
            except KeyboardInterrupt:
                # Only a test makes a download raise this; Ctrl+C itself comes to the main thread
                cancel.call_off()
                results.put(("ctrl-c", link))
            except Exception as error:  # a fault in this program must not leave the main thread waiting
                outcomes.append("failed")
                results.put(("failed", link, "%s: %s" % (error.__class__.__name__, error)))

    pool = [threading.Thread(target=worker, name="download-%d" % number, daemon=True) for number in range(workers)]
    shown = 0
    interrupted = unsaved = False
    problem = None

    def handle(item):
        """Print what a download thread has to say."""
        nonlocal shown
        kind = item[0]
        if kind == "note":
            log(item[1])
        elif kind in ("saved", "failed"):
            shown += 1
            if kind == "saved":
                _, link, from_archive, why = item
                log("[+] (%d/%d) Downloaded %s%s" % (shown, total, link, " from the Internet Archive (the site: %s)" % why if from_archive else ""))
            else:
                log("[!] (%d/%d) Could not download %s : %s" % (shown, total, item[1], item[2]))

    def handle_waiting():
        while True:
            try:
                item = results.get_nowait()
            except queue.Empty:
                return
            handle(item)

    # While the downloads run, Ctrl+C only raises a flag, which is looked at between two steps: raised
    # in the middle of the wait for the download threads, KeyboardInterrupt could leave that wait broken
    pressed = threading.Event()
    listened = None
    try:
        listened = _flag_ctrl_c(pressed)
        for thread in pool:
            thread.start()
        while True:
            if pressed.is_set():
                raise KeyboardInterrupt
            try:
                # With a time limit, so that the flag is looked at
                item = results.get(timeout=0.2)
            except queue.Empty:
                if not any(thread.is_alive() for thread in pool) and results.empty():
                    # All done. Ctrl+C is listened to as before from here on; one that came meanwhile counts.
                    listened = _put_back_ctrl_c(listened)
                    if pressed.is_set():
                        raise KeyboardInterrupt
                    break
                continue
            if item[0] == "ctrl-c":
                raise KeyboardInterrupt
            if item[0] == "unsaved":
                # This computer cannot store the file (disk full, folder not writable). The next file would
                # fare no better, and neither the site nor the Internet Archive has anything to do with it.
                cancel.call_off()
                unsaved, problem = True, item[2]
                break
            handle(item)
    except KeyboardInterrupt:
        listened = _put_back_ctrl_c(listened)
        interrupted = True
        # The run only has to end now, and say what it did
        ctrl_c.unheard()
        cancel.call_off()
        # What had finished before comes first
        handle_waiting()
        log()
        log("[!] Interrupted: the downloads stop here. What was downloaded so far is kept.")
    finally:
        _put_back_ctrl_c(listened)

    if interrupted or unsaved:
        # The downloads under way stop at their next piece. One that waits for a server that does not
        # answer is left behind after a moment, and its working file is removed. Ctrl+C would cut
        # this short, and is not listened to meanwhile.
        ctrl_c.unheard()
        deadline = time.monotonic() + STOP_WAIT
        while any(thread.is_alive() for thread in pool) and time.monotonic() < deadline:
            time.sleep(0.05)
            handle_waiting()
        handle_waiting()
        for partial in cancel.leftovers():
            try:
                os.remove(partial)
            except OSError:
                pass
        if not interrupted:
            # The run goes on (to the metadata), and can be cut short there
            ctrl_c.heard()
    else:
        handle_waiting()
    done = list(outcomes)
    downloaded, failed = done.count("saved"), done.count("failed")
    if unsaved:
        left = total - downloaded - failed
        log("[!] %s. The downloads stop here: %s not downloaded." % (problem, counted(left, verb=True)))
        failed += left
    log("%s Downloaded %s to %s (%d failed)." % ("[+]" if downloaded else "[-]", counted(downloaded), os.path.abspath(output_dir), failed))
    return downloaded, failed, interrupted


def _what(error):
    """The text of an error, or its kind if it has none."""
    return str(error) or error.__class__.__name__


def extract_metadata(folder, csv_path=None, summary=None):
    """Read the metadata of the files in a folder with ExifTool: print the 'Author' and 'Creator' values,
    and save every field in a CSV file (csv_path, or exif.CSV_NAME in the folder).

    Adds the rows for what was done to summary, if one is given. Returns False if the metadata could not
    be read or the CSV file not be written.
    """
    summary = [] if summary is None else summary
    if not folder or not os.path.isdir(folder):
        log("[!] %s does not exist! Canceling metadata extraction." % folder)
        summary.append(("Metadata", "could not be extracted"))
        return False
    path = exif.usable_exiftool(log)
    if not path:
        summary.append(("Metadata", "could not be extracted"))
        return False

    folder = os.path.abspath(folder)
    # Joined, not tidied up: "link/../x.csv" is where the system says it is, and "x/" is no file
    csv_path = os.path.join(os.getcwd(), csv_path or os.path.join(folder, exif.CSV_NAME))
    # The CSV file of an earlier run is not one of the documents
    leave_out = [exif.CSV_NAME]
    if os.path.normcase(os.path.realpath(os.path.dirname(csv_path))) == os.path.normcase(os.path.realpath(folder)):
        leave_out.append(os.path.basename(csv_path))

    log("[*] Now extracting metadata from %s" % folder)
    problem = None
    try:
        try:
            records = exif.read_metadata(path, folder, leave_out)
        except (ValueError, MemoryError) as error:
            # One document can hold more than there is memory for. It must not hide who wrote the others.
            problem = _what(error)
        if problem:
            records = exif.read_metadata(path, folder, leave_out, exif.AUTHOR_FIELDS)
    except (OSError, ValueError, MemoryError, subprocess.SubprocessError) as error:
        log("[!] Metadata extraction failed: %s" % (problem or _what(error)))
        summary.append(("Metadata", "could not be extracted"))
        return False
    if not records:
        log("[-] ExifTool found no metadata in %s." % folder)
        summary.append(("Metadata", "none found"))
        return True
    count, values = len(records), exif.author_values(records)

    # The file comes first: printing thousands of values takes a while, and Ctrl+C may end it
    saved = False
    if problem:
        closing = "[!] Only the values above could be read, so no CSV file was written: %s" % problem
    else:
        try:
            exif.write_csv(records, csv_path)
            saved, closing = True, "[+] All metadata of %s was written to %s" % (counted(count), csv_path)
        except (OSError, MemoryError) as error:
            closing = "[!] The metadata could not be written to %s (%s). Use --csv FILE to have it written elsewhere." % (csv_path, _what(error))
    found = "%d 'Author' and 'Creator' %s" % (len(values), "value" if len(values) == 1 else "values")
    summary.append(("Metadata", found if values else "no 'Author' or 'Creator' values"))
    summary.append(("Metadata CSV", csv_path if saved else "could not be written"))

    log("[*] ExifTool read %s." % counted(count))
    log()
    try:
        if values:
            log("[+] Extracted 'Author' and 'Creator' metadata (%s)" % counted(len(values), "value"))
            log()
            for value in values:
                log("    " + value)
            log()
        else:
            log("[-] No 'Author' or 'Creator' metadata was found.")
    finally:
        log(closing)
    return saved


def read_link_list(path):
    """The links in a list file, one per line. Windows PowerShell writes such files as UTF-16."""
    with open(path, "rb") as source:
        raw = source.read()
    encoding = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    lines = raw.decode(encoding, errors="replace").splitlines()
    return [links.plain_ascii(line.strip()) for line in lines if line.strip()]


def _cannot_use_folder(path):
    """Why files cannot be put in this folder (which may still have to be made), or None."""
    path = os.path.abspath(path)
    if os.path.exists(path) and not os.path.isdir(path):
        return "it is not a folder"
    # The nearest folder that exists is the one that decides
    while not os.path.exists(path):
        parent = os.path.dirname(path)
        if parent == path:
            return "it cannot be made"
        path = parent
    if not os.path.isdir(path):
        return "%s is not a folder" % path
    if not os.access(path, os.W_OK):
        return "%s is not writable" % path
    return None


def _cannot_write(path):
    """Why a file cannot be written at this path, or None if nothing stands in the way."""
    folder = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(folder):
        return "the folder %s does not exist" % folder
    if os.path.isdir(path):
        return "it is a folder"
    if not os.access(path if os.path.exists(path) else folder, os.W_OK):
        return "it is not writable"
    return None


def write_link_list(path, file_links):
    """Write the links to a file. Returns None, or why the file could not be written."""
    try:
        with open(path, "w", encoding="ascii", errors="replace", newline="\n") as target:
            target.write("\n".join(file_links) + "\n")
    except OSError as error:
        return str(error)
    return None


def store_links(list_out, file_links, interrupted, summary):
    """What a search does with the links it found, so that they outlast the run: they are written to
    the file that was asked for with --list-out. If that fails they are printed instead, and so they
    are after an interrupted search without such a file, which ends the run. Adds the row for the link
    list to summary. Returns False if a list that was asked for could not be written.

    The list is written with Ctrl+C unheard, as find_files left it. Printing thousands of links takes
    a while and can be cut short: for that Ctrl+C is listened to again."""
    if list_out and file_links:
        problem = write_link_list(list_out, file_links)
        if problem is not None:
            # The row comes first: printing thousands of links takes a while, and Ctrl+C may end it
            summary.append(("Link list", "could not be written"))
            log("[!] The links could not be written to %s (%s). They are listed here instead:" % (list_out, problem))
            ctrl_c.heard()
            for link in file_links:
                log("    " + link)
            return False
        summary.append(("Link list", list_out))
        log("[+] The links were written to %s" % list_out)
        if interrupted:
            log("[*] To download these files later, run again with: --list-in \"%s\"" % list_out)
    elif interrupted and file_links:
        log("[*] The links found so far (use --list-out FILE to have them written to a file):")
        ctrl_c.heard()
        for link in file_links:
            log("    " + link)
    return True


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m justosint",
        description="%s finds the documents a domain has published, downloads them, and reads their metadata with ExifTool." % NAME,
    )
    parser.add_argument("-d", "--domain", help="the target domain to search for files")
    parser.add_argument(
        "-t", "--types", default=", ".join(links.DEFAULT_FILE_TYPES),
        help='comma separated file extensions to search for (default: "%(default)s")',
    )
    parser.add_argument("-o", "--output-dir", default="", help="directory to store downloaded files in (default: named after the date and time)")
    parser.add_argument("--list-out", metavar="FILE", default="", help="write the links that were found to FILE")
    parser.add_argument("--list-in", metavar="FILE", default="", help="skip searching and use the links in FILE (one per line)")
    parser.add_argument("--download", action="store_true", help="download the files without asking")
    parser.add_argument(
        "--threads", type=int, default=DOWNLOAD_THREADS, metavar="N",
        help="how many files to download at the same time (default: %(default)s; the Internet Archive's copies "
        "are always fetched one at a time)",
    )
    parser.add_argument("--extract", action="store_true", help="extract metadata without asking")
    parser.add_argument("--csv", metavar="FILE", default="", help="where to save the CSV file with all metadata of the files (default: %s in the folder of the files)" % exif.CSV_NAME)
    parser.add_argument(
        "--user-agent", default="",
        help="the User-Agent to send with plain web requests (default: a browser-like one for the search engines "
        'and the target site, "%s" for the Internet Archive)' % PROGRAM_USER_AGENT,
    )
    parser.add_argument("--max-pages", type=int, default=5, help="the most result pages to read per search (default: %(default)s)")
    parser.add_argument("--delay", type=float, default=2, help="seconds to wait between two requests to the same search engine (default: %(default)s)")
    parser.add_argument(
        "--sources", default=",".join(SOURCES),
        help="where to look with plain web requests: archive (the Internet Archive), bing, duckduckgo (default: %(default)s)",
    )
    parser.add_argument(
        "--browser", nargs="?", const=",".join(BROWSER_ENGINES), default="", metavar="ENGINES",
        help="also search in a visible browser window that you can use to answer any check the search engine "
        "shows: google, bing, duckduckgo (all three if no list is given). Needs 'pip install selenium'.",
    )
    parser.add_argument("--browser-name", choices=("chrome", "edge"), default="chrome", help="the browser to open (default: %(default)s)")
    parser.add_argument(
        "--google-lookup", choices=("click", "request", "off"), default="click",
        help="Google's results do not show their address. How to read it: click = click each result in the "
        "browser window (default); request = ask Google's link with a plain web request, without the browser "
        "(Google's robots.txt asks programs not to do that); off = leave such results out",
    )
    parser.add_argument("--extract-dir", metavar="DIR", default="", help="only extract metadata from the files in DIR")
    parser.add_argument("--install-exiftool", action="store_true", help="Windows: download the current ExifTool and put it next to %s" % NAME)
    parser.add_argument("--version", action="version", version="%s %s" % (NAME, __version__))
    return parser


def main(argv=None, then_exit=False):
    """Run the command line. Returns the exit code: 0, 1 if something asked for could not be done,
    130 after Ctrl+C.

    then_exit says that the process ends when this returns, which is how "python -m justosint" calls
    it. Ctrl+C is then not listened to again once the run is over: in the instant it takes Python to
    end it would stop nothing, and could only put Python's own words under the summary."""
    # Metadata can hold characters the console cannot show (a Windows console often knows one code page
    # only). Show a "?" for those instead of stopping with an error.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    status = None
    ctrl_c.output_gone = False
    try:
        status = _run(argv)
    except KeyboardInterrupt:
        # Ctrl+C before there is anything to sum up (or a second one within an instant of the first, at
        # the very moment the first is being dealt with). The run only has to end now.
        status = 130
        ctrl_c.unheard()
        log()
        log("[!] Interrupted.")
    finally:
        if then_exit:
            ctrl_c.unheard()
            if status == 130:
                # A second Ctrl+C follows the first closely: give a slow screen time to draw the summary
                ctrl_c.linger = 0.5
        else:
            ctrl_c.heard()
    return status


def _run(argv):
    parser = build_parser()
    args = parser.parse_args(argv)
    log(BANNER)

    if args.install_exiftool:
        return 0 if exif.install_exiftool(log=log) else 1

    if args.extract_dir:
        return 0 if extract_metadata(args.extract_dir, args.csv or None) else 1

    if not args.domain and not args.list_in:
        parser.error("the target domain is required: -d targetdomain.com (or a list of links: --list-in FILE)")
    if args.max_pages < 1:
        parser.error("--max-pages must be at least 1")
    if not 1 <= args.threads <= 32:
        parser.error("--threads must be between 1 and 32")
    if not 0 <= args.delay <= 3600:  # also turns away "nan" and "inf"
        parser.error("--delay must be between 0 and 3600 seconds")
    file_types = links.parse_file_types(args.types)
    for entry in args.types.split(","):
        if entry.strip() and entry.strip().lstrip(".").lower() not in file_types:
            log("[!] '%s' is not a file type and is left out. File types are given as a comma separated list such as \"pdf, docx\"." % entry.strip())
    if not file_types:
        log('[!] No file types to search for. Pass a comma separated list such as "pdf, docx".')
        return 1
    # A search can take a long time: find out now, not afterwards, that its result cannot be stored
    if args.output_dir:
        problem = _cannot_use_folder(args.output_dir)
        if problem:
            log("[!] The output directory %s cannot be used: %s." % (args.output_dir, problem))
            return 1

    archive_copies = {}
    tallies = []
    listed = True  # False while the links that were found exist nowhere but in this run
    searched = interrupted = False
    summary = []

    def finish(status):
        # Every run that searched, or read a list of links, ends with the summary. Nothing is left by
        # then that Ctrl+C could stop, so it is not listened to while the summary is put together
        # (thousands of links take a moment to count) and printed.
        ctrl_c.unheard()
        log()
        log_summary(subject, summary, files_by_type(file_links, file_types), tallies, len(file_links))
        return status

    if args.list_in:
        # If a list of links was given, use that instead of searching
        if not os.path.isfile(args.list_in):
            log("[!] The file list %s does not exist." % args.list_in)
            return 1
        try:
            file_links = read_link_list(args.list_in)
        except OSError as error:
            log("[!] The file list %s could not be read: %s" % (args.list_in, error))
            return 1
        subject = args.list_in
        log_settings([("Link list", args.list_in), ("File types", ", ".join(file_types))])
        log()
        log("%s A total of %s found in the list." % ("[+]" if file_links else "[-]", counted(len(file_links), verb=True)))
        summary.append(("Links in the list", len(file_links)))
    else:
        domain = links.host_from_target(args.domain)
        if not links.is_valid_host(domain):
            log("[!] '%s' is not a domain name. Use a name such as targetdomain.com." % args.domain)
            return 1
        http_sources = _name_list(args.sources, SOURCES, "--sources", parser)
        browser_engines = _name_list(args.browser, BROWSER_ENGINES, "--browser", parser)
        if args.list_out:
            problem = _cannot_write(args.list_out)
            if problem:
                log("[!] The links cannot be written to %s: %s." % (args.list_out, problem))
                return 1

        subject = domain
        plain = [SOURCE_NAMES[name] for name in http_sources if name == "archive" or name not in browser_engines]
        settings = [("Target domain", domain), ("File types", ", ".join(file_types)), ("Sources", ", ".join(plain) or "none")]
        if browser_engines:
            settings.append(("Browser", "%s (%s)" % (", ".join(SOURCE_NAMES[name] for name in browser_engines), args.browser_name)))
        log_settings(settings)
        log()

        file_links, archive_copies, interrupted, tallies = find_files(
            domain, file_types, http_sources, browser_engines, args.user_agent or None, args.max_pages, args.delay,
            args.browser_name, args.google_lookup,
        )
        log()
        log("%s A total of %s discovered on %s." % ("[+]" if file_links else "[-]", counted(len(file_links), verb=True), domain))
        log()
        summary.append(("Files found", "%d (the search was interrupted)" % len(file_links) if interrupted else len(file_links)))
        searched = True
        # With --list-out the links are in the file, or were printed when it could not be written
        listed = bool(args.list_out)

    # What follows the search can be cut short with Ctrl+C as well. The run still ends with the summary.
    list_written = True
    try:
        if searched:
            list_written = store_links(args.list_out, file_links, interrupted, summary)
        if interrupted:
            # An interrupted search ends the run: nothing is downloaded
            status = 130
        else:
            # What was found is stored. The questions, the downloads and the metadata can be cut short -
            # unless the output went away meanwhile: then the run stops here, as after Ctrl+C.
            if ctrl_c.output_gone:
                raise KeyboardInterrupt
            ctrl_c.heard()
            status = _download_and_extract(args, file_links, archive_copies, file_types, listed, summary)
    except KeyboardInterrupt:
        # The run only has to end now, and say what it did
        ctrl_c.unheard()
        log()
        log("[!] Interrupted.")
        status = 130
    # A link list that could not be written is something that was asked for and could not be done
    return finish(status or (0 if list_written else 1))


def _download_and_extract(args, file_links, archive_copies, file_types, listed, summary):
    """What a run does with the links it has: download the files, then read their metadata, each after
    asking unless the options say so. Adds a row to summary for each step that was taken and returns
    the exit code. listed is False if the links exist nowhere but in this run."""
    if not file_links:
        log("[-] Nothing to download.")
        return 0

    # If no output directory was named, use one named after the current date and time
    output_dir = args.output_dir or datetime.datetime.now().strftime("%Y-%m-%d-%H%M%S")

    if args.download or ask_yes_no("Would you like to download all of the files discovered?"):
        try:
            downloaded, failed, interrupted = download_files(
                file_links, output_dir, args.user_agent or None, archive_copies, file_types, threads=args.threads
            )
        except OSError as error:
            log("[!] The output directory %s cannot be used: %s" % (output_dir, error))
            if not listed:
                log("[*] The links that were found (use --list-out FILE to have them written to a file):")
                for link in file_links:
                    log("    " + link)
            summary.append(("Files downloaded", "0 (the output directory could not be used)"))
            return 1
        if interrupted:
            value = "%d of %d (%sinterrupted)" % (downloaded, len(file_links), "%d failed, " % failed if failed else "")
        else:
            value = "%d (%d failed)" % (downloaded, failed) if failed else downloaded
        summary.append(("Files downloaded", value))
        if downloaded:
            summary.append(("Saved to", os.path.abspath(output_dir)))
        if interrupted:
            return 130
        if downloaded == 0:
            # Every download failed: there is nothing to extract metadata from
            return 1 if failed else 0
    else:
        log("[*] No files will be downloaded.")

    # Without a folder of files there is nothing to extract metadata from
    if not os.path.isdir(output_dir):
        return 0

    if args.extract or ask_yes_no("Would you like to extract metadata from all of the files downloaded now?"):
        try:
            if not extract_metadata(output_dir, args.csv or None, summary):
                return 1
        except KeyboardInterrupt:
            ctrl_c.unheard()
            # While the values were being printed everything had been read and saved, and is in the summary
            if not any(name == "Metadata" for name, _ in summary):
                summary.append(("Metadata", "interrupted"))
            raise
    else:
        log(
            "[*] No metadata will be extracted at this time. To extract it later run: "
            'python -m justosint --extract-dir "%s"' % output_dir
        )
    return 0
