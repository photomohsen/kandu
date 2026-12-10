"""Classic new's words for the tests, read from the language files as the page reads them through the API."""
import json
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from kandu import text


def words(page=None):
    """Classic new's words as the page holds them once read: each language's page words by its code, and Persian's
    `values_fa` and `patterns_fa`, from the language files."""
    every = text.all_languages()
    return {code: language["page"] for code, language in every.items()} | {
        "values_fa": every["fa"]["values"], "patterns_fa": every["fa"]["patterns"]}


def languages_js():
    """What the page's script has once it has read /api/v1/languages: every language, and how the chosen one writes."""
    return (f"const LANGUAGES = {json.dumps(text.all_languages())};\n"
            "const written = () => LANGUAGES[lang]?.language || {};\nconst rtl = () => written().dir === \"rtl\";\n")


# A language for the tests, added as a file beside the shipped ones: a few words of its own, the rest left to English.
TESTISH = {"language": {"name": "Testish", "english_name": "Testish", "short": "TS", "dir": "ltr", "locale": "en-GB",
                        "numbers": "en-US", "local_digits": False, "percent": "%", "thousand": "K", "million": "M",
                        "list_separator": "; "},
           "page": {"brand": "Kandu TS", "queue": "Fieldish", "hint_lang": "Pageish in {lang}."},
           "messages": {"task_done": "This task is mergedish.", "done": "Doneish"},
           "waits": {"on": "Waitsish on: {}."}}


def add_language(case, code="xx", words=TESTISH):
    """Copies the shipped language files to a folder of the test's own, adds `code` there with no code change, and
    points Kandu at that folder for the rest of the test."""
    folder = Path(case.enterContext(tempfile.TemporaryDirectory()))
    for path in text.DIR.glob("*.json"):
        shutil.copy(path, folder / path.name)
    (folder / f"{code}.json").write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
    case.enterContext(mock.patch.object(text, "DIR", folder))
    return folder
