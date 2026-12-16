import sys
import unittest
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import call, patch

from requests.exceptions import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wikipedia_client import fetch_wikipedia_html, wikipedia_session


class WikipediaClientTests(unittest.TestCase):
    def setUp(self):
        self.responses = deque()
        self.user_agents = []
        responses = self.responses
        user_agents = self.user_agents

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                status, headers = responses.popleft()
                user_agents.append(self.headers.get("User-Agent"))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(b"<p>Wikipedia article</p>")

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}/wiki/Test"

        self.session = wikipedia_session()
        self.addCleanup(self.session.close)
        self.session.trust_env = False
        self.session.mount("http://", self.session.get_adapter("https://"))

    @patch("wikipedia_client.time.sleep")
    def test_retries_429_after_the_requested_delay(self, sleep):
        self.responses.extend([(429, {"Retry-After": "13"}), (200, {})])

        self.assertEqual(
            fetch_wikipedia_html(self.session, self.url), "<p>Wikipedia article</p>"
        )
        self.assertEqual(sleep.call_args_list, [call(1), call(13)])
        self.assertEqual(len(self.user_agents), 2)
        for user_agent in self.user_agents:
            self.assertTrue(user_agent.startswith("ISSiRT-Bot/"))
            self.assertIn("https://github.com/bfeist/ISS-in-real-time", user_agent)

    @patch("wikipedia_client.time.sleep")
    def test_persistent_429_raises_even_for_optional_mission_page(self, sleep):
        self.responses.extend([(429, {})] * 4)

        with self.assertRaises(HTTPError) as error:
            fetch_wikipedia_html(self.session, self.url, missing_ok=True)

        self.assertEqual(error.exception.response.status_code, 429)
        self.assertEqual(len(self.user_agents), 4)
        self.assertEqual(sleep.call_args_list, [call(1), call(10), call(20)])

    @patch("wikipedia_client.time.sleep")
    def test_only_optional_page_can_be_missing(self, _sleep):
        self.responses.extend([(404, {}), (404, {})])

        self.assertIsNone(fetch_wikipedia_html(self.session, self.url, missing_ok=True))
        with self.assertRaises(HTTPError) as error:
            fetch_wikipedia_html(self.session, self.url)
        self.assertEqual(error.exception.response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
