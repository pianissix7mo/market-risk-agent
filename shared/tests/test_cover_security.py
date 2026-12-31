"""Offline security tests for public cover ingestion and ephemeral Git auth."""
import base64
import io
import os
from pathlib import Path
import socket
import subprocess
import textwrap
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from shared import cover_fetch


def bitmap(fmt="PNG", size=(400, 600)):
    out = io.BytesIO()
    Image.new("RGB", size, color=(50, 100, 150)).save(out, format=fmt)
    return out.getvalue()


def response(status=200, raw=None, headers=None, chunks=None):
    data = bitmap() if raw is None else raw
    result = Mock(status=status, headers={"Content-Type": "image/png", "Content-Length": str(len(data))}
                  if headers is None else headers)
    result.stream.return_value = iter(chunks if chunks is not None else [data])
    return result


class CoverTests(unittest.TestCase):
    def test_actual_bitmap_from_existing_source_fixtures_and_verified_tls(self):
        for url, family in (
            ("https://s4.anilist.co/cover.png", "anime"),
            ("https://is1-ssl.mzstatic.com/image/thumb/Publication/600x600bb.jpg", "apple"),
            ("https://covers.openlibrary.org/b/id/6512301-L.jpg?default=false", "open_library"),
        ):
            with self.subTest(family=family):
                resp = response()
                pool = Mock()
                pool.request.return_value = resp
                with patch.object(cover_fetch, "_public_addresses", return_value=["8.8.8.8"]), patch.object(
                        cover_fetch.urllib3, "HTTPSConnectionPool", return_value=pool) as conn:
                    with cover_fetch.fetch_cover_bitmap(url, family) as image:
                        self.assertEqual(image.size, (400, 600))
                self.assertEqual(conn.call_args.args[0], "8.8.8.8")
                host = cover_fetch.urlsplit(url).hostname
                self.assertEqual(conn.call_args.kwargs["server_hostname"], host)
                self.assertEqual(conn.call_args.kwargs["assert_hostname"], host)
                headers = pool.request.call_args.kwargs["headers"]
                self.assertEqual(headers["Host"], host)
                self.assertNotIn("Authorization", headers)
                self.assertNotIn("Cookie", headers)
                self.assertFalse(pool.request.call_args.kwargs["redirect"])
                self.assertFalse(pool.request.call_args.kwargs["preload_content"])
                resp.close.assert_called_once()
                pool.close.assert_called_once()

    def test_official_archive_redirect_and_unapproved_redirect_blocked(self):
        origin = "https://covers.openlibrary.org/b/id/6512301-L.jpg?default=false"
        legitimate = "https://ia800000.us.archive.org/BookReader/cover.png"
        first = Mock()
        second = Mock()
        first.request.return_value = response(302, headers={"Location": legitimate})
        second.request.return_value = response()
        with patch.object(cover_fetch, "_public_addresses", return_value=["8.8.8.8"]) as resolve, patch.object(
                cover_fetch.urllib3, "HTTPSConnectionPool", side_effect=[first, second]) as conn:
            with cover_fetch.fetch_cover_bitmap(origin, "open_library") as img:
                self.assertEqual(img.size, (400, 600))
        self.assertEqual([c.args[0] for c in resolve.call_args_list], ["covers.openlibrary.org", "ia800000.us.archive.org"])
        self.assertEqual(conn.call_count, 2)
        for bad in ("https://unapproved.example.test/test.png", "http://covers.openlibrary.org/cover.png",
                    "https://covers.openlibrary.org.unapproved.example.test/cover.png", "file:///demo/cover.png"):
            pool = Mock()
            pool.request.return_value = response(302, headers={"Location": bad})
            with patch.object(cover_fetch, "_public_addresses", return_value=["8.8.8.8"]), patch.object(
                    cover_fetch.urllib3, "HTTPSConnectionPool", return_value=pool) as conn:
                with self.subTest(bad=bad), self.assertRaisesRegex(cover_fetch.CoverError, "redirect"):
                    cover_fetch.fetch_cover_bitmap(origin, "open_library")
                conn.assert_called_once()
                self.assertEqual(pool.request.call_count, 1)

    def test_no_untrusted_initial_host_or_nonpublic_resolution(self):
        for invalid in ("file:///fixture.svg", "data:image/svg+xml;base64,PHN2Zz4=",
                        "http://s4.anilist.co/cover.png", "https://unapproved.example.test/cover.png",
                        "https://s4.anilist.co:8443/cover.png"):
            with patch.object(cover_fetch, "_public_addresses") as dns, patch.object(cover_fetch.urllib3, "HTTPSConnectionPool") as pool:
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    cover_fetch.fetch_cover_bitmap(invalid, "anime")
                dns.assert_not_called()
                pool.assert_not_called()
        # A trusted hostname is not sufficient when its DNS answer is private.
        dns_fixture = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.1", 443))]
        with patch.object(cover_fetch.socket, "getaddrinfo", return_value=dns_fixture), patch.object(
                cover_fetch.urllib3, "HTTPSConnectionPool") as pool:
            with self.assertRaisesRegex(cover_fetch.CoverError, "non-public"):
                cover_fetch.fetch_cover_bitmap("https://s4.anilist.co/cover.png", "anime")
            pool.assert_not_called()

    def test_transient_dns_retried_but_private_dns_is_not(self):
        pool = Mock()
        pool.request.return_value = response()
        with patch.object(cover_fetch, "_public_addresses", side_effect=[
                cover_fetch.CoverNetworkError("cover DNS unavailable"), ["8.8.8.8"]]) as dns, patch.object(
                cover_fetch.urllib3, "HTTPSConnectionPool", return_value=pool), patch.object(cover_fetch.time, "sleep"):
            with cover_fetch.fetch_cover_bitmap("https://s4.anilist.co/cover.png", "anime", max_attempts=2) as im:
                self.assertEqual(im.size, (400, 600))
        self.assertEqual(dns.call_count, 2)
        private = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.1", 443))]
        with patch.object(cover_fetch.socket, "getaddrinfo", return_value=private) as dns, patch.object(
                cover_fetch.urllib3, "HTTPSConnectionPool") as pool:
            with self.assertRaisesRegex(cover_fetch.CoverError, "non-public"):
                cover_fetch.fetch_cover_bitmap("https://s4.anilist.co/cover.png", "anime", max_attempts=3)
            pool.assert_not_called()
        self.assertEqual(dns.call_count, 1)

    def test_mime_actual_bitmap_and_stream_byte_cap(self):
        for resp, reason in (
            (response(headers={"Content-Type":"image/svg+xml"}), "MIME"),
            (response(headers={"Content-Type":"image/jpeg"}), "mismatch"),
            (response(raw=b"not a bitmap"), "Invalid cover image"),
            (response(headers={"Content-Type":"image/png", "Content-Length":str(cover_fetch.MAX_COVER_BYTES+1)}), "oversized"),
        ):
            pool = Mock()
            pool.request.return_value = resp
            with patch.object(cover_fetch, "_public_addresses", return_value=["8.8.8.8"]), patch.object(
                    cover_fetch.urllib3, "HTTPSConnectionPool", return_value=pool):
                with self.subTest(reason=reason), self.assertRaisesRegex(cover_fetch.CoverError, reason):
                    cover_fetch.fetch_cover_bitmap("https://s4.anilist.co/cover.png", "anime")
            resp.close.assert_called_once()
        pool = Mock()
        pool.request.return_value = response(headers={"Content-Type":"image/png"}, chunks=[b"x"*20,b"y"*20])
        with patch.object(cover_fetch,"MAX_COVER_BYTES",32), patch.object(cover_fetch,"_public_addresses",
                return_value=["8.8.8.8"]), patch.object(cover_fetch.urllib3,"HTTPSConnectionPool",return_value=pool):
            with self.assertRaisesRegex(cover_fetch.CoverError,"oversized"):
                cover_fetch.fetch_cover_bitmap("https://s4.anilist.co/cover.png","anime")
        with patch.object(cover_fetch,"MAX_COVER_PIXELS",100):
            with self.assertRaisesRegex(cover_fetch.CoverError,"pixel limit"):
                cover_fetch.decode_bitmap(bitmap())


class GitCredentialTests(unittest.TestCase):
    def test_all_production_checkouts_remove_persistent_credentials(self):
        root = Path(__file__).resolve().parents[2] / ".github" / "workflows"
        for name in ("daily-risk", "daily-risk-morning-recovery", "ai-ranking", "tech-pol-odds", "anime-atlas",
                     "space-archive", "world-anomalies", "global-cities", "daily-book", "health-planet"):
            blocks = (root/(name+".yml")).read_text().split("uses: actions/checkout@v4")[1:]
            self.assertTrue(blocks, name)
            for block in blocks:
                # Checkout is followed by the next step, not a token-bearing render step.
                self.assertIn("persist-credentials: false", block.split("\n      - ",1)[0], name)

    def test_stock_latest_media_push_exact_shell_with_mock_git(self):
        path = Path(__file__).resolve().parents[2] / ".github/workflows/daily-risk.yml"
        source = path.read_text().split("- name: Publish latest media to latest-media branch",1)[1]
        start = source.index("          latest_media_token=")
        end = source.index("          media_tmp=",start)
        setup = textwrap.dedent(source[start:end])
        start = source.index("          server_url=")
        end = source.index("          unset auth_header",start) + len("          unset auth_header")
        push = textwrap.dedent(source[start:end])
        fake_git = r'''
git() {
  if [ "$*" = "remote get-url --push origin" ]; then
    test -z "${GIT_CONFIG_COUNT:-}" && test -z "${LATEST_MEDIA_PUSH_TOKEN:-}" || exit 32
    printf '%s\n' "$FIXTURE_ORIGIN"
    return
  fi
  test "$*" = "push --force origin HEAD:latest-media" || exit 33
  test "$GIT_CONFIG_COUNT" = 1 || exit 34
  test "$GIT_CONFIG_KEY_0" = "http.https://github.com/.extraheader" || exit 35
  test "$GIT_CONFIG_VALUE_0" = "AUTHORIZATION: basic $EXPECTED_HEADER" || exit 36
  test -z "${LATEST_MEDIA_PUSH_TOKEN:-}" || exit 37
  echo 'fixture pushed'
}
'''
        # Only a synthetic token is supplied; the function never invokes git.
        env = {"PATH": os.environ["PATH"],"LATEST_MEDIA_PUSH_TOKEN":"fixture-github-token",
               "GITHUB_SERVER_URL":"https://github.com","GITHUB_REPOSITORY":"example/repo",
               "FIXTURE_ORIGIN":"https://github.com/example/repo.git",
               "EXPECTED_HEADER":base64.b64encode(b"x-access-token:fixture-github-token").decode()}
        script = "set -euo pipefail\n" + fake_git + setup + "\n" + push + "\ntest -z \"${GIT_CONFIG_COUNT:-}\"\n"
        good = subprocess.run(["bash","-c",script],env=env,capture_output=True,text=True)
        self.assertEqual(good.returncode,0,good.stdout+good.stderr)
        self.assertEqual(good.stdout.strip(),"fixture pushed")
        self.assertNotIn(env["LATEST_MEDIA_PUSH_TOKEN"],good.stdout+good.stderr)
        wrong = subprocess.run(["bash","-c",script],env={**env,"FIXTURE_ORIGIN":"https://unapproved.example.test/repo.git"},capture_output=True,text=True)
        self.assertNotEqual(wrong.returncode,0)
        self.assertNotIn("fixture pushed",wrong.stdout)
        self.assertIn("Unexpected latest-media push destination",wrong.stdout)


if __name__ == "__main__":
    unittest.main()
