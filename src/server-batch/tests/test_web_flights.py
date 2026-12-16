import io
import json
import os
import runpy
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

BATCH_DIR = Path(__file__).resolve().parents[1]
FLIGHTS_DIR = BATCH_DIR / "3_flights"


class WebFlightsTests(unittest.TestCase):
    def test_docked_labels_and_launch_date_fallback(self):
        flights_html = """
        <div class="mw-heading"><h2>Completed</h2></div>
        <table class="wikitable">
          <tr><th>Number</th></tr>
          <tr><td>1</td><td>1A</td>
            <td><b><a href="/wiki/Flight_1">Flight 1</a></b>
                <br>Launch: 27 November 2025<br>Timed docked: ~241 days</td>
            <td></td><td></td><td></td></tr>
          <tr><td>2</td><td>2A</td>
            <td><b><a href="/wiki/Flight_2">Flight 2</a></b>
                <br>Launch: 13 February 2026<br>Timed docked: ~235 days</td>
            <td></td><td></td><td></td></tr>
          <tr><td>3</td><td>3A</td>
            <td><b><a href="/wiki/Flight_3">Flight 3</a></b>
                <br>Launch: 14 February 2026<br>Time docked: 30 days</td>
            <td></td><td></td><td></td></tr>
        </table>
        """
        mission_html = """
        <table class="infobox">
          <tr><th>Launch date</th><td>14 February 2026, 12:30 UTC</td></tr>
        </table>
        """
        stdout = io.StringIO()
        with (
            TemporaryDirectory() as output_dir,
            patch.dict(os.environ, {"WEB_ASSETS_FOLDER": output_dir}),
            patch.object(sys, "path", [str(FLIGHTS_DIR), str(BATCH_DIR), *sys.path]),
            patch(
                "wikipedia_client.fetch_wikipedia_html",
                side_effect=[flights_html, None, "<p>No infobox</p>", mission_html],
            ),
            redirect_stdout(stdout),
        ):
            runpy.run_path(str(FLIGHTS_DIR / "5a_web_flights.py"), run_name="__main__")
            flights = json.loads(
                (Path(output_dir) / "flights.json").read_text(encoding="utf-8")
            )

        self.assertNotIn("Error parsing date", stdout.getvalue())
        self.assertEqual(
            [(flight["launch_date"], flight["time_docked"]) for flight in flights],
            [
                ("2025-11-27", "241 days"),
                ("2026-02-13", "235 days"),
                ("2026-02-14T12:30:00Z", "30 days"),
            ],
        )

    def test_incremental_reuses_crew_and_fetches_only_edited_and_new_pages(self):
        listing = '<div class="mw-heading"><h2>Completed</h2></div><table class="wikitable"><tr></tr>'
        for n in range(1, 4):
            listing += f"""<tr><td>{n}</td><td></td>
              <td><b><a href="/wiki/Flight_{n}">Flight {n}</a></b>
              <br>Launch: 14 February 2026<br>Time docked: 30 days</td>
              <td></td><td></td><td>Updated note</td></tr>"""
        listing += "</table>"
        article = """<table class="infobox">
            <tr><th>Spacecraft</th><td>New craft</td></tr></table>"""
        old = [
            dict(
                mission_name_url=f"https://en.wikipedia.org/wiki/Flight_{n}",
                spacecraft_details={"spacecraft": "Old craft"},
                spacecraft_name="Old craft",
                crew_launching=[{"name": "A"}],
                launch_date="2026-02-14T12:00:00Z",
            )
            for n in (1, 2)
        ]
        with (
            TemporaryDirectory() as folder,
            patch.dict(os.environ, {"WEB_ASSETS_FOLDER": folder}),
            patch.object(sys, "path", [str(FLIGHTS_DIR), str(BATCH_DIR), *sys.path]),
            patch.object(sys, "argv", ["5a_web_flights.py", "--incremental"]),
            patch("wikipedia_client.wikipedia_session") as session,
            patch(
                "wikipedia_client.fetch_wikipedia_html",
                side_effect=[listing, article, article],
            ) as fetch,
            patch("time.sleep"),
            redirect_stdout(io.StringIO()),
        ):
            output = Path(folder) / "flights.json"
            output.write_text(json.dumps(old))
            session.return_value.get.return_value.json.return_value = {
                "query": {
                    "redirects": [{"from": "Flight 2", "to": "Renamed"}],
                    "pages": [
                        {
                            "title": "Flight 1",
                            "revisions": [{"timestamp": "2000-01-01T00:00:00Z"}],
                        },
                        {
                            "title": "Renamed",
                            "revisions": [{"timestamp": "2100-01-01T00:00:00Z"}],
                        },
                    ],
                }
            }
            runpy.run_path(str(FLIGHTS_DIR / "5a_web_flights.py"))
            flights = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(session.return_value.get.call_count, 1)
            self.assertEqual(
                [c.args[1].split("/")[-1] for c in fetch.call_args_list[1:]],
                ["Flight_2", "Flight_3"],
            )
            by_number = {row["number"]: row for row in flights}
            self.assertEqual(by_number["1"]["crew_launching"], old[0]["crew_launching"])
            self.assertEqual(by_number["1"]["launch_date"], old[0]["launch_date"])
            self.assertEqual(by_number["1"]["notes"], "Updated note")
            self.assertEqual(by_number["2"]["spacecraft_name"], "New craft")

    def test_supply_batches_and_preserves_output_on_api_error(self):
        listing = '<table class="wikitable sticky-header"><tr></tr>'
        old = []
        pages = []
        for n in range(51):
            listing += f"""<tr><td>{n}</td><td><a href="/wiki/Cargo_{n}">Cargo</a></td>
                <td></td><td></td><td></td><td></td><td></td><td></td>
                <td>14 February 2026</td></tr>"""
            old.append(
                dict(
                    spacecraft_link=f"/wiki/Cargo_{n}",
                    docking_port="Port",
                    spacecraft_details={"spacecraft": "Cargo"},
                )
            )
            pages.append(
                {
                    "title": f"Cargo {n}",
                    "revisions": [{"timestamp": "2000-01-01T00:00:00Z"}],
                }
            )
        listing += "</table>"
        with (
            TemporaryDirectory() as folder,
            patch.dict(os.environ, {"WEB_ASSETS_FOLDER": folder}),
            patch.object(sys, "path", [str(FLIGHTS_DIR), str(BATCH_DIR), *sys.path]),
            patch.object(sys, "argv", ["5c_web_flights_supply.py", "--incremental"]),
            patch("wikipedia_client.wikipedia_session") as session,
            patch(
                "wikipedia_client.fetch_wikipedia_html", return_value=listing
            ) as fetch,
            patch("time.sleep"),
            redirect_stdout(io.StringIO()),
        ):
            output = Path(folder) / "flights_supply.json"
            output.write_text(json.dumps(old))
            get = session.return_value.get
            get.return_value.json.return_value = {"query": {"pages": pages}}
            script = str(FLIGHTS_DIR / "5c_web_flights_supply.py")
            runpy.run_path(script)
            fetch.assert_called_once()
            self.assertEqual(
                [
                    len(c.kwargs["params"]["titles"].split("|"))
                    for c in get.call_args_list
                ],
                [50, 1],
            )
            saved = output.read_bytes()
            first = json.loads(saved)[0]
            self.assertEqual(first["docking_port"], "Port")
            self.assertTrue(first["undocking_date"].startswith("2026-02-14"))
            get.return_value.json.return_value = {"error": {"code": "ratelimited"}}
            with self.assertRaises(RuntimeError):
                runpy.run_path(script)
            self.assertEqual(output.read_bytes(), saved)
            self.assertEqual(fetch.call_count, 2)
