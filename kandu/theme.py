"""Themes: the names, colours, logo, icons and overview picture the user sees, never Kandu's logic (DESIGN §7, ADR 0003).

A theme is a folder:

    theme.json            its own name in each language, and its colours (`light` and `dark`, CSS custom properties)
    vocabulary/<code>.json  the display name of each of Kandu's roles and things, one file per language
    overview.js           the overview picture and the icons, drawn through one interface, `OVERVIEW` (DESIGN §7)
    overview.css          the overview's own styles, and the logo's mark beside the name
    logo.svg              the logo, the page's icon

The shipped themes live in `kandu/themes/`; an install's own live in its private config folder, `<local>/themes/`, never
in the repo, and a name the shipped ones use is theirs. Hive is the default and the fallback: a word, a colour or a
file a theme lacks is Hive's. The language files name each themed word by a key, `{{queen}}`, and `resolve` puts the
theme's word in its place; `{{Queen}}` writes the word with a capital first letter. Code, API fields, routes, events
and GitHub keep Kandu's internal words (ADR 0003).
"""
import json
import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

DIR = Path(__file__).with_name("themes")
DEFAULT = "hive"
ENGLISH = "en"
NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
WORD = re.compile(r"\{\{(\w+)\}\}")
# The files a theme's folder serves to the page, with their content type; one a theme lacks is Hive's.
FILES = {"overview.js": "text/javascript; charset=utf-8", "overview.css": "text/css; charset=utf-8",
         "logo.svg": "image/svg+xml"}


def _own_dir(local_dir):
    return Path(local_dir) / "themes" if local_dir else None


def themes(local_dir=None):
    """Every theme present by name, Hive first, then the other shipped ones, then the install's own: name -> folder.
    An install's own theme with a shipped theme's name, or a name that is not lowercase letters, digits and dashes,
    is left out, with a warning in the log."""
    found = {path.name: path for path in sorted(DIR.iterdir()) if (path / "theme.json").is_file()}
    own = _own_dir(local_dir)
    if own and own.is_dir():
        for path in sorted(own.iterdir()):
            if not (path / "theme.json").is_file():
                continue
            if path.name in found or not NAME.fullmatch(path.name):
                log.warning("Kandu leaves out the install's theme %s: its name is a shipped theme's or not a-z, 0-9, -",
                            path.name)
                continue
            found[path.name] = path
    return dict(sorted(found.items(), key=lambda item: item[0] != DEFAULT))


def chosen(name, local_dir=None):
    """The theme by that name if present, else Hive, with a warning in the log, so a removed theme never stops Kandu."""
    if name in themes(local_dir):
        return name
    if name and name != DEFAULT:
        log.warning("Kandu shows the %s theme: the theme %r is not present", DEFAULT, name)
    return DEFAULT


def _json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, ValueError) as error:
        log.warning("Kandu leaves out the theme file %s: %s", path, error)
        return {}
    return data if isinstance(data, dict) else {}


def _folder(name, local_dir):
    return themes(local_dir).get(name) or DIR / DEFAULT


def _vocabulary_file(name, code, local_dir):
    return _json(_folder(name, local_dir) / "vocabulary" / f"{code}.json")


def vocabulary(name=DEFAULT, code=ENGLISH, local_dir=None):
    """The theme's word for each of Kandu's roles and things in that language. A word it lacks is Hive's in that
    language, and one Hive lacks in it is Hive's English word."""
    hive = _vocabulary_file(DEFAULT, ENGLISH, None) | _vocabulary_file(DEFAULT, code, None)
    return hive | (_vocabulary_file(name, code, local_dir) if name != DEFAULT else {})


def codes(name=DEFAULT, local_dir=None):
    """The languages the theme has a vocabulary file for."""
    return sorted(path.stem for path in (_folder(name, local_dir) / "vocabulary").glob("*.json"))


def _word(words, key):
    word = words.get(key.lower() if key[:1].isupper() else key)
    if not isinstance(word, str):
        return None
    return word[:1].upper() + word[1:] if key[:1].isupper() else word


def resolve(value, words):
    """The value with each `{{key}}` in its strings replaced by the vocabulary's word, in dicts' values and lists'
    items, never in a dict's keys. A key the vocabulary lacks stays as it is written."""
    if isinstance(value, str):
        return WORD.sub(lambda m: _word(words, m.group(1)) or m.group(0), value)
    if isinstance(value, dict):
        return {key: resolve(item, words) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, words) for item in value]
    return value


def describe(name=DEFAULT, local_dir=None):
    """The theme as the API serves it: its name, its own names in each language, whether it is the install's own,
    its colours, and the files of its picture."""
    folder = _folder(name, local_dir)
    own = _json(folder / "theme.json")
    hive = _json(DIR / DEFAULT / "theme.json")
    colors = {scheme: hive.get("colors", {}).get(scheme, {}) | own.get("colors", {}).get(scheme, {})
              for scheme in ("light", "dark")}
    return {"name": name, "names": hive.get("names", {}) | own.get("names", {}),
            "own": folder.parent != DIR, "colors": colors}


def file(name, filename, local_dir=None):
    """A file of the theme's folder the page loads, as bytes, Hive's where the theme has none. The stylesheet starts
    with the theme's colours, light and dark."""
    if filename not in FILES:
        raise KeyError(filename)
    path = _folder(name, local_dir) / filename
    body = (path if path.is_file() else DIR / DEFAULT / filename).read_bytes()
    if filename == "overview.css":
        body = _colors_css(describe(name, local_dir)["colors"]).encode("utf-8") + body
    return body


def _colors_css(colors):
    def block(values):
        return "; ".join(f"--{key}:{value}" for key, value in values.items() if _SAFE.fullmatch(f"{key}:{value}"))
    return (f"/* The theme's colours. */\n:root {{ {block(colors['light'])}; }}\n"
            f"@media (prefers-color-scheme: dark) {{ :root {{ {block(colors['dark'])}; }} }}\n")


_SAFE = re.compile(r"[a-z][a-z0-9-]*:[#\w\s.,%()-]+")  # a colour, never a way out of its block


def _readable(path):
    """Why the JSON file cannot be a theme's, or None: it must be a UTF-8 JSON object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "missing"
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return str(error)
    return None if isinstance(data, dict) else "not a JSON object"


def problem(name, local_dir=None):
    """What makes the theme's folder broken, or None when it is whole: `code` is `colors` (theme.json unreadable, or
    without its `light` and `dark` colours) or `vocabulary` (no vocabulary file, or one that is not a JSON object of
    words), with the `file` and the `detail`. The settings tab never offers a broken theme (DESIGN §7)."""
    folder = themes(local_dir).get(name) or (_own_dir(local_dir) / name if _own_dir(local_dir) else None)
    if folder is None or not folder.is_dir():
        return {"code": "missing", "file": "", "detail": f"no theme named {name!r}"}
    detail = _readable(folder / "theme.json")
    colors = {} if detail else json.loads((folder / "theme.json").read_text(encoding="utf-8")).get("colors")
    if not detail and not (isinstance(colors, dict) and all(isinstance(colors.get(s), dict) and colors[s]
                                                            for s in ("light", "dark"))):
        detail = "no light and dark colours"
    if detail:
        return {"code": "colors", "file": "theme.json", "detail": detail}
    files = sorted((folder / "vocabulary").glob("*.json"))
    if not files:
        return {"code": "vocabulary", "file": "vocabulary/", "detail": "no vocabulary file"}
    for path in files:
        detail = _readable(path)
        if not detail:
            words = json.loads(path.read_text(encoding="utf-8"))
            wrong = next((key for key, word in words.items() if not isinstance(word, str)), None)
            detail = f"{wrong!r} is not a word" if wrong is not None else None
        if detail:
            return {"code": "vocabulary", "file": f"vocabulary/{path.name}", "detail": detail}
    return None


def catalog(local_dir=None):
    """Every theme the settings tab lists, in the order of `themes`: its name, its own names, whether it is the
    install's own, and its problem or None. A folder of the install's own themes without theme.json is listed too,
    as broken, so the owner sees why it is not offered."""
    names = list(themes(local_dir))
    own = _own_dir(local_dir)
    if own and own.is_dir():
        names += [path.name for path in sorted(own.iterdir()) if path.is_dir() and path.name not in names
                  and NAME.fullmatch(path.name) and not (DIR / path.name).is_dir()]
    listed = []
    for name in names:
        folder = themes(local_dir).get(name)
        names_of = _json(folder / "theme.json").get("names") if folder else None
        listed.append({"name": name, "names": names_of if isinstance(names_of, dict) else {},
                       "own": folder is None or folder.parent != DIR, "problem": problem(name, local_dir)})
    return listed


def offered(local_dir=None):
    """The names of the themes the settings tab offers: every one present that is whole."""
    return [each["name"] for each in catalog(local_dir) if each["problem"] is None]
