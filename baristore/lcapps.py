"""LiveContainer's apps (My Apps › In LiveContainer), read on the device
through house_arrest as LiveContainer lists them (LiveContainerSwiftUIApp.swift,
LCAppInfo.m; LiveContainer/LiveContainer, read 2026-12-09): each folder
Documents/Applications/*.app, its Info.plist and LCAppInfo.plist, and its icon
(`_icon`). Its hidden and locked apps are
left out (LiveContainer asks for Face ID before it shows or opens them), and so
are the apps it shares with its copies: they are in its app group, which
house_arrest does not open (owner, 1.4.0-alpha.3: not shown unless it can be
done for certain).

An app runs with JIT as LiveContainer's own JIT launch does: LiveContainer
started under the debugger with the app's folder as its `selected` setting,
which LiveContainerMain (LCBootstrap.m) reads before anything else; here the
launch argument `-selected FOLDER` (NSUserDefaults reads its arguments
first). An app LiveContainer never ran gets its data container first, as
LiveContainer's own run does (`give_container`)."""

import base64
from collections import Counter
import hashlib
import io
import json
import os
import plistlib
import random
import re
import threading
import time
import urllib.parse
import uuid

from . import git_sources, png, state, store
from .log import line as log

APPS = "/Documents/Applications"
DATA = "/Documents/Data/Application"
KEYCHAIN_GROUPS = 128   # LiveContainer's SharedModel.keychainAccessGroupCount
ICON = "LCAppIconLight.png"
MOST = 4 << 20


# User-provided shortcuts are not evidence of an installation. Never use
# them for JIT, updates, container access or the automatically detected count.
_launch_lock = threading.Lock()
_LAUNCH = "livecontainer://livecontainer-launch?"
_INVALID = "Paste a launch URL copied from LiveContainer."


def launch_url(text):
    """Only accept LiveContainer's Copy Launch URL format. Leave authentication to LC."""
    text = text.strip()
    if len(text) > 2048 or not text.startswith(_LAUNCH) or "#" in text or not text.isprintable():
        raise ValueError(_INVALID)
    parts = {}
    for pair in text[len(_LAUNCH):].split("&"):
        key, _, raw = pair.partition("=")
        if key not in ("bundle-name", "container-folder-name") or key in parts:
            raise ValueError(_INVALID)
        try:
            value = urllib.parse.unquote(raw, errors="strict")
        except UnicodeError:
            raise ValueError(_INVALID) from None
        if (not 1 <= len(value) <= 255 or not value.isprintable() or value.startswith(".")
                or value != value.strip() or any(c in value for c in "/\\%?#&=")):
            raise ValueError(_INVALID)
        parts[key] = value
    folder = parts.get("bundle-name", "")
    if not folder.endswith(".app"):
        raise ValueError(_INVALID)
    query = [("bundle-name", folder)]
    if "container-folder-name" in parts:
        query.append(("container-folder-name", parts["container-folder-name"]))
    url = _LAUNCH + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
    if len(url) > 2048:
        raise ValueError(_INVALID)
    return url, folder[:-4]


def _links():
    data = state.read_json(state.path("lc-links.json"))
    return data if isinstance(data, dict) else {}


def bookmarks():
    return [{"id": key, "name": item["name"]} for key, item in _links().items()
            if isinstance(item, dict) and isinstance(item.get("name"), str)]


def add_bookmark(text, label):
    url, fallback = launch_url(text)
    key = hashlib.sha256(url.encode()).hexdigest()
    label = label.strip()
    if len(label) > 80 or not label.isprintable():
        raise ValueError(_INVALID)
    with _launch_lock:
        links = dict(_links())
        item = links.get(key)
        old = item.get("name") if isinstance(item, dict) else None
        links[key] = {"name": label or (old if isinstance(old, str) and old else fallback), "url": url}
        state.write_private(state.path("lc-links.json"), json.dumps(links))


def remove_bookmark(key):
    with _launch_lock:
        links = dict(_links())
        if key in links:
            del links[key]
            state.write_private(state.path("lc-links.json"), json.dumps(links))


def bookmark_url(key):
    item = _links().get(key)
    if not isinstance(item, dict) or not isinstance(item.get("url"), str):
        raise ValueError(_INVALID)
    url, _ = launch_url(item["url"])
    if hashlib.sha256(url.encode()).hexdigest() != key:
        raise ValueError(_INVALID)
    return url


def _plist(afc, path):
    from .device import services
    try:
        d = plistlib.loads(afc.read_file(path, MOST))
    except (services.ServiceError, ValueError, plistlib.InvalidFileException):
        return None
    except Exception as e:  # an XML plist that does not parse
        log("livecontainer: %s not read: %s" % (path, e))
        return None
    return d if isinstance(d, dict) else None


def _entry(folder, info, lc):
    """An app as the page gets it, from its Info.plist and LCAppInfo.plist
    (LCAppInfo.m's bundleIdentifier, displayName, version)."""
    s = lambda d, k: d.get(k) if isinstance(d.get(k), str) else ""
    bundle_id = (s(lc, "LCOrignalBundleIdentifier") if lc.get("doUseLCBundleId") is True else "") \
        or s(info, "CFBundleIdentifier")
    return {"folder": folder, "bundle_id": bundle_id,
            "name": s(info, "CFBundleDisplayName") or s(info, "CFBundleName") or s(info, "CFBundleExecutable") or folder,
            "version": s(info, "CFBundleShortVersionString") or s(info, "CFBundleVersion"),
            "jit": lc.get("isJITNeeded") is True, "lc_script": bool(s(lc, "jitLaunchScriptJs")), "icon": ""}


def _shown(lc):
    return lc.get("isHidden") is not True and lc.get("isLocked") is not True


def read(afc, before=()):
    """The apps in LiveContainer's own Documents (`afc` rooted in its
    container). An icon is read again only when its app's version changed."""
    from .device import services
    try:
        folders = afc.read_dir(APPS)
    except services.ServiceError:
        return []
    known = {a["folder"]: a for a in before}
    out = []
    for folder in sorted(folders, key=str.casefold):
        if not folder.endswith(".app"):
            continue
        base = "%s/%s" % (APPS, folder)
        info = _plist(afc, base + "/Info.plist")
        if info is None:
            continue
        lc = _plist(afc, base + "/LCAppInfo.plist") or {}
        if not _shown(lc):
            continue
        a = _entry(folder, info, lc)
        if not a["bundle_id"]:
            continue
        old = known.get(folder)
        if old and old.get("version") == a["version"] and old.get("icon", "").startswith(
                "lc:%s#" % _icon_name(a["bundle_id"])) and _icon_file(old["icon"]):
            a["icon"] = old["icon"]
        else:
            data = _icon(afc, base, info)
            a["icon"] = _keep_icon(a["bundle_id"], data) if data else ""
        out.append(a)
    return out


def _icon(afc, base, info):
    """The app's own icon, the widest of the files its Info.plist names
    (bundle.icon_files), else the one LiveContainer drew for its list
    (LCAppIconLight.png, IconServices' home screen icon: masked, with a
    border, which the page's own shape cut into: owner, 1.4.0-alpha.4, "çok
    kalitesiz"); b"" when neither is there."""
    from .device import services
    from .sign import bundle
    try:
        names = [n for n in afc.read_dir(base) if not n.startswith("LCAppIcon")]
    except services.ServiceError:
        names = []
    best, width = b"", 0
    for name in sorted(bundle.icon_files(info, names), key=lambda n: ("@3x" not in n, "@2x" not in n))[:8]:
        try:
            data = afc.read_file(base + "/" + name, MOST)
        except services.ServiceError:
            continue
        w = (png.size_of(data) or (0, 0))[0]
        if w > width:
            best, width = data, w
    if best:
        return best
    try:
        return afc.read_file(base + "/" + ICON, MOST)
    except services.ServiceError:
        return b""


def find(afc, bundle_id, before=()):
    """The app with `bundle_id` (as LiveContainer names it, in any case) and
    the JIT script LiveContainer keeps for it (its text, or ""), read anew;
    None when LiveContainer does not have it (or hides or locks it)."""
    want = bundle_id.strip().lower()
    hinted = [a["folder"] for a in before if a.get("bundle_id", "").lower() == want]
    for folder in hinted:
        found = _one(afc, folder, want)
        if found:
            return found
    for a in read(afc, before):
        if a["bundle_id"].lower() == want:
            return _one(afc, a["folder"], want)
    return None


def _one(afc, folder, want):
    base = "%s/%s" % (APPS, folder)
    info = _plist(afc, base + "/Info.plist")
    lc = _plist(afc, base + "/LCAppInfo.plist") or {}
    if info is None or not _shown(lc):
        return None
    a = _entry(folder, info, lc)
    if a["bundle_id"].lower() != want:
        return None
    script = ""
    if a["lc_script"]:
        # LiveContainer keeps the script the user chose for the app in base64 (LCAppSettingsView.swift).
        try:
            script = base64.b64decode(lc["jitLaunchScriptJs"]).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            log("livecontainer: %s's JIT script is not readable" % a["name"])
    return a, script


def give_container(afc, folder, bundle_id):
    """A data container for an app LiveContainer never ran, made as its
    runApp makes one before the first run (LCAppModel.swift, LCContainer.swift):
    Data/Application/<UUID> with LCContainerInfo.plist, named in the app's
    LCAppInfo.plist (LCContainers, LCDataUUID). Launched without one,
    LiveContainer stops at "Container not found!" (LCBootstrap.m; owner,
    1.4.0-alpha.4: ARMSX2, installed and opened with JIT at once, crashed; the
    next try worked once LiveContainer had been opened). An app with
    containers but no default one gets its first as the default."""
    from .device import services
    path = "%s/%s/LCAppInfo.plist" % (APPS, folder)
    lc = _plist(afc, path) or {}
    if isinstance(lc.get("LCDataUUID"), str) and lc["LCDataUUID"]:
        return
    names = [c.get("folderName") for c in lc.get("LCContainers") or [] if isinstance(c, dict)]
    names = [n for n in names if isinstance(n, str) and n]
    if names:
        lc["LCDataUUID"] = names[0]
    else:
        name = str(uuid.uuid4()).upper()
        for d in ("/Documents/Data", DATA, DATA + "/" + name):
            try:
                afc.mkdir(d)
            except services.ServiceError:
                pass
        info = {"appIdentifier": bundle_id, "name": name, "keychainGroupId": random.randrange(KEYCHAIN_GROUPS),
                "isolateAppGroup": False, "spoofIdentifierForVendor": False}
        _write(afc, "%s/%s/LCContainerInfo.plist" % (DATA, name), info)
        lc["LCContainers"] = [{"folderName": name, "name": name}]
        lc["LCDataUUID"] = name
    _write(afc, path, lc)
    log("livecontainer: %s had no data container: %s" % (bundle_id, lc["LCDataUUID"]))


def _write(afc, path, d):
    data = plistlib.dumps(d, fmt=plistlib.FMT_BINARY)
    afc.write_file(path, io.BytesIO(data), len(data))


# --- kept between runs -------------------------------------------------------------------

def icon_dir():
    return state.path("lc-icons")


def _icon_name(bundle_id):
    """Its own name since 1.4.0-alpha.5, so the icons alpha.4 kept from
    LiveContainer's list are read again."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", bundle_id)[:120] + ".icon.png"


def _keep_icon(bundle_id, data):
    """Keeps an app's icon; its address for icons.py ("lc:<file>#<its hash>":
    a new picture is a new address, not the old one's cache)."""
    name = _icon_name(bundle_id)
    os.makedirs(icon_dir(), exist_ok=True)
    path = os.path.join(icon_dir(), name)
    with open(path + ".tmp", "wb") as f:
        f.write(data)
    os.replace(path + ".tmp", path)
    return "lc:%s#%s" % (name, hashlib.sha256(data).hexdigest()[:10])


def _icon_file(url):
    name = url[3:].split("#")[0] if url.startswith("lc:") else ""
    if not re.fullmatch(r"[A-Za-z0-9._-]+\.png", name):
        return None
    path = os.path.join(icon_dir(), name)
    return path if os.path.isfile(path) else None


def icon(url):
    """The picture at an "lc:" address, or None."""
    path = _icon_file(url)
    if path is None:
        return None
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def saved():
    """LiveContainer's apps as last read: {"lc", "apps", "at"}, or None."""
    try:
        with open(state.path("lc-apps.json"), "rb") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or not isinstance(d.get("apps"), list):
        return None
    d["apps"] = [a for a in d["apps"] if isinstance(a, dict) and isinstance(a.get("bundle_id"), str)
                 and isinstance(a.get("folder"), str)]
    # Old cache rows combined install receipts with handoff-only observations.
    if not d.get("git_receipts_only"):
        d.pop("git_keys", None)
    return d


def saved_apps():
    """The apps last read, or []."""
    return (saved() or {"apps": []})["apps"]


def save(lc, apps, source_receipts=None):
    d = {"lc": lc, "apps": apps, "at": int(time.time()),
         "git_receipts_only": True,
         "git_keys": matched_git_keys(lc, apps, source_receipts or {}),
         "git_hints": suggested_git_keys(lc, apps)}
    state.write_private(state.path("lc-apps.json"), json.dumps(d))
    wanted = {_icon_name(a["bundle_id"]) for a in apps}
    try:
        for name in os.listdir(icon_dir()):
            if name not in wanted:
                os.remove(os.path.join(icon_dir(), name))
    except OSError:
        pass
    return d


# --- updates -------------------------------------------------------------------------------

def newer(a, b):
    """Whether version `a` is newer than `b`, as an update is (store.newer: "1.10" after "1.9", "1.0" is "1");
    never when either has no numbers."""
    return store.newer({"version": a}, b)


_git_lock = threading.Lock()


def _handoffs():
    d = state.read_json(state.path("lc-git-handoffs.json"))
    return d if isinstance(d, dict) else {}


def _identity(lc, bundle_id, version):
    return json.dumps([lc, bundle_id.casefold(), version])


def remember_git_handoff(lc, info, key):
    """Remember where a verified IPA came from, not which variant was installed."""
    version = info.version or info.build
    if not lc or not key or not version:
        return
    target = _identity(lc, info.id, version)
    with _git_lock:
        d = dict(_handoffs())
        d.pop(target, None)
        d[target] = key
        state.write_private(state.path("lc-git-handoffs.json"), json.dumps(dict(list(d.items())[-256:])))


def git_source_receipts(afc, lc):
    """Optional Git release receipts from LiveContainer versions that publish them."""
    if not re.fullmatch(r"[A-Za-z0-9.-]+", lc):
        return {}
    prefs = _plist(afc, "/Library/Preferences/%s.plist" % lc) or {}
    raw = prefs.get("LCGitHubSourceReceipts")
    if not isinstance(raw, bytes) or len(raw) > 512 << 10:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _receipt_variant(receipt):
    if not isinstance(receipt, dict):
        return None
    selected = receipt.get("selection")
    if not isinstance(selected, dict):
        return None
    bid, version = receipt.get("bundleIdentifier"), receipt.get("installedVersion")
    repo_url, filename = selected.get("repository"), selected.get("asset")
    if not all(isinstance(x, str) and 0 < len(x) <= 2048 for x in (bid, version, repo_url, filename)):
        return None
    repo = git_sources.repository(repo_url)
    if not repo or not filename.lower().endswith(".ipa") or any(c in filename for c in "/\\"):
        return None
    tag = selected.get("tag")
    direct = git_sources.DirectIPA(repo, filename, tag if isinstance(tag, str) else "")
    return bid, version, git_sources.file_key(direct, version)


def matched_git_keys(lc, apps, receipts):
    """Match the exact variant to an installed guest; do not resolve conflicts by name."""
    variants = {}
    for receipt in receipts.values():
        match = _receipt_variant(receipt)
        if match:
            bundle_id, version, key = match
            variants.setdefault(_identity(lc, bundle_id, version), set()).add(key)

    keys = {}
    for app in apps:
        version, folder = app.get("version"), app.get("folder")
        if not version or not folder:
            continue
        identity = _identity(lc, app["bundle_id"], version)
        choices = variants.get(identity, set())
        if len(choices) == 1:
            keys[folder] = next(iter(choices))
    return keys


def suggested_git_keys(lc, apps):
    """A completed file transfer can suggest a repository, never prove a variant."""
    by_id, exact = {}, {}
    for identity, key in _handoffs().items():
        if not isinstance(key, str) or not key.startswith("git:"):
            continue
        try:
            host, bundle_id, _ = json.loads(identity)
        except (ValueError, TypeError, RecursionError):
            continue
        if host == lc and isinstance(bundle_id, str):
            by_id[bundle_id] = key
            exact[identity] = key
    return {app["folder"]: exact.get(_identity(lc, app["bundle_id"], app["version"]))
            or by_id[app["bundle_id"].casefold()] for app in apps
            if app.get("folder") and app.get("version") and app["bundle_id"].casefold() in by_id}


def _git_sources(app):
    return {v["source_url"] for v in app.get("versions", ())
            if v.get("git") and v.get("source_url")}


def _git_update_choices(d, app, by_key, by_git_source):
    """Offer explicit assets from known repositories, not a guessed installed variant."""
    # Receipts can identify a source, but should not bypass a user’s IPA choice.
    key = git_key(d, app) or d.get("git_hints", {}).get(app.get("folder"))
    source = by_key.get(key)
    if not source:
        return []
    choices = {}
    for repo in sorted(_git_sources(source)):
        for candidate in by_git_source.get(repo, ()):
            key = candidate["key"]
            for index, v in enumerate(candidate.get("versions", ())):
                if (v.get("source_url") != repo or not v.get("git")
                        or v.get("channel", "") not in ("", "stable")
                        or not newer(v.get("version"), app["version"])):
                    continue
                if key in choices and not newer(v["version"], choices[key]["to"]):
                    continue
                choices[key] = {"key": key, "version": index, "to": v["version"], "git": True,
                                "offer": store.offer_id(key, v), "eligible": True,
                                "name": v.get("asset_name") or candidate.get("name", ""),
                                "source": v.get("source", "")}
    return list(choices.values())


def git_offer(d, catalog, folder, key, index, offer):
    """Require the requested update to still be offered for this guest."""
    if not d:
        return False
    for guest in with_updates(d, catalog)["apps"]:
        if guest.get("folder") != folder:
            continue
        update = guest.get("update") or {}
        return any(v.get("git") and v.get("eligible", True)
                   and (v.get("key"), v.get("version"), v.get("offer")) == (key, index, offer)
                   for v in update.get("choices", (update,)))
    return False


def git_key(d, app):
    return d.get("git_keys", {}).get(app.get("folder"), "")


def _altstore_updates(app, candidates):
    """The standard source's newest offer per track and its best update."""
    best, choices = None, {}
    for candidate in candidates:
        for index, v in enumerate(candidate.get("versions", [])):
            if v.get("git") or v.get("channel", "") not in ("", "stable"):
                continue
            key = candidate["key"]
            name = v.get("app_name") or candidate.get("name", "")
            group = (name, v.get("source_url", ""), key)
            if group in choices and not newer(v.get("version"), choices[group]["to"]):
                continue
            option = {"key": key, "version": index, "to": v["version"]}
            if v.get("offer"):
                option["offer"] = v["offer"]
            eligible = newer(v.get("version"), app["version"])
            choices[group] = dict(option, name=name, source=v.get("source", ""), eligible=eligible)
            if eligible and (best is None or newer(v.get("version"), best["to"])):
                best = option
    choices = list(choices.values())
    if best and len(choices) > 1 and "offer" in best:
        best["choices"] = choices
    return best, choices


def with_updates(d, catalog):
    """Render installed guests and their available updates for My Apps."""
    if not d:
        return None
    by_id, by_key, by_git_source = {}, {}, {}
    for candidate in catalog:
        by_id.setdefault(str(candidate.get("bundle_id", "")).casefold(), []).append(candidate)
        by_key[candidate["key"]] = candidate
        for repo in _git_sources(candidate):
            by_git_source.setdefault(repo, []).append(candidate)
    counts = Counter(app["bundle_id"].casefold() for app in d["apps"])
    apps = []
    for app in d["apps"]:
        bid = app["bundle_id"].casefold()
        standard, alt_choices = _altstore_updates(app, by_id.get(bid, ()))
        git_choices = _git_update_choices(d, app, by_key, by_git_source) if counts[bid] == 1 else []
        if git_choices:
            # Do not let an AltStore-format match hide the Git assets.
            candidates = [*git_choices, *(v for v in alt_choices if v["eligible"] and v.get("offer"))]
            best = candidates[0]
            for candidate in candidates[1:]:
                if newer(candidate["to"], best["to"]):
                    best = candidate
            update = {**best, "choices": candidates,
                      "git_variant_picker": True, "variant_unverified": not bool(git_key(d, app))}
        else:
            update = standard
        apps.append(dict(app, update=update))
    return {"apps": apps, "at": d.get("at", 0)}
