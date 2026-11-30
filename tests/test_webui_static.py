"""The WebUI catch-all serves only files that are really part of the build.

The request path reaches the handler already decoded, so "%2f" is a slash, dot segments are
not collapsed and a doubled leading slash makes the path absolute. These tests send such
paths over a real HTTP connection to uvicorn, so nothing on the client side tidies them up.
"""
import http.client
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from control.app import main

SECRET = "top-secret-outside-the-build"
INDEX = "<html>index</html>"
LOGO = "<svg>logo</svg>"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class WebuiFileTests(unittest.TestCase):
    """The containment check on its own, including input that must not raise."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        self.dist = os.path.join(base, "dist")
        os.makedirs(os.path.join(self.dist, "assets"))
        with open(os.path.join(self.dist, "logo.svg"), "w") as handle:
            handle.write(LOGO)
        self.secret = os.path.join(base, "secret.txt")
        with open(self.secret, "w") as handle:
            handle.write(SECRET)
        os.symlink(self.secret, os.path.join(self.dist, "link"))
        os.symlink(base, os.path.join(self.dist, "dirlink"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_file_in_the_build_is_found(self):
        self.assertEqual(main._webui_file(self.dist, "logo.svg"),
                         os.path.realpath(os.path.join(self.dist, "logo.svg")))

    def test_nothing_outside_the_build_is_found(self):
        for path in ("../secret.txt", "assets/../../secret.txt", self.secret,
                     "/" + self.secret, "//etc/hosts", "/etc/hosts", "../../../../etc/hosts",
                     "link", "dirlink/secret.txt", "", ".", "assets", "..",
                     "logo.svg\x00", "\x00", "a" * 10000, "\udcff"):
            with self.subTest(path=path):
                self.assertIsNone(main._webui_file(self.dist, path))

    def test_a_sibling_directory_sharing_the_prefix_is_outside(self):
        sibling = self.dist + "-evil"
        os.makedirs(sibling)
        with open(os.path.join(sibling, "x"), "w") as handle:
            handle.write(SECRET)
        self.assertIsNone(main._webui_file(self.dist, "../dist-evil/x"))


class SpaOverHttpTests(unittest.TestCase):
    """The real handler behind a real uvicorn, reached with raw request lines."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = cls.tmp.name
        dist = os.path.join(base, "dist")
        os.makedirs(os.path.join(dist, "assets"))
        with open(os.path.join(dist, "index.html"), "w") as handle:
            handle.write(INDEX)
        with open(os.path.join(dist, "logo.svg"), "w") as handle:
            handle.write(LOGO)
        cls.secret = os.path.join(base, "secret.txt")
        with open(cls.secret, "w") as handle:
            handle.write(SECRET)
        cls.depth = "../" * (len(os.path.realpath(dist).split(os.sep)) + 2)
        cls.patcher = patch.object(main, "WEBUI_DIR", dist)
        cls.patcher.start()

        app = FastAPI()
        app.get("/{full_path:path}")(main.spa)
        cls.port = _free_port()
        cls.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=cls.port,
                                                   log_level="warning", lifespan="off"))
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()
        deadline = time.time() + 10
        while not cls.server.started and time.time() < deadline:
            time.sleep(0.05)
        if not cls.server.started:
            raise RuntimeError("uvicorn did not start")

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(timeout=10)
        cls.patcher.stop()
        cls.tmp.cleanup()

    def get(self, raw_path: str):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            # http.client puts the path on the request line exactly as given.
            conn.request("GET", raw_path)
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode(
                "utf-8", "replace")
        finally:
            conn.close()

    def assert_not_leaked(self, raw_path: str):
        status, _headers, body = self.get(raw_path)
        self.assertNotIn(SECRET, body, raw_path)
        self.assertNotIn("localhost", body, raw_path)  # /etc/hosts
        self.assertLess(status, 500, raw_path)
        return status, body

    def test_encoded_slashes_do_not_climb_out(self):
        encoded = self.depth.replace("/", "%2f")
        secret = self.secret.lstrip("/").replace("/", "%2f")
        self.assert_not_leaked("/" + encoded + secret)
        self.assert_not_leaked("/" + encoded + "etc%2fhosts")
        self.assert_not_leaked("/" + encoded.upper() + "etc%2Fhosts")

    def test_raw_dot_segments_do_not_climb_out(self):
        self.assert_not_leaked("/" + self.depth + self.secret.lstrip("/"))
        self.assert_not_leaked("/" + self.depth + "etc/hosts")

    def test_an_absolute_path_is_not_served(self):
        self.assert_not_leaked("/" + self.secret)
        status, body = self.assert_not_leaked("//etc/hosts")
        self.assertEqual((status, body), (200, INDEX))
        self.assert_not_leaked("/%2fetc%2fhosts")

    def test_odd_input_does_not_fail(self):
        for path in ("/%00", "/logo.svg%00", "/..%2f", "/%ff%fe", "/" + "a" * 5000):
            with self.subTest(path=path):
                self.assert_not_leaked(path)

    def test_a_root_asset_is_served_with_revalidation(self):
        status, headers, body = self.get("/logo.svg")
        self.assertEqual((status, body), (200, LOGO))
        self.assertEqual(headers.get("cache-control"), main.INDEX_CACHE_CONTROL)

    def test_a_client_route_gets_the_page(self):
        status, headers, body = self.get("/settings/lines")
        self.assertEqual((status, body), (200, INDEX))
        self.assertEqual(headers.get("cache-control"), main.INDEX_CACHE_CONTROL)

    def test_unknown_api_paths_stay_json_404s(self):
        for path in ("/api", "/api/no-such-endpoint"):
            with self.subTest(path=path):
                status, headers, _body = self.get(path)
                self.assertEqual(status, 404)
                self.assertIn("application/json", headers.get("content-type", ""))


class SpaIsMountedTests(unittest.TestCase):
    def test_the_app_uses_the_contained_handler(self):
        # If the build exists the catch-all route must be this module's spa().
        routes = [r for r in main.app.routes if getattr(r, "path", "") == "/{full_path:path}"]
        for route in routes:
            self.assertIs(route.endpoint, main.spa)
        self.assertIsInstance(main.spa("api"), JSONResponse)


if __name__ == "__main__":
    unittest.main()
