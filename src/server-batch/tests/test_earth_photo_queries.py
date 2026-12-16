import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests


@pytest.fixture
def photos(monkeypatch, tmp_path):
    monkeypatch.setenv("WEB_ASSETS_FOLDER", str(tmp_path) + "/")
    script = Path(__file__).resolve().parents[1] / "4_photos" / "9_web_earth_photography.py"
    spec = importlib.util.spec_from_file_location("earth_photos", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


QUERY = {"query": "nadir|pdate|eq|20260922", "return_fields": "nadir|frame", "description": "Nadir"}


def response(data):
    result = Mock(status_code=200)
    result.json.return_value = data
    return result


@pytest.mark.parametrize("empty", [[], {"result": "SQL found no records that match the specified criteria"}])
def test_valid_empty_result(photos, monkeypatch, empty):
    monkeypatch.setattr(requests, "get", Mock(return_value=response(empty)))
    assert photos.fetch_single_api_query(QUERY) == []


def test_transient_failure_then_records(photos, monkeypatch):
    records = [{"nadir.frame": "123"}]
    get = Mock(side_effect=[requests.Timeout(), response(records)])
    monkeypatch.setattr(requests, "get", get)
    assert photos.fetch_single_api_query(QUERY) == records
    assert get.call_count == 2


def test_failed_query_aborts_day_without_logging_api_key(photos, monkeypatch):
    def get(url, *, params, timeout):
        if "mlcoord|lat" in params["return"]:
            raise requests.Timeout("key=private-test-value")
        return response([])

    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(RuntimeError, match="20260922: Timeout") as exc:
        photos.fetch_all_api_data_parallel("20260922")
    assert "private-test-value" not in str(exc.value)


def test_unexpected_response_is_not_an_empty_day(photos, monkeypatch):
    monkeypatch.setattr(requests, "get", Mock(return_value=response({"result": "invalid query"})))
    with pytest.raises(RuntimeError, match="unexpected NASA response"):
        photos.fetch_single_api_query(QUERY)
