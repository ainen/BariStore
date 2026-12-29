"""Public Git release sources, independent of the installer and its credentials."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
from urllib.parse import quote, unquote, urlsplit

from . import git_tokens, http


class GitSourceError(ValueError):
    pass


NO_IPA = "No IPA files were found in this release."
NO_DIGEST = "The release does not publish a SHA-256 checksum. Continue only if you trust the publisher."
BAD_DIGEST = "The release returned an invalid SHA-256 checksum."
_LIMIT = 2 << 20
_SLUG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")
_DIGEST = re.compile(r"(?:sha256:)?([0-9a-f]{64})\Z", re.I)
_PRERELEASE = re.compile(r"(?:[.-])(?:alpha|beta|rc|nightly|preview|pre)(?:[.\d-]|$)", re.I)
_NUMERIC_TAG = re.compile(r"v?([0-9]+(?:\.[0-9]+){1,3})\Z", re.I)


def _parts(url, *, query=False):
    if not isinstance(url, str) or not url.startswith("https://") or any(c.isspace() for c in url):
        return None, []
    try:
        u = urlsplit(url)
        if u.hostname not in {"github.com", "gitlab.com"} or u.port is not None or u.username is not None \
                or u.password is not None or u.fragment or u.query and not query:
            return None, []
        raw = u.path[1:].removesuffix("/").split("/") if u.path.startswith("/") else []
        path = [unquote(p, errors="strict") for p in raw]
    except (ValueError, UnicodeError):
        return None, []
    if not path or any(not p or p in (".", "..") or any(x in p for x in ("/", "\\", "%"))
                       or any(ord(c) < 32 or ord(c) == 127 for c in p) for p in path):
        return None, []
    return u, path


@dataclass(frozen=True)
class Repository:
    host: str
    slug: str

    @property
    def url(self):
        return "https://%s/%s" % (self.host, self.slug)

    @property
    def provider(self):
        return "GitHub" if self.host == "github.com" else "GitLab"

    @classmethod
    def make(cls, host, path):
        if not 2 <= len(path) <= 12 or host == "github.com" and len(path) != 2:
            return None
        if not all(_SLUG.fullmatch(p) for p in path):
            return None
        if host == "github.com" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", path[0]):
            return None
        return cls(host, "/".join(path).lower())


def repository(url):
    u, path = _parts(url)
    if u is None:
        return None
    if u.hostname == "github.com" and len(path) == 3 and path[-1] == "releases":
        path = path[:2]
    elif u.hostname == "gitlab.com" and path[-2:] == ["-", "releases"]:
        path = path[:-2]
    if len(path) >= 2:
        path[-1] = path[-1].removesuffix(".git")
    return Repository.make(u.hostname, path)


@dataclass(frozen=True)
class DirectIPA:
    repo: Repository
    filename: str
    tag: str = ""


def direct_ipa(url):
    u, p = _parts(url, query=True)
    if u is None or not p[-1].lower().endswith(".ipa"):
        return None
    repo, tag = None, ""
    if u.hostname == "github.com" and len(p) == 6 and p[2] == "releases":
        if p[3] == "download" or p[3:5] == ["latest", "download"]:
            repo = Repository.make(u.hostname, p[:2])
            tag = p[4] if p[3] == "download" else ""
    elif u.hostname == "gitlab.com" and "-" in p:
        cut = p.index("-")
        tail = p[cut + 1:]
        if len(tail) >= 4 and tail[0] == "releases" and tail[2] == "downloads":
            repo, tag = Repository.make(u.hostname, p[:cut]), tail[1]
        elif len(tail) >= 3 and (tail[0] in ("uploads", "package_files")
                                or tail[:4] == ["releases", "permalink", "latest", "downloads"]):
            repo = Repository.make(u.hostname, p[:cut])
    return DirectIPA(repo, p[-1], tag) if repo else None


def digest(value):
    """Absent digest is distinct from malformed published metadata."""
    if value is None:
        return ""
    match = _DIGEST.fullmatch(value) if isinstance(value, str) else None
    if not match:
        return "invalid"
    return match.group(1).lower()


def _text(obj, key, limit=4000):
    value = obj.get(key) if isinstance(obj, dict) else None
    return value.strip()[:limit] if isinstance(value, str) else ""


def _json(client, url, repo):
    # The API URLs are built here, never taken from a release or an asset.
    # Do not follow API redirects: if a project moved, the user can add its new URL.
    headers = {"Accept": "application/json"}
    if repo.host == "github.com":
        headers.update({"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
    token = git_tokens.read(repo.provider)
    if token:
        headers["Authorization"] = "Bearer " + token
    r = client.get(url, headers=headers, redirects=0)
    if r.status in (403, 429) and (r.status == 429 or r.headers.get("X-RateLimit-Remaining") == "0"
                                  or r.headers.get("RateLimit-Remaining") == "0"):
        r.close()
        raise GitSourceError("Too many requests. Try again later.")
    if not r.ok:
        r.close()
        raise GitSourceError("It answered HTTP %d." % r.status)
    raw = r.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise GitSourceError("The source could not be read.")
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        raise GitSourceError("The source could not be read.") from None


def _gitlab_package(url):
    """A GitLab generic package URL can name a project by ID or encoded slug."""
    try:
        u = urlsplit(url)
        p = u.path.removeprefix("/").split("/")
        if u.query or len(p) != 9 or p[:3] != ["api", "v4", "projects"] or p[4:6] != ["packages", "generic"]:
            return None
        project = unquote(p[3], errors="strict")
        if not re.fullmatch(r"[1-9][0-9]{0,15}", project) and not Repository.make("gitlab.com", project.split("/")):
            return None
        p[3] = "1"
        parsed, rest = _parts(u._replace(path="/" + "/".join(p)).geturl())
        if parsed is not None and parsed.hostname == "gitlab.com":
            return project, rest[-1]
    except (ValueError, UnicodeError):
        pass
    return None


def resolved_direct(client, url):
    """Resolve the owner of a generic-package link through public project metadata."""
    found = direct_ipa(url)
    if found:
        return found
    package = _gitlab_package(url)
    if not package or not package[1].lower().endswith(".ipa"):
        return None
    project, name = package
    repo = Repository.make("gitlab.com", project.split("/"))
    if repo:
        return DirectIPA(repo, name)
    ident = Repository("gitlab.com", project)
    info = _json(client, "https://gitlab.com/api/v4/projects/" + project, ident)
    if not isinstance(info, dict) or str(info.get("id")) != project or info.get("visibility") != "public":
        return None
    repo = Repository.make("gitlab.com", _text(info, "path_with_namespace").split("/"))
    return DirectIPA(repo, name) if repo else None


def _gitlab_link(url, repo, project_id):
    package = _gitlab_package(url)
    if package:
        return package[0].lower() in (str(project_id), repo.slug)
    # The underlying link does not itself need .ipa when the same project
    # advertises a direct IPA alias; both have to stay inside this project.
    u, p = _parts(url)
    if u is None or u.hostname != repo.host:
        return False
    parts = repo.slug.split("/")
    return len(p) >= len(parts) + 3 and [x.lower() for x in p[:len(parts)]] == parts \
        and p[len(parts)] == "-" and p[len(parts) + 1] in ("releases", "uploads", "package_files")


def _gitlab_asset(url, repo, project_id):
    package = _gitlab_package(url)
    _, path = _parts(url)
    filename = package[1] if package else (path[-1] if path else "")
    return filename if filename.lower().endswith(".ipa") and _gitlab_link(url, repo, project_id) else ""


def _variant(filename, tag):
    version = _NUMERIC_TAG.fullmatch(tag)
    if not version:
        return filename
    pattern = r"(?<![A-Za-z0-9])(?<![0-9]\.)(?:[vV])?" + re.escape(version[1]) + r"(?![A-Za-z0-9]|\.[0-9])"
    matched = list(re.finditer(pattern, filename))
    if len(matched) != 1:
        return filename
    start, end = matched[0].span()
    return filename[:start] + "{version}" + filename[end:]


def app_key(repo, variant):
    # Synthetic catalog key only; never an actual installed bundle identifier.
    return "git:" + hashlib.sha256((repo.url + "\n" + variant).encode()).hexdigest()[:32]


def file_key(direct, installed_version=""):
    return app_key(direct.repo, _variant(direct.filename, direct.tag or installed_version))


def _time(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else None
    except (AttributeError, ValueError):
        return None


def _icon(url):
    try:
        u = urlsplit(url)
        if u.scheme == "https" and u.hostname in {"avatars.githubusercontent.com", "gitlab.com",
                                                  "secure.gravatar.com"} and u.port is None and u.username is None:
            return url
    except ValueError:
        pass
    return ""


def _gh_assets(doc, repo):
    tag = _text(doc, "tag_name", 200)
    for a in doc.get("assets", ()) if isinstance(doc.get("assets"), list) else ():
        url, name = _text(a, "browser_download_url"), _text(a, "name", 240)
        d = direct_ipa(url)
        u, _ = _parts(url)
        if d and u and d.repo == repo and d.tag == tag and d.filename == name and a.get("state") == "uploaded":
            size = a.get("size")
            yield name, url, size if type(size) is int and size > 0 else 0, digest(a.get("digest"))


def _gl_assets(doc, repo, project_id):
    assets = doc.get("assets")
    links = assets.get("links") if isinstance(assets, dict) else None
    for a in links if isinstance(links, list) else ():
        base, alias = _text(a, "url"), _text(a, "direct_asset_url")
        if not _gitlab_link(base, repo, project_id):
            continue
        for url in (alias, base):
            filename = _gitlab_asset(url, repo, project_id)
            if filename:
                yield filename, url, 0, ""
                break


def _github_releases(client, repo, tag):
    base = "https://api.github.com/repos/" + repo.slug
    suffix = "tags/" + quote(tag, safe="") if tag else "latest"
    doc = _json(client, base + "/releases/" + suffix, repo)
    try:
        project = _json(client, base, repo)
    except (http.HttpError, GitSourceError):
        project = {}
    if isinstance(project, dict) and project.get("private") is True:
        raise GitSourceError("The source could not be read.")
    return project, [doc]


def _gitlab_releases(client, repo, tag):
    base = "https://gitlab.com/api/v4/projects/" + quote(repo.slug, safe="")
    project = _json(client, base, repo)
    if not isinstance(project, dict):
        raise GitSourceError("The source could not be read.")
    project_id = project.get("id")
    if (type(project_id) is not int or project_id <= 0
            or project.get("visibility") != "public"
            or _text(project, "path_with_namespace").lower() != repo.slug):
        raise GitSourceError("The source could not be read.")
    releases = "https://gitlab.com/api/v4/projects/%d/releases" % project_id
    raw = _json(client, releases + ("/" + quote(tag, safe="") if tag else "?per_page=12"), repo)
    return project, [raw] if tag else (raw if isinstance(raw, list) else [])


def _stable_release(doc, tag, github):
    """Return the display version and publication date, or no stable release."""
    if not isinstance(doc, dict) or any(doc.get(k) for k in ("draft", "prerelease", "upcoming_release")):
        return None
    version = _text(doc, "tag_name", 200)
    if not version or (tag and version != tag) or (not github and _PRERELEASE.search(version)):
        return None
    date = _text(doc, "published_at" if github else "released_at", 64)
    when = _time(date)
    if when and when > datetime.now(timezone.utc):
        return None
    return version, date


def release(client, repo, tag=""):
    """Read a stable release and translate its IPA assets into catalog entries."""
    github = repo.provider == "GitHub"
    read = _github_releases if github else _gitlab_releases
    project, docs = read(client, repo, tag)
    for doc in docs:
        release_info = _stable_release(doc, tag, github)
        if not release_info:
            continue
        version, date = release_info
        assets = _gh_assets(doc, repo) if github else _gl_assets(doc, repo, project["id"])
        files = {}
        for name, url, size, sha in assets:
            files.setdefault(name, (url, size, sha))
        if files:
            return _catalog(repo, project, doc, version, date, files)
    raise GitSourceError(NO_IPA)


def _catalog(repo, project, doc, version, date, files):
    name = _text(project, "name", 160) or repo.slug.rsplit("/", 1)[-1]
    name = re.sub(r"[-_. ]+iOS$", "", name, flags=re.I) or name
    owner = project.get("owner") if isinstance(project, dict) else None
    if not owner and isinstance(project, dict):
        owner = project.get("namespace")
    display_owner = _text(owner, "login", 160) or _text(owner, "name", 160) or repo.slug.rsplit("/", 1)[0]
    icon = _icon(_text(project, "avatar_url") or _text(owner, "avatar_url"))
    about = _text(project, "description")
    keys = {filename: _variant(filename, version) for filename in files}
    counts = Counter(keys.values())
    notes = _text(doc, "body" if repo.provider == "GitHub" else "description", 8000)
    apps = []
    for filename, (url, size, sha) in list(files.items())[:50]:
        candidate = keys[filename]
        key = app_key(repo, candidate if counts[candidate] == 1 else filename)
        v = {"source": name, "source_url": repo.url, "channel": "", "version": version,
             "date": date, "url": url, "size": size, "sha256": sha, "min_os": "",
             "notes": notes,
             "warning": "", "copy": "", "git": repo.provider, "asset_name": filename,
             "multiple_assets": len(files) > 1, "public": True}
        apps.append({"key": key, "bundle_id": "", "name": name, "developer": display_owner, "subtitle": "",
                     "description": about, "icon": icon, "tint": "", "category": "", "recommended": False,
                     "screenshots": [], "versions": [v]})
    return {"url": repo.url, "name": name, "identifier": app_key(repo, ""), "apps": apps, "news": []}
