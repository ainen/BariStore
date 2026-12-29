"""Public Git metadata, catalog association and integrity tests; no real IPA downloads."""

import json
import os
import plistlib
import tempfile
import zipfile
import sys
import unittest
from threading import Event, RLock
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import helpers  # noqa: E402
from baristore import app, git_sources as git, git_tokens, install, lcapps, store, web  # noqa: E402


class Answer:
    def __init__(self, doc=None, status=200, headers=None):
        self.status, self.ok = status, status == 200
        self.doc, self.headers = doc, headers or {}

    def read(self, max_bytes):
        return json.dumps(self.doc).encode()[:max_bytes]

    def close(self):
        pass


class Client:
    def __init__(self, answers):
        self.answers, self.requests = answers, []

    def get(self, url, **kw):
        self.requests.append((url, kw))
        return self.answers[url]


GH = "https://api.github.com/repos/manic-emu/manicemu"
REPO = git.repository("https://github.com/Manic-EMU/ManicEMU/releases/")
GL = "https://gitlab.com/api/v4/projects/team%2Fmobile%2Fsample"
GL_RELEASE = "https://gitlab.com/api/v4/projects/123/releases"
DATE = "2026-11-01T00:00:00Z"


def github_asset(tag, name=None, sha=None):
    name = name or "ManicEMU.%s.SideloadJIT.ipa" % tag
    return {"name": name, "browser_download_url": "https://github.com/Manic-EMU/ManicEMU/releases/download/%s/%s" % (tag, name),
            "state": "uploaded", "size": 100, "digest": sha}


def github_client(tag, assets, *, exact=False, private=False):
    target = "/releases/tags/" + tag if exact else "/releases/latest"
    return Client({GH + target: Answer({"tag_name": tag, "assets": assets, "published_at": DATE}),
                   GH: Answer({"name": "ManicEMU", "description": "A game emulator", "private": private,
                               "owner": {"login": "Manic-EMU", "avatar_url": "https://avatars.githubusercontent.com/u/1"}})})


def gitlab_client(links):
    return Client({GL: Answer({"id": 123, "path_with_namespace": "team/mobile/sample", "visibility": "public",
                              "name": "Sample", "description": "An example app"}),
                   GL_RELEASE + "?per_page=12": Answer([{"tag_name": "v1.2.0", "released_at": DATE,
                                                          "assets": {"links": links}}])})


class GitSources(unittest.TestCase):
    def test_repository_urls_and_existing_altstore_sources(self):
        self.assertEqual(REPO.url, "https://github.com/manic-emu/manicemu")
        self.assertEqual(store.address(REPO.url), store.address("https://github.com/Manic-EMU/ManicEMU/releases"))
        self.assertEqual(git.repository("https://gitlab.com/Team/Mobile/sample/-/releases").slug, "team/mobile/sample")
        for url in ("https://github.com/p/r/raw/main/apps.json", "https://github.com/p/r?token=x",
                    "https://github.com.evil.com/p/r", "https://u@github.com/p/r", "http://github.com/p/r",
                    "https://gitlab.com/a/b/-/uploads/x.app", "https://gitlab.com/a/%2f/b",
                    "https://github.com/a/%252e%252e", "https://github.com/a/b:443"):
            self.assertIsNone(git.repository(url), url)

    def test_github_versions_and_variant_keys(self):
        old = github_asset("v2.0.2", sha="sha256:" + "a" * 64)
        phone = github_asset("v2.1.0")
        watch = github_asset("v2.1.0", "ManicEMU.v2.1.0.SideloadJIT.WithWatchOS.ipa")
        tv = github_asset("v2.1.0", "ManicEMUTV.v2.1.0.SideloadJIT.ipa")
        wrong = {**phone, "browser_download_url": phone["browser_download_url"].replace("Manic-EMU", "Somebody")}
        old_doc = git.release(github_client("v2.0.2", [old], exact=True), REPO, "v2.0.2")
        new_doc = git.release(github_client("v2.1.0", [wrong, phone, watch, tv]), REPO)
        self.assertEqual(len(new_doc["apps"]), 3)
        old_app, new_app = old_doc["apps"][0], new_doc["apps"][0]
        self.assertEqual(old_app["key"], new_app["key"])
        self.assertEqual(len({a["key"] for a in new_doc["apps"]}), 3)
        self.assertEqual(old_app["versions"][0]["sha256"], "a" * 64)
        self.assertEqual(new_app["description"], "A game emulator")
        self.assertEqual([a["name"] for a in new_doc["apps"]], ["ManicEMU"] * 3)
        self.assertEqual([a["versions"][0]["asset_name"] for a in new_doc["apps"]],
                         [a["name"] for a in (phone, watch, tv)])
        self.assertTrue(all(a["versions"][0]["multiple_assets"] for a in new_doc["apps"]))
        self.assertFalse(old_app["versions"][0]["multiple_assets"])
        self.assertTrue(store.newer(new_app["versions"][0], "2.0.2"))

    def test_ambiguous_and_malformed_variants_fail_safely(self):
        old = git.release(github_client("v2.0.2", [github_asset("v2.0.2")]), REPO)
        names = ["ManicEMU.v2.1.0.SideloadJIT.ipa", "ManicEMU.2.1.0.SideloadJIT.ipa"]
        new = git.release(github_client("v2.1.0", [github_asset("v2.1.0", n, sha="broken") for n in names]), REPO)
        self.assertNotIn(old["apps"][0]["key"], [a["key"] for a in new["apps"]])
        v = new["apps"][0]["versions"][0]
        self.assertEqual(v["sha256"], "invalid")
        with self.assertRaisesRegex(RuntimeError, "invalid SHA-256"):
            store.download(v, lambda *_: self.fail("download began"))
        self.assertEqual(git.digest(None), "")
        self.assertEqual(git.digest("SHA256:" + "A" * 64), "a" * 64)

    def test_gitlab_project_and_package_scoping(self):
        same = GL_RELEASE + "/../packages/generic/sample/v1.2.0/Sample.ipa"
        bad = "https://gitlab.com/api/v4/projects/124/packages/generic/sample/v1.2.0/Bad.ipa"
        good = GL + "/packages/generic/sample/v1.2.0/Sample.ipa"
        alias = "https://gitlab.com/team/mobile/sample/-/releases/v1.2.0/downloads/Sample.ipa"
        c = gitlab_client([{"url": good, "direct_asset_url": alias}, {"url": same}, {"url": bad},
                          {"url": "https://example.org/app.ipa", "direct_asset_url": alias}])
        repo = git.repository("https://gitlab.com/team/mobile/sample")
        read = store.read_git(repo, c=c)
        self.assertEqual(len(read["apps"]), 1)
        self.assertEqual(read["apps"][0]["versions"][0]["url"], alias)
        self.assertEqual(git.resolved_direct(c, good).repo, repo)
        self.assertEqual(git.resolved_direct(c, alias).tag, "v1.2.0")
        self.assertIsNone(git.direct_ipa("https://gitlab.com/team/mobile/sample/-/uploads/a/../Sample.ipa"))

    def test_token_sends_only_to_fixed_metadata_origin(self):
        token = "github_pat_" + "1" * 32
        c = github_client("v2.0.2", [github_asset("v2.0.2")])
        with patch.object(git_tokens, "read", return_value=token):
            git.release(c, REPO)
        self.assertTrue(c.requests)
        for url, options in c.requests:
            self.assertTrue(url.startswith("https://api.github.com/repos/"))
            self.assertEqual(options["headers"]["Authorization"], "Bearer " + token)
            self.assertEqual(options["redirects"], 0)
        self.assertEqual(git_tokens.normalized("GitHub", token), token)
        self.assertFalse(git_tokens.normalized("GitLab", token))

    def test_private_github_project_is_not_listed(self):
        with self.assertRaisesRegex(git.GitSourceError, "source could not be read"):
            git.release(github_client("v2.0.2", [github_asset("v2.0.2")], private=True), REPO)

    def test_direct_link_never_borrows_another_assets_digest(self):
        old = github_asset("v2.0.2")
        newer = github_asset("v2.0.2", "Other.ipa", "sha256:" + "1" * 64)
        read = store.read_git(REPO, "v2.0.2", github_client("v2.0.2", [newer], exact=True))
        c = object.__new__(app.App)
        with patch.object(store, "client"), patch.object(store, "read_git", return_value=read):
            identity = c.git_link(old["browser_download_url"])
        self.assertEqual(identity["url"], old["browser_download_url"])
        self.assertFalse(identity["sha256"])
        self.assertFalse(identity["key"])

    def test_repository_picker_preserves_the_selected_variant_and_checksum(self):
        phone = github_asset("v2.1.0")
        watch = github_asset("v2.1.0", "ManicEMU.v2.1.0.Watch.ipa", "sha256:" + "b" * 64)
        source = git.release(github_client("v2.1.0", [phone, watch]), REPO)
        c = object.__new__(app.App)
        c.ask = Mock(return_value=watch["name"])
        with patch.object(store, "read_git", return_value=source):
            chosen = c.git_link(REPO.url)
            self.assertEqual(chosen["key"], source["apps"][1]["key"])
            self.assertEqual(chosen["url"], watch["browser_download_url"])
            self.assertEqual(chosen["sha256"], "b" * 64)
            c.ask.return_value = "Cancel"
            with self.assertRaises(app.Cancelled):
                c.git_link(REPO.url)
        c.ask.assert_called_with("choice", "Choose an IPA", "Select the IPA to download.",
                                 [phone["name"], watch["name"], "Cancel"])

    def test_gitlab_skips_unstable_and_non_ipa_releases(self):
        asset = "https://gitlab.com/team/mobile/sample/-/uploads/abc/Sample.ipa"
        client = gitlab_client([{"url": asset}])
        replies = client.answers[GL_RELEASE + "?per_page=12"].doc
        stable = replies[0]
        replies[:0] = [
            {**stable, "tag_name": "v1.3.0-rc1"},
            {**stable, "tag_name": "v1.2.9", "upcoming_release": True},
            {**stable, "tag_name": "v1.2.8", "assets": {}},
            None,
        ]
        repo = git.repository("https://gitlab.com/team/mobile/sample")
        self.assertEqual(git.release(client, repo)["apps"][0]["versions"][0]["version"], "v1.2.0")

    def test_added_ipa_record_keeps_verified_source_metadata(self):
        from types import SimpleNamespace
        from baristore import icons
        c = object.__new__(app.App)
        info = SimpleNamespace(id="org.test.reader", name="Reader", version="1.2")
        c.git_receipt_for_path = Mock(return_value={"key": "git:reader", "version": "v1.2",
                                                   "source_url": REPO.url, "date": "2026-12-28",
                                                   "url": "https://github.com/example/reader.ipa",
                                                   "sha256": "ab" * 32})
        with patch.object(icons, "ipa_icon_url", return_value=""):
            entry = c.received_ipa_entry("/fixture.ipa", info, "https://example.org/input.ipa")
            self.assertEqual((entry.original_id, entry.store_key, entry.origin, entry.version),
                             (info.id, "git:reader", REPO.url, "v1.2"))
            self.assertEqual(entry.git_sha256, "ab" * 32)
            self.assertEqual(entry.source_url, c.git_receipt_for_path.return_value["url"])
            c.git_receipt_for_path.return_value = {}
            plain = c.received_ipa_entry("/fixture.ipa", info, "https://example.org/input.ipa")
            self.assertEqual((plain.version, plain.source_url, plain.store_key, plain.git_sha256),
                             ("1.2", "https://example.org/input.ipa", "", ""))

    def test_altstore_guest_update_uses_existing_offer_without_git_receipt(self):
        entry = {"key": "org.test.reader", "bundle_id": "org.test.reader", "name": "Reader",
                 "versions": [{"version": "1.2.0", "offer": "alt-offer", "channel": "stable"}]}
        guest = {"bundle_id": "org.test.reader", "version": "1.0.0"}
        legacy = {"bundle_id": "org.test.reader", "folder": "Legacy.app"}
        with patch.object(lcapps, "_handoffs", return_value={}):
            self.assertEqual(lcapps.matched_git_keys("com.kdt.livecontainer", [legacy], {}), {})
        update = lcapps.with_updates({"apps": [guest]}, [entry])["apps"][0]["update"]
        self.assertEqual(update, {"key": entry["key"], "version": 0, "to": "1.2.0", "offer": "alt-offer"})

    def test_receipt_tracks_the_exact_variant_and_rejects_a_different_bundle(self):
        old = github_asset("v2.0.2")
        latest = github_asset("v2.1.0")
        new_doc = git.release(github_client("v2.1.0", [latest]), REPO)
        key = git.file_key(git.direct_ipa(old["browser_download_url"]))
        self.assertEqual(key, new_doc["apps"][0]["key"])
        e = install.Installed(original_id="org.test.emulator", ipa_id="org.test.emulator", bundle_id="org.test.signed",
                              name="Test", version="2.0.2", store_key=key, origin=REPO.url)
        c = object.__new__(app.App)
        c.lock, c.i, c.indexed = RLock(), {"catalog": new_doc["apps"], "sources": []}, None
        with patch.object(install, "installed", return_value=[e]):
            self.assertEqual(c.updates([e])[0]["to"], "v2.1.0")
            with self.assertRaisesRegex(app.TaskError, "IPA is another app"):
                c.match_git_app(key, "org.somebody.else")

    def test_automatic_livecontainer_update_for_both_git_providers(self):
        for provider in ("GitHub", "GitLab"):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as home, \
                    patch.dict(os.environ, {"BARISTORE_HOME": home}):
                host = provider.lower() + ".com"
                repo = git.repository("https://" + host + "/team/reader")
                key, other_key = git.app_key(repo, "Reader.{version}.ipa"), git.app_key(repo, "another")
                version = {"version": "v2.1.0", "source_url": repo.url, "git": provider, "channel": ""}
                other = {**version, "version": "v3.0"}
                catalog = [{"key": k, "bundle_id": "", "versions": [v]} for k, v in ((key, version), (other_key, other))]
                target = {"folder": "Reader.app", "name": "Reader", "bundle_id": "com.example.reader", "version": "2.0.2"}
                data = {"lc": "com.kdt.livecontainer", "apps": [target]}
                args = (key, 0, store.offer_id(key, version), target["folder"], target["bundle_id"])
                c = object.__new__(app.App)
                c.lock, c.i = RLock(), {"catalog": catalog}
                c.step, c.load_lc_apps, c.lc_send = Mock(), Mock(return_value=data), Mock(return_value="sent")

                def fixture(identifier, number="2.1.0", platform="iPhoneOS"):
                    path = os.path.join(home, "fixture.ipa")
                    with zipfile.ZipFile(path, "w") as z:
                        z.writestr("Payload/Reader.app/Info.plist", plistlib.dumps({
                            "CFBundleIdentifier": identifier, "CFBundleExecutable": "Reader",
                            "CFBundleDisplayName": "Reader", "CFBundleShortVersionString": number,
                            "CFBundleSupportedPlatforms": [platform],
                        }))
                        z.writestr("Payload/Reader.app/Reader", b"test fixture")
                    return path

                self.assertIsNone(lcapps.with_updates(data, catalog)["apps"][0]["update"])
                receipt = {"bundleIdentifier": target["bundle_id"], "installedVersion": target["version"],
                           "selection": {"repository": repo.url, "asset": "Reader.v2.0.2.ipa", "tag": "v2.0.2"}}
                self.assertEqual(lcapps.matched_git_keys(data["lc"], data["apps"], {"fixture": receipt}),
                                 {target["folder"]: key})
                self.assertEqual(lcapps.matched_git_keys(data["lc"], data["apps"],
                                 {"fixture": {**receipt, "installedVersion": "2.0.1"}}), {})
                from baristore.sign import bundle
                c.fetch = Mock(return_value=fixture(target["bundle_id"]))
                lcapps.remember_git_handoff(data["lc"], bundle.peek(fixture(target["bundle_id"], "2.0.2")), key)
                lcapps.remember_git_handoff(data["lc"], bundle.peek(fixture(target["bundle_id"])), other_key)
                # A transfer followed by a manual install with the same ID/version is
                # indistinguishable on stock LiveContainer. Neither variant is remembered as installed.
                data["git_keys"] = lcapps.matched_git_keys(data["lc"], data["apps"], {})
                data["git_hints"] = lcapps.suggested_git_keys(data["lc"], data["apps"])
                self.assertEqual(data["git_keys"], {})
                self.assertEqual(data["git_hints"], {target["folder"]: key})
                c.lc_git_send = Mock(return_value="sent")
                update = lcapps.with_updates(data, catalog)["apps"][0]["update"]
                self.assertTrue(update["variant_unverified"])
                self.assertEqual({v["key"] for v in update["choices"]}, {key, other_key})
                chosen = next(v for v in update["choices"] if v["key"] == key)
                self.assertEqual((chosen["to"], chosen["offer"]), ("v2.1.0", args[2]))
                self.assertEqual(lcapps.suggested_git_keys("com.kdt.livecontainer2", data["apps"]), {})
                # The LiveContainer install receipt, when there is one, wins over a conflicting handoff.
                self.assertEqual(lcapps.matched_git_keys(data["lc"], data["apps"], {"fixture": receipt}),
                                 {target["folder"]: key})

                c.fetch.return_value = fixture("com.example.other")
                with self.assertRaisesRegex(app.TaskError, "another app"):
                    c.lc_git_update(*args)
                c.fetch.return_value = fixture(target["bundle_id"], "2.0.2")
                with self.assertRaisesRegex(app.TaskError, "no longer offered"):
                    c.lc_git_update(*args)
                c.fetch.return_value = fixture(target["bundle_id"])
                c.load_lc_apps.side_effect = [data, {**data, "lc": "com.kdt.livecontainer2"}]
                with self.assertRaisesRegex(app.TaskError, "no longer offered"):
                    c.lc_git_update(*args)
                c.lc_git_send.assert_not_called()
                c.load_lc_apps.side_effect = None
                duplicate = {**target, "folder": "Second.app"}
                c.load_lc_apps.return_value = {**data, "apps": [target, duplicate]}
                self.assertIsNone(lcapps.with_updates(c.load_lc_apps.return_value, catalog)["apps"][0]["update"])
                with self.assertRaisesRegex(app.TaskError, "single matching copy"):
                    c.lc_git_update(*args)
                c.load_lc_apps.return_value = data
                self.assertEqual(c.lc_git_update(*args), "sent")
                c.lc_git_send.assert_called_once_with(c.fetch.return_value, key, host=data["lc"])
                target["version"] = "2.1.0"
                self.assertIsNone(lcapps.with_updates(data, catalog[:1])["apps"][0]["update"])

    def test_stock_handoff_keeps_explicit_choice_even_for_one_variant(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"BARISTORE_HOME": home}):
            host = "com.kdt.livecontainer"
            guest = {"bundle_id": "org.test.guest", "version": "1.0", "folder": "Guest.app"}
            key = "git:example"
            version = {"git": "GitHub", "channel": "", "version": "2.0",
                       "source_url": "https://github.com/example/guest", "asset_name": "Guest.ipa"}
            candidate = {"bundle_id": "", "key": key, "versions": [version]}
            from types import SimpleNamespace
            # The verified IPA was a newer version; the guest was later installed manually.
            lcapps.remember_git_handoff(host, SimpleNamespace(id=guest["bundle_id"], version="2.0"), key)
            d = lcapps.save(host, [guest])
            self.assertEqual(d["git_keys"], {})
            self.assertTrue(d["git_receipts_only"])
            update = lcapps.with_updates(d, [candidate])["apps"][0]["update"]
            self.assertTrue(update["variant_unverified"])
            self.assertEqual([v["key"] for v in update["choices"]], [key])

    def test_git_chooser_is_not_hidden_by_receipt_or_altstore_source(self):
        guest = {"bundle_id": "org.test.guest", "version": "1.0", "folder": "Guest.app"}
        base = {"git": "GitHub", "channel": "", "version": "2.0",
                "source_url": "https://github.com/example/guest", "source": "Example Git"}
        offers = [
            {"key": "git:phone", "versions": [{**base, "asset_name": "Phone.ipa"}]},
            {"key": "git:watch", "versions": [{**base, "asset_name": "WithWatch.ipa"}]},
            {"key": "alt:guest", "bundle_id": guest["bundle_id"], "name": "Guest",
             "versions": [{"version": "2.0", "offer": "alt-offer", "source": "Example AltStore"}]},
        ]
        for field in ("git_hints", "git_keys"):
            with self.subTest(field=field):
                d = {"apps": [guest], field: {guest["folder"]: "git:phone"}}
                u = lcapps.with_updates(d, offers)["apps"][0]["update"]
                self.assertTrue(u["git_variant_picker"])
                self.assertEqual([v["name"] for v in u["choices"]], ["Phone.ipa", "WithWatch.ipa", "Guest"])
                choice = u["choices"][1]
                self.assertTrue(lcapps.git_offer(d, offers, guest["folder"], choice["key"], 0, choice["offer"]))
                self.assertFalse(lcapps.git_offer(d, offers, guest["folder"], choice["key"], 0, "stale"))
        u = lcapps.with_updates({"apps": [guest]}, offers)["apps"][0]["update"]
        self.assertEqual(u, {"key": "alt:guest", "version": 0, "to": "2.0", "offer": "alt-offer"})

    def test_import_drops_legacy_unproven_cached_git_keys(self):
        with patch.object(lcapps, "open", unittest.mock.mock_open(read_data=(
                '{"lc":"com.kdt.livecontainer","apps":[{"bundle_id":"org.test.guest","folder":"Guest.app"}],'
                '"git_keys":{"Guest.app":"git:not-a-receipt"}}'))):
            self.assertEqual(lcapps.git_key(lcapps.saved(), {"folder": "Guest.app"}), "")

    def test_handoff_finishes_without_a_visibility_beacon(self):
        for finished_on_open in (True, False):
            with self.subTest(finished_on_open=finished_on_open):
                c = object.__new__(app.App)
                c.open_app = Mock(return_value=False)
                c.step, c.progress, c.cancelled = Mock(), Mock(), Event()
                path, key, host = "/test/Reader.ipa", "git:reader", "com.kdt.livecontainer"
                share = Mock(size=100)
                share.url.return_value = "http://127.0.0.1:12345/share/one-time/Reader.ipa"
                share.done.side_effect = [True] if finished_on_open else [False, False, True]
                share.sent.side_effect = [0, 50]
                with patch.object(web, "Share", return_value=share), \
                        patch.object(app.bundle, "peek", return_value=Mock()) as peek, \
                        patch.object(lcapps, "remember_git_handoff") as receipt, \
                        patch.object(app.time, "sleep"):
                    peek.return_value.name = "Reader"
                    self.assertEqual(c.lc_git_send(path, key, host),
                                     "LiveContainer received Reader and installs it now.")
                    receipt.assert_called_once_with(host, peek.return_value, key)
                c.open_app.assert_called_once()
                self.assertTrue(c.open_app.call_args.args[0].startswith("livecontainer://install?url="))
                self.assertEqual(c.progress.called, not finished_on_open)
                share.close.assert_called_once_with()

    def test_handoff_still_reports_unopened_and_stalled_transfers(self):
        c = object.__new__(app.App)
        c.open_app = Mock(return_value=False)
        c.step, c.progress, c.cancelled = Mock(), Mock(), Event()
        share = Mock(size=100)
        share.done.return_value = False
        share.sent.return_value = 0
        share.url.return_value = "http://127.0.0.1:12345/share/one-time/Reader.ipa"
        with patch.object(web, "Share", return_value=share), \
                patch.object(app.bundle, "peek", return_value=Mock()) as peek, \
                patch.object(lcapps, "remember_git_handoff") as receipt, \
                patch.object(app.time, "monotonic", side_effect=[0, 13]):
            peek.return_value.name = "Reader"
            with self.assertRaisesRegex(app.TaskError, "LiveContainer did not open"):
                c.lc_git_send("/test/Reader.ipa", "git:reader", "com.kdt.livecontainer")
            receipt.assert_not_called()
        share.close.assert_called_once_with()

        share.sent.return_value = 50
        with patch.object(app.time, "monotonic", side_effect=[0, 1, 62]), patch.object(app.time, "sleep"):
            with self.assertRaisesRegex(app.TaskError, "stopped receiving"):
                c.wait_for_lc_share(share, "Reader", False)

    def test_absent_checksum_requires_an_explicit_continue(self):
        c = object.__new__(app.App)
        c.ask = lambda *_: "Cancel"
        with self.assertRaises(app.Cancelled):
            c.check_git_digest({"git": "GitLab", "sha256": ""})
        c.ask = lambda *_: "Continue"
        c.check_git_digest({"git": "GitLab", "sha256": ""})
        with self.assertRaisesRegex(app.TaskError, "invalid SHA-256"):
            c.check_git_digest({"git": "GitHub", "sha256": "invalid"})


if __name__ == "__main__":
    unittest.main()
