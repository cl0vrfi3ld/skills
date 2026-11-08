#!/usr/bin/env python3
"""Offline self-test for the quizlet skill's scripts.

    python3 self_test.py

Needs no network, no Quizlet account, and no curl_cffi: HTTP is replaced by a
fake session. Exit codes: 0 all checks passed, 1 a check failed.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import container  # noqa: E402
import fetcher  # noqa: E402
import quizlet_audio  # noqa: E402
import quizlet_build  # noqa: E402
import quizlet_fetch  # noqa: E402
import quizlet_parse  # noqa: E402

CHECKS = 0


class CheckFailed(Exception):
    pass


def _check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    if not cond:
        raise CheckFailed(msg)


# Fake HTTP layer ----------------------------------------------------------

class FakeResponse:
    def __init__(self, status: int, body, content_type: str = "application/json"):
        self.status_code = status
        self.headers = {"content-type": content_type}
        self._body = body
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.content = self.text.encode()

    def json(self):
        return json.loads(self.text)


class FakeSession:
    """Answers GETs from ROUTES: substring -> list of responses (or an exception)."""

    ROUTES: dict[str, list] = {}
    LOG: list[str] = []

    def get(self, url, **_kwargs):
        FakeSession.LOG.append(url)
        for key, queue in FakeSession.ROUTES.items():
            if key in url:
                item = queue.pop(0) if len(queue) > 1 else queue[0]
                if isinstance(item, BaseException):
                    raise item
                return item
        return FakeResponse(404, {"error": {"code": 404}})


class FakeRequests:
    Session = FakeSession


def routes(**table) -> None:
    FakeSession.ROUTES = {k.replace("__", "/"): v for k, v in table.items()}
    FakeSession.LOG = []


def item(rank, term, definition, *, image=False, tts=True):
    def side(label, text):
        media = [{"type": 2}] if image and label == "word" else [{
            "type": 1, "plainText": text, "languageCode": "de" if label == "word" else "en",
            **({"ttsUrl": f"https://example.invalid/tts/{rank}{label}",
                "ttsSlowUrl": f"https://example.invalid/slow/{rank}{label}"} if tts else {}),
        }]
        return {"label": label, "media": media}
    return {"rank": rank, "cardSides": [side("word", term), side("definition", definition)]}


def api_page(items, total, token=None):
    return FakeResponse(200, {"responses": [{
        "models": {"studiableItem": items}, "paging": {"total": total, "token": token}}]})


HTML_403 = FakeResponse(403, "<!doctype html><title>Attention Required</title>", "text/html")
JSON_403 = FakeResponse(403, {"error": {"code": 403, "identifier": "forbidden"}})


def quiet(fn, *args, **kwargs):
    """Run fn with stdout/stderr captured; return (result, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        result = fn(*args, **kwargs)
    return result, out.getvalue(), err.getvalue()


# Tests --------------------------------------------------------------------

def test_urls():
    p = fetcher.parse_set_id
    _check(p("123456") == 123456, "bare id")
    _check(p("https://quizlet.com/123456/some-slug/?i=abc&x=1") == 123456, "slug + tracking")
    _check(p("https://quizlet.com/en-gb/123456/x/") == 123456, "locale prefix")
    try:
        p("https://example.com/nothing")
        _check(False, "non-Quizlet URL should raise")
    except ValueError:
        pass
    k = container.container_kind
    _check(k("https://quizlet.com/class/12345/") == "class", "class URL")
    _check(k("https://quizlet.com/de/user/someone/folders/bio") == "folder", "folder URL")
    _check(k("https://quizlet.com/123456/x/") is None, "set URL is not a container")


def test_card_shaping():
    items = [item(1, "b", "two"), item(0, "a", "one"), item(2, "", "pic", image=True)]
    cards = quizlet_fetch.cards_from_items(items, audio=True)
    _check([c["term"] for c in cards] == ["a", "b", "[IMAGE]"], "rank order and image side")
    _check(cards[0]["term_audio"]["tts_slow"].endswith("0word"), "audio URLs attached")
    _check("term_audio" not in cards[2], "image side has no audio")
    _check("term_audio" not in quizlet_fetch.cards_from_items(items)[0], "audio off by default")
    _check(quizlet_fetch.cards_from_items([{"cardSides": None}])[0]["term"] == "",
           "missing fields tolerated")

    redux = json.dumps({"studyModesCommon": {"studiableData": {"studiableItems": items}}})
    page = ('<script id="__NEXT_DATA__" type="application/json">'
            + json.dumps({"props": {"pageProps": {"dehydratedReduxStateKey": redux}}})
            + "</script>")
    _check(len(quizlet_fetch.cards_from_page(page)) == 3, "page hydration parse")
    _check(quizlet_fetch.cards_from_page("<html></html>") is None, "page without payload")


def test_emit():
    cards = [{"term": "das", "definition": "the\nthis, that\n\nwho | which"},
             {"term": "a\tb", "definition": "x"}]
    _, out, _ = quiet(quizlet_fetch.emit, cards, "tsv")
    rows = out.splitlines()
    _check(len(rows) == 2 and all(r.count("\t") == 1 for r in rows), "TSV is one row per card")
    _check(rows[0] == "das\tthe / this, that / who | which", f"TSV flattening: {rows[0]!r}")
    _, out, _ = quiet(quizlet_fetch.emit, cards, "md")
    _check("the<br>this, that<br>who \\| which" in out, "MD line breaks and pipes")
    _check(len(out.splitlines()) == 4, "MD is one row per card")


def test_errors():
    d = fetcher.describe
    _check("Cloudflare" in d(fetcher.FetchError("x", 403, blocked=True), "set 1"), "blocked 403")
    _check("private" in d(fetcher.FetchError("x", 403), "set 1"), "JSON 403 is private")
    _check("does not exist" in d(fetcher.FetchError("x", 404), "set 1"), "404")
    missing = fetcher.FetchError("no curl_cffi", missing_dependency=True)
    _check(fetcher.exit_code(missing) == 3, "missing dependency exits 3")
    _check(fetcher.exit_code(fetcher.FetchError("x", 500)) == 1, "other failures exit 1")

    saved = fetcher.requests
    fetcher.requests = None
    try:
        fetcher.Fetcher()
        _check(False, "Fetcher without curl_cffi should raise")
    except fetcher.FetchError as exc:
        _check(exc.missing_dependency, "missing curl_cffi flagged")
    finally:
        fetcher.requests = saved


def test_fetcher():
    f = fetcher.Fetcher(retries=3)
    routes(x=[HTML_403, FakeResponse(200, "ok", "text/html")])
    _check(f.get("https://quizlet.com/x").text == "ok", "403 retried then 200")
    _check(len(FakeSession.LOG) == 2, "two requests for one retry")

    routes(x=[FakeResponse(404, {"error": {}}), FakeResponse(200, "late")])
    try:
        f.get("https://quizlet.com/x")
        _check(False, "404 should raise")
    except fetcher.FetchError as exc:
        _check(exc.status == 404 and not exc.blocked and len(FakeSession.LOG) == 1,
               "404 is final, not retried")

    routes(x=[HTML_403])
    try:
        f.get("https://quizlet.com/x")
    except fetcher.FetchError as exc:
        _check(exc.blocked and len(FakeSession.LOG) == 3, "HTML 403 is blocked after retries")

    routes(x=[ConnectionError("dns")])
    try:
        f.get("https://quizlet.com/x")
        _check(False, "network error should raise FetchError")
    except fetcher.FetchError as exc:
        _check(exc.status is None, "network error has no status")

    routes(**{"studiable-item-documents": [
        api_page([item(0, "a", "1")], 2, token="t1"), api_page([item(1, "b", "2")], 2)]})
    items = f.get_studiable_items(9)
    _check(len(items) == 2 and f.last_total == 2, "webapi paging")
    _check("pagingToken=t1" in FakeSession.LOG[1], "paging token passed on")

    routes(**{"studiable-item-documents": [FakeResponse(200, "<html>challenge</html>", "text/html")]})
    try:
        f.get_studiable_items(9)
        _check(False, "non-JSON 200 should raise")
    except fetcher.FetchError:
        pass


def test_fetch_items():
    page = ('<script id="__NEXT_DATA__" type="application/json">'
            + json.dumps({"props": {"pageProps": {"dehydratedReduxStateKey": {
                "studyModesCommon": {"studiableData": {"studiableItems": [item(0, "p", "q")]}}}}}})
            + "</script>")
    f = fetcher.Fetcher(retries=1)

    routes(**{"studiable-item-documents": [HTML_403], "/9/x/": [FakeResponse(200, page, "text/html")]})
    items, _, err = quiet(quizlet_fetch.fetch_items, 9, f)
    _check(len(items) == 1 and "not verified" in err, "blocked webapi falls back to page")

    routes(**{"studiable-item-documents": [JSON_403], "/9/x/": [FakeResponse(200, page, "text/html")]})
    try:
        quiet(quizlet_fetch.fetch_items, 9, f)
        _check(False, "private set should raise")
    except fetcher.FetchError as exc:
        _check(not exc.blocked and not any("/9/x/" in u for u in FakeSession.LOG),
               "private set skips the page fallback")

    routes(**{"studiable-item-documents": [HTML_403]})
    try:
        quiet(quizlet_fetch.fetch_items, 9, f, api_only=True)
        _check(False, "--api-only should not fall back")
    except fetcher.FetchError:
        _check(not any("/9/x/" in u for u in FakeSession.LOG), "--api-only skips the page")

    routes(**{"studiable-item-documents": [api_page([item(0, "a", "1")], 5)]})
    items, _, err = quiet(quizlet_fetch.fetch_items, 9, f)
    _check("got 1 of 5" in err, "truncated set warns")


def test_containers():
    f = fetcher.Fetcher(retries=1)
    folder = ('<script id="__NEXT_DATA__" type="application/json">'
              + json.dumps({"props": {"pageProps": {"models": {"set": [
                  {"id": 5, "title": "T", "numTerms": 3}]}, "accessibleSets": []}}})
              + "</script>")
    routes(folders=[FakeResponse(200, folder, "text/html")])
    sets = container.folder_sets("https://quizlet.com/user/u/folders/f", f)
    _check(sets[0]["id"] == 5 and sets[0]["num_terms"] == 3, "folder models.set")

    routes(**{"class-sets": [FakeResponse(200, {"responses": [{
        "models": {"classSet": [{"setId": 7}, {"setId": 8}]}, "paging": {"total": 2}}]})],
        "sets/7": [FakeResponse(200, {"responses": [{"models": {"set": [{"id": 7, "title": "S"}]}}]})],
        "sets/8": [HTML_403]})
    sets = container.class_sets("https://quizlet.com/class/42/", f)
    _check([s["id"] for s in sets] == [7, 8] and sets[1]["title"] is None,
           "class sets with one unresolved")


def test_slugify():
    s = quizlet_audio.slugify
    _check(s("der Spaß") == "der-spass", f"eszett: {s('der Spaß')!r}")
    _check(s("Mädchen") == "madchen", "umlaut")
    _check(s("!!!") == "card", "empty slug fallback")
    _check(len(s("x" * 100)) == 40, "slug length limit")


def test_build():
    lint = quizlet_build.lint
    cards = [{"term": "Hund", "definition": "dog"}, {"term": "hund", "definition": "dog"},
             {"term": "", "definition": "x"}, {"term": "a", "definition": "line\nbreak"}]
    msgs = [m for _, sev, m in lint(cards) if sev == "error"]
    _check(any("duplicate" in m for m in msgs), "duplicate term (casefolded)")
    _check(any("empty term" in m for m in msgs), "empty term")
    _check(any("line break" in m for m in msgs), "line break")

    comma = [{"term": "Katze", "definition": "cat, feline"}]
    _check(not lint(comma, "tab"), "comma is fine with tab separators")
    _check(any("comma" in m for _, _, m in lint(comma, "comma")), "comma breaks comma import")
    semi = [{"term": "x", "definition": "a; b"}]
    _check(any("semicolon" in m for _, _, m in lint(semi, "tab", "semicolon")),
           "semicolon breaks semicolon import")
    _check(any("a tab" in m for _, _, m in lint([{"term": "a\tb", "definition": "c"}])),
           "tab breaks tab import")

    with tempfile.TemporaryDirectory() as tmp:
        js = Path(tmp, "c.json")
        js.write_text(json.dumps([{"term": None, "definition": "d"}]), encoding="utf-8")
        _check(quizlet_build.load_cards(js)[0]["term"] == "", "JSON null term")
        js.write_text("{not json", encoding="utf-8")
        try:
            quizlet_build.load_cards(js)
            _check(False, "bad JSON should raise")
        except quizlet_build.InputError:
            pass
    built = quizlet_build.build([{"term": "a", "definition": "b"}, {"term": "c", "definition": "d"}],
                                "\t", "\n")
    _check(built == "a\tb\nc\td", "import text")


def test_parse():
    text = "Ads\nTerms in this set (2)\nHund\ndog\n\nKatze\ncat\nAbout us\nfooter\n"
    expected, cards = quizlet_parse.parse(text)
    _check(expected == 2 and cards[1] == {"term": "Katze", "definition": "cat"}, "parse pairs")
    _check(quizlet_parse.parse("no anchor") is None, "missing anchor")


def run_cli(module, *argv) -> tuple[int, str]:
    """Call a script's main() in-process; return (exit code, stderr)."""
    saved = sys.argv
    sys.argv = [f"{module.__name__}.py", *argv]
    try:
        code, _, err = quiet(module.main)
    except SystemExit as exc:  # argparse --help and usage errors
        code, err = exc.code if isinstance(exc.code, int) else 1, ""
    finally:
        sys.argv = saved
    return code, err


def test_cli():
    """Every CLI answers --help, and usage errors exit 2 rather than raising."""
    for module in (quizlet_fetch, quizlet_audio, quizlet_build, quizlet_parse):
        code, _ = quiet(run_cli, module, "--help")[0]
        _check(code == 0, f"{module.__name__} --help exits {code}")
    with tempfile.TemporaryDirectory() as tmp:
        missing = str(Path(tmp, "missing.txt"))
        for module in (quizlet_build, quizlet_parse):
            code, _ = run_cli(module, missing)
            _check(code == 2, f"{module.__name__} missing file exits {code}")
        tsv = Path(tmp, "cards.tsv")
        tsv.write_text("Hund\tdog\nKatze\tcat\n", encoding="utf-8")
        out = Path(tmp, "import.txt")
        code, err = run_cli(quizlet_build, str(tsv), "--check", "--out", str(out))
        _check(code == 0 and "0 error(s)" in err and out.is_file(), f"build --check --out: {err}")
    code, _ = run_cli(quizlet_fetch, "https://example.com/x")
    _check(code == 2, f"unparseable URL exits {code}")
    code, _ = run_cli(quizlet_audio, "123", "--limit", "-1")
    _check(code == 2, f"negative --limit exits {code}")


def main() -> int:
    fetcher.requests = FakeRequests  # no network, no curl_cffi needed
    fetcher.time.sleep = lambda _s: None
    tests = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
    try:
        for test in tests:
            test()
    except CheckFailed as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    print(f"OK: quizlet self-test passed ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
