"""Mocked unit tests for newsdataapi.

These tests use the ``responses`` library to intercept HTTP traffic and
exercise every interesting path in the client without a real network or
API key.
"""

from __future__ import annotations

import csv
import inspect
import sys
import warnings
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import pytest
import requests
import responses

from newsdataapi import (
    NewsDataApiClient,
    NewsdataAPIError,
    NewsdataApiKeyLimitExceededError,
    NewsdataApiLimitExceededError,
    NewsDataApiWebSocket,
    NewsdataAuthError,
    NewsdataException,
    NewsdataNetworkError,
    NewsdataRateLimitError,
    NewsdataServerError,
    NewsdataValidationError,
    NewsdataWebSocketError,
    save_to_csv,
)
from newsdataapi.client import (
    _parse_raw_query,
    _parse_retry_after,
    _redact_url,
    _validate_params,
)

LATEST_URL = "https://newsdata.io/api/1/latest"


# ===========================================================================
# Parameter validation
# ===========================================================================


def test_validate_drops_none_values() -> None:
    out = _validate_params({"q": "foo", "country": None, "size": None})
    assert out == {"q": "foo"}


def test_validate_string_param_accepts_string() -> None:
    assert _validate_params({"q": "hello"}) == {"q": "hello"}


def test_validate_string_param_accepts_list_of_strings() -> None:
    assert _validate_params({"country": ["us", "gb", "in"]}) == {"country": "us,gb,in"}


def test_validate_id_accepts_list() -> None:
    """id is a comma-list filter on the server (in comma_to_list_filter)."""
    assert _validate_params({"id": ["a", "b", "c"]}) == {"id": "a,b,c"}


def test_validate_string_param_rejects_non_string() -> None:
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params({"q": 123})
    assert exc_info.value.param == "q"


def test_validate_string_param_rejects_list_with_non_string_element() -> None:
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params({"country": ["us", 5, "gb"]})
    assert exc_info.value.param == "country"


def test_validate_bool_param_true_to_one() -> None:
    assert _validate_params({"image": True}) == {"image": 1}


def test_validate_bool_param_false_to_zero() -> None:
    assert _validate_params({"image": False}) == {"image": 0}


def test_validate_bool_param_rejects_non_bool() -> None:
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params({"image": "yes"})
    assert exc_info.value.param == "image"


def test_validate_int_param_accepts_int() -> None:
    assert _validate_params({"size": 10}) == {"size": 10}


def test_validate_int_param_rejects_bool() -> None:
    """``bool`` is an ``int`` subclass — must still be rejected for size."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params({"size": True})
    assert exc_info.value.param == "size"


def test_validate_int_param_rejects_str() -> None:
    with pytest.raises(NewsdataValidationError):
        _validate_params({"size": "10"})


def test_validate_size_at_cap_accepted() -> None:
    """size=50 (the paid-plan cap) is accepted."""
    assert _validate_params({"size": 50}) == {"size": 50}


def test_validate_size_above_cap_rejected() -> None:
    """size > 50 is rejected client-side."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params({"size": 51})
    assert exc_info.value.param == "size"


def test_validate_size_well_above_cap_rejected() -> None:
    with pytest.raises(NewsdataValidationError):
        _validate_params({"size": 1000})


def test_validate_size_at_min_accepted() -> None:
    """size=1 (the minimum) is accepted."""
    assert _validate_params({"size": 1}) == {"size": 1}


def test_validate_size_below_min_rejected() -> None:
    """size < 1 is rejected client-side."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params({"size": 0})
    assert exc_info.value.param == "size"


def test_validate_size_negative_rejected() -> None:
    with pytest.raises(NewsdataValidationError):
        _validate_params({"size": -5})


@pytest.mark.parametrize(
    ("params", "first_conflict"),
    [
        # q-variants 3-way mutex
        ({"q": "news", "qInTitle": "bar"}, "q"),
        ({"q": "news", "qInMeta": "bar"}, "q"),
        ({"qInTitle": "foo", "qInMeta": "bar"}, "qInTitle"),
        ({"q": "news", "qInTitle": "bar", "qInMeta": "baz"}, "q"),
        # Include/exclude pairs
        ({"country": "us", "excludecountry": "gb"}, "country"),
        ({"category": "business", "excludecategory": "sports"}, "category"),
        ({"language": "en", "excludelanguage": "fr"}, "language"),
        # Domain 4-way mutex (any two of
        # domain/domainurl/excludedomain/excludedomainurl)
        ({"domain": "cnn.com", "domainurl": "https://bbc.com"}, "domain"),
        ({"domain": "cnn.com", "excludedomain": "fox.com"}, "domain"),
        (
            {"domainurl": "https://bbc.com", "excludedomain": "fox.com"},
            "domainurl",
        ),
        ({"domain": "cnn.com", "excludedomainurl": "fox.com"}, "domain"),
        (
            {"domainurl": "https://bbc.com", "excludedomainurl": "fox.com"},
            "domainurl",
        ),
        (
            {"excludedomain": "cnn.com", "excludedomainurl": "fox.com"},
            "excludedomain",
        ),
        (
            {
                "domain": "cnn.com",
                "domainurl": "https://bbc.com",
                "excludedomain": "fox.com",
            },
            "domain",
        ),
    ],
)
def test_validate_mutex_groups_raise(
    params: dict[str, str],
    first_conflict: str,
) -> None:
    """Server-rejected mutex combinations are caught client-side."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params(params)
    assert "mutually exclusive" in str(exc_info.value)
    assert exc_info.value.param == first_conflict


def test_validate_no_mutex_when_one_per_group_set() -> None:
    """One member from each mutex group plus other params is fine."""
    out = _validate_params(
        {
            "q": "news",
            "country": "us",
            "category": "business",
            "language": "en",
            "domain": "cnn.com",
            "tag": "tech",
        }
    )
    assert out == {
        "q": "news",
        "country": "us",
        "category": "business",
        "language": "en",
        "domain": "cnn.com",
        "tag": "tech",
    }


@pytest.mark.parametrize(
    ("params", "first_conflict"),
    [
        ({"q": "news", "q_in_title": "bar"}, "q"),
        ({"q": "news", "q_in_meta": "bar"}, "q"),
        ({"q_in_title": "foo", "q_in_meta": "bar"}, "q_in_title"),
        ({"country": "us", "exclude_country": "gb"}, "country"),
        ({"category": "business", "exclude_category": "sports"}, "category"),
        ({"language": "en", "exclude_language": "fr"}, "language"),
        ({"source_url": "bbc.com", "exclude_source_url": "cnn.com"}, "source_url"),
    ],
)
def test_validate_v2_mutex_groups_raise(
    params: dict[str, str],
    first_conflict: str,
) -> None:
    """The v2 names of the mutex groups are caught client-side too."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params(params)
    assert "mutually exclusive" in str(exc_info.value)
    assert exc_info.value.param == first_conflict


def test_validate_v2_param_types() -> None:
    """v2 names get the same coercion as their v1 counterparts."""
    out = _validate_params(
        {
            "q_in_title": "bitcoin",
            "source_url": ["bbc.com", "cnn.com"],
            "exclude_field": ["content", "ai.summary"],
            "content": True,
            "remove_duplicate": False,
        }
    )
    assert out == {
        "q_in_title": "bitcoin",
        "source_url": "bbc.com,cnn.com",
        "exclude_field": "content,ai.summary",
        "content": 1,
        "remove_duplicate": 0,
    }


def test_validate_v2_bool_param_rejects_non_bool() -> None:
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params({"content": 1})
    assert exc_info.value.param == "content"


def test_validate_float_param_accepts_float() -> None:
    out = _validate_params({"sentiment": "positive", "sentiment_score": 44.5})
    assert out == {"sentiment": "positive", "sentiment_score": 44.5}


def test_validate_float_param_accepts_int() -> None:
    """int is accepted alongside float — urlencode handles the conversion."""
    out = _validate_params({"sentiment": "positive", "sentiment_score": 50})
    assert out == {"sentiment": "positive", "sentiment_score": 50}


def test_validate_float_param_rejects_bool() -> None:
    """``bool`` is an ``int`` subclass — must still be rejected for sentiment_score."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params({"sentiment": "positive", "sentiment_score": True})
    assert exc_info.value.param == "sentiment_score"
    assert "must be a number" in str(exc_info.value)


def test_validate_float_param_rejects_str() -> None:
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params({"sentiment": "positive", "sentiment_score": "44.5"})
    assert exc_info.value.param == "sentiment_score"
    assert "must be a number" in str(exc_info.value)


def test_sentiment_score_requires_sentiment() -> None:
    """sentiment_score alone (without sentiment) is rejected."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params({"sentiment_score": 44.5})
    assert exc_info.value.param == "sentiment_score"
    assert "sentiment" in str(exc_info.value).lower()


def test_sentiment_score_with_sentiment_passes() -> None:
    """sentiment_score paired with sentiment passes through."""
    out = _validate_params({"sentiment": "positive", "sentiment_score": 44.5})
    assert out == {"sentiment": "positive", "sentiment_score": 44.5}


def test_sentiment_alone_passes() -> None:
    """sentiment without sentiment_score is allowed (regression)."""
    out = _validate_params({"sentiment": "positive"})
    assert out == {"sentiment": "positive"}


def test_validate_unknown_param_passes_through() -> None:
    """Endpoint methods restrict which kwargs reach validation, so we
    deliberately don't reject unclassified params here."""
    out = _validate_params({"q": "foo", "made_up_param": "bar"})
    assert out == {"q": "foo", "made_up_param": "bar"}


def test_validation_error_is_also_value_error() -> None:
    with pytest.raises(ValueError):
        _validate_params({"q": 123})


# ===========================================================================
# raw_query parsing
# ===========================================================================


def test_raw_query_plain_query_string() -> None:
    out = _parse_raw_query(
        "q=foo&country=us",
        allowed_keys={"q", "country", "raw_query"},
    )
    assert out == {"q": "foo", "country": "us"}


def test_raw_query_with_question_mark_prefix() -> None:
    out = _parse_raw_query(
        "?q=foo&country=us",
        allowed_keys={"q", "country", "raw_query"},
    )
    assert out == {"q": "foo", "country": "us"}


def test_raw_query_full_url() -> None:
    out = _parse_raw_query(
        "https://example.com/path?q=foo&country=us",
        allowed_keys={"q", "country", "raw_query"},
    )
    assert out == {"q": "foo", "country": "us"}


def test_raw_query_rejects_unknown_key() -> None:
    with pytest.raises(NewsdataValidationError) as exc_info:
        _parse_raw_query(
            "q=foo&fake=bar",
            allowed_keys={"q", "raw_query"},
        )
    assert exc_info.value.param == "fake"


def test_raw_query_rejects_non_string() -> None:
    with pytest.raises(NewsdataValidationError):
        _parse_raw_query(123, allowed_keys={"q"})  # type: ignore[arg-type]


def test_raw_query_rejects_empty_string() -> None:
    """An empty raw_query string is rejected."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        _parse_raw_query("", allowed_keys={"q", "raw_query"})
    assert exc_info.value.param == "raw_query"
    assert "non-empty" in str(exc_info.value)


def test_validate_raw_query_empty_string_raises() -> None:
    """raw_query="" via _validate_params surfaces the non-empty error."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params({"q": None, "raw_query": ""})
    assert exc_info.value.param == "raw_query"
    assert "non-empty" in str(exc_info.value)


def test_validate_raw_query_short_circuits_normal_validation() -> None:
    """When ``raw_query`` is the only non-None param, normal type-checking is bypassed."""
    out = _validate_params({"q": None, "country": None, "raw_query": "?q=hi"})
    assert out == {"q": "hi"}


def test_raw_query_with_other_param_raises() -> None:
    """raw_query rejects co-occurrence with a normal endpoint param."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params({"q": "news", "raw_query": "?country=us"})
    assert exc_info.value.param == "raw_query"


def test_raw_query_with_multiple_other_params_lists_them() -> None:
    """Error message names every non-None conflicting param."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        _validate_params({
            "q": "news",
            "country": "us",
            "language": None,
            "raw_query": "?language=en",
        })
    msg = str(exc_info.value)
    assert "q" in msg
    assert "country" in msg


def test_raw_query_apikey_is_dropped() -> None:
    """apikey in raw_query is dropped; client uses constructor apikey."""
    out = _parse_raw_query(
        "apikey=USER_PROVIDED&q=news",
        allowed_keys={"q", "raw_query"},
    )
    assert out == {"q": "news"}


def test_raw_query_apikey_case_insensitive_drop() -> None:
    """apikey drop is case-insensitive."""
    out = _parse_raw_query(
        "APIKEY=USER&q=news",
        allowed_keys={"q", "raw_query"},
    )
    assert out == {"q": "news"}


def test_raw_query_rejects_key_with_empty_value() -> None:
    """A key with an empty value (e.g., q=) is rejected."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        _parse_raw_query("q=", allowed_keys={"q", "raw_query"})
    assert exc_info.value.param == "q"


def test_raw_query_rejects_key_with_no_value() -> None:
    """A bare key with no '=' (e.g., q&country=us) is rejected."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        _parse_raw_query("q&country=us", allowed_keys={"q", "country", "raw_query"})
    assert exc_info.value.param == "q"


# ===========================================================================
# Retry-After parsing
# ===========================================================================


def test_retry_after_none_input() -> None:
    assert _parse_retry_after(None) is None


def test_retry_after_empty_string() -> None:
    assert _parse_retry_after("") is None
    assert _parse_retry_after("   ") is None


def test_retry_after_integer_seconds() -> None:
    assert _parse_retry_after("60") == 60


def test_retry_after_negative_clamped_to_zero() -> None:
    assert _parse_retry_after("-5") == 0


def test_retry_after_unparseable_returns_none() -> None:
    assert _parse_retry_after("not a date or number") is None


def test_retry_after_http_date_future() -> None:
    future = datetime.now(tz=timezone.utc) + timedelta(seconds=60)
    header = format_datetime(future, usegmt=True)
    result = _parse_retry_after(header)
    assert result is not None
    # Allow small drift between format/parse.
    assert 55 <= result <= 65


def test_retry_after_http_date_in_past_clamped_to_zero() -> None:
    past = datetime.now(tz=timezone.utc) - timedelta(seconds=300)
    header = format_datetime(past, usegmt=True)
    assert _parse_retry_after(header) == 0


# ===========================================================================
# URL redaction
# ===========================================================================


def test_redact_url_replaces_apikey() -> None:
    url = "https://newsdata.io/api/1/latest?apikey=SECRET&q=foo"
    redacted = _redact_url(url)
    assert "SECRET" not in redacted
    assert "REDACTED" in redacted
    assert "q=foo" in redacted


def test_redact_url_no_apikey_unchanged() -> None:
    url = "https://newsdata.io/api/1/latest?q=foo"
    assert _redact_url(url) == url


def test_redact_url_only_apikey_param() -> None:
    url = "https://newsdata.io/api/1/latest?apikey=SECRET"
    assert _redact_url(url) == "https://newsdata.io/api/1/latest?apikey=REDACTED"


# ===========================================================================
# CSV export
# ===========================================================================


def test_csv_basic_write(tmp_path: Path) -> None:
    response = {
        "status": "success",
        "results": [
            {"title": "First", "country": "us"},
            {"title": "Second", "country": "gb"},
        ],
    }
    out = save_to_csv(response, tmp_path, filename="test")
    assert out == tmp_path / "test.csv"
    content = out.read_text()
    assert "title,country" in content
    assert "First,us" in content
    assert "Second,gb" in content


def test_csv_empty_results_writes_empty_file(tmp_path: Path) -> None:
    out = save_to_csv({"status": "success", "results": []}, tmp_path, filename="empty")
    assert out.exists()
    assert out.read_text() == ""


def test_csv_nonexistent_folder_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        save_to_csv({"results": []}, tmp_path / "does_not_exist", filename="x")


def test_csv_existing_file_no_overwrite_raises(tmp_path: Path) -> None:
    target = tmp_path / "exists.csv"
    target.write_text("existing")
    with pytest.raises(FileExistsError):
        save_to_csv({"results": [{"a": 1}]}, tmp_path, filename="exists")
    # Original content preserved.
    assert target.read_text() == "existing"


def test_csv_existing_file_with_overwrite_succeeds(tmp_path: Path) -> None:
    target = tmp_path / "overwrite.csv"
    target.write_text("old")
    save_to_csv(
        {"results": [{"col": "new"}]},
        tmp_path,
        filename="overwrite",
        overwrite=True,
    )
    content = target.read_text()
    assert "new" in content
    assert "old" not in content


def test_csv_dict_cell_value_is_stringified(tmp_path: Path) -> None:
    response = {"results": [{"title": "T", "meta": {"a": 1, "b": 2}}]}
    out = save_to_csv(response, tmp_path, filename="dictcell")
    content = out.read_text()
    assert "a:1,b:2" in content


def test_csv_list_cell_value_is_comma_joined(tmp_path: Path) -> None:
    response = {"results": [{"title": "T", "tags": ["news", "us"]}]}
    out = save_to_csv(response, tmp_path, filename="listcell")
    content = out.read_text()
    assert "news,us" in content


def test_csv_does_not_mutate_response(tmp_path: Path) -> None:
    """save_to_csv must not mutate the input response."""
    original_results = [{"title": "T", "tags": ["a", "b"], "meta": {"k": "v"}}]
    response = {"results": original_results}
    save_to_csv(response, tmp_path, filename="immutable")

    assert response["results"] is original_results
    assert response["results"][0]["tags"] == ["a", "b"]
    assert response["results"][0]["meta"] == {"k": "v"}
    assert response["results"][0]["title"] == "T"


def test_csv_mixed_schemas_use_union_of_keys(tmp_path: Path) -> None:
    response = {"results": [{"a": 1, "b": 2}, {"a": 3, "c": 4}]}
    out = save_to_csv(response, tmp_path, filename="mixed")
    header = out.read_text().splitlines()[0]
    assert "a" in header
    assert "b" in header
    assert "c" in header


def test_csv_filename_appends_extension(tmp_path: Path) -> None:
    out = save_to_csv({"results": [{"a": 1}]}, tmp_path, filename="noext")
    assert out.suffix == ".csv"


def test_csv_filename_keeps_extension(tmp_path: Path) -> None:
    out = save_to_csv({"results": [{"a": 1}]}, tmp_path, filename="hasext.csv")
    assert out.name == "hasext.csv"


def test_csv_default_filename_is_timestamp(tmp_path: Path) -> None:
    out = save_to_csv({"results": [{"a": 1}]}, tmp_path)
    assert out.parent == tmp_path
    assert out.suffix == ".csv"
    assert out.stem.isdigit()


def test_csv_results_not_a_list_raises_type_error(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        save_to_csv({"results": "not a list"}, tmp_path, filename="x")


def test_csv_v2_nested_fields_become_dotted_columns(tmp_path: Path) -> None:
    """A v2 response gets one column per nested field, at any depth."""
    media = {"image_url": "https://img.example/1.png", "video_url": None}
    response = {
        "status": "success",
        "total_results": 1,
        "results": [
            {
                "id": "a1",
                "title": "T",
                "keyword": ["btc", "eth"],
                "media": media,
                "source": {"name": "BBC", "priority": 10},
                "ai": {
                    "sentiment": {"label": "positive", "score": {"positive": 90.5}},
                    "tag": ["crypto"],
                },
            }
        ],
        "next_page": None,
    }
    out = save_to_csv(response, tmp_path, filename="v2")
    with out.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows == [
        {
            "id": "a1",
            "title": "T",
            "keyword": "btc,eth",
            "media.image_url": "https://img.example/1.png",
            "media.video_url": "",
            "source.name": "BBC",
            "source.priority": "10",
            "ai.sentiment.label": "positive",
            "ai.sentiment.score.positive": "90.5",
            "ai.tag": "crypto",
        }
    ]
    # The input is not modified.
    assert media == {"image_url": "https://img.example/1.png", "video_url": None}


def test_csv_v2_list_of_objects_is_json(tmp_path: Path) -> None:
    response = {
        "status": "success",
        "total_results": 1,
        "results": [
            {
                "name": "BBC",
                "language": [{"code": "en", "name": "english"}],
                "stat": {"article_count": 5},
            }
        ],
    }
    out = save_to_csv(response, tmp_path, filename="v2sources")
    with out.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows == [
        {
            "name": "BBC",
            "language": '[{"code": "en", "name": "english"}]',
            "stat.article_count": "5",
        }
    ]


def test_csv_v2_mixed_rows_use_union_of_columns(tmp_path: Path) -> None:
    """A field that is nested in one row and plain in another keeps both columns."""
    response = {
        "total_results": 2,
        "results": [
            {"id": "1", "ai": {"sentiment": {"label": "neutral"}}},
            {"id": "2", "ai": {"sentiment": "not available"}},
        ],
    }
    out = save_to_csv(response, tmp_path, filename="v2mixed")
    with out.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows == [
        {"id": "1", "ai.sentiment.label": "neutral", "ai.sentiment": ""},
        {"id": "2", "ai.sentiment.label": "", "ai.sentiment": "not available"},
    ]


def test_csv_v1_response_keeps_stringified_dict_cells(tmp_path: Path) -> None:
    """A v1 response (``totalResults``) is written exactly as before."""
    response = {
        "status": "success",
        "totalResults": 1,
        "results": [{"title": "T", "sentiment_stats": {"positive": 1, "negative": 2}}],
        "nextPage": None,
    }
    out = save_to_csv(response, tmp_path, filename="v1")
    with out.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows == [{"title": "T", "sentiment_stats": "positive:1,negative:2"}]


# ===========================================================================
# Exception hierarchy
# ===========================================================================


def test_exception_message_round_trips_through_str() -> None:
    """NewsdataException's message round-trips through str(e)."""
    e = NewsdataException("something failed")
    assert str(e) == "something failed"


def test_validation_error_carries_param_and_is_value_error() -> None:
    e = NewsdataValidationError("bad", param="q")
    assert isinstance(e, ValueError)
    assert isinstance(e, NewsdataException)
    assert e.param == "q"


def test_api_error_attributes() -> None:
    e = NewsdataAPIError("oops", status_code=400, response_body={"x": 1})
    assert e.status_code == 400
    assert e.response_body == {"x": 1}


def test_rate_limit_error_default_status_and_retry_after() -> None:
    e = NewsdataRateLimitError("limited", retry_after=120)
    assert e.status_code == 429
    assert e.retry_after == 120


def test_network_error_carries_original_exception() -> None:
    inner = ConnectionError("dns failure")
    e = NewsdataNetworkError("netfail", original=inner)
    assert e.original is inner


def test_specific_api_errors_subclass_api_error() -> None:
    assert issubclass(NewsdataAuthError, NewsdataAPIError)
    assert issubclass(NewsdataRateLimitError, NewsdataAPIError)
    assert issubclass(NewsdataServerError, NewsdataAPIError)


# ===========================================================================
# Client constructor / config
# ===========================================================================


def test_constructor_rejects_empty_apikey() -> None:
    with pytest.raises(NewsdataValidationError):
        NewsDataApiClient("")


def test_constructor_rejects_non_string_apikey() -> None:
    with pytest.raises(NewsdataValidationError):
        NewsDataApiClient(123)  # type: ignore[arg-type]


def test_constructor_rejects_none_apikey() -> None:
    with pytest.raises(NewsdataValidationError):
        NewsDataApiClient(None)  # type: ignore[arg-type]


def test_base_url_normalized_to_trailing_slash() -> None:
    c = NewsDataApiClient("k", base_url="https://example.com/api")
    assert c._base_url.endswith("/")


def test_base_url_keeps_trailing_slash() -> None:
    c = NewsDataApiClient("k", base_url="https://example.com/api/")
    assert c._base_url == "https://example.com/api/"


def test_set_base_url_normalizes() -> None:
    c = NewsDataApiClient("k")
    c.set_base_url("https://staging.example.com")
    assert c._base_url == "https://staging.example.com/"


def test_set_base_url_rejects_empty() -> None:
    c = NewsDataApiClient("k")
    with pytest.raises(ValueError):
        c.set_base_url("")


def test_context_manager_closes_owned_session() -> None:
    c = NewsDataApiClient("k")
    assert not c._closed
    with c:
        pass
    assert c._closed


def test_injected_session_not_closed_by_client() -> None:
    user_session = requests.Session()
    with NewsDataApiClient("k", session=user_session) as c:
        assert c._session is user_session
        assert not c._owns_session
    # Session closing is the caller's responsibility.
    user_session.close()


# ===========================================================================
# Single request: success / error / auth / 4xx
# ===========================================================================


def test_request_success_returns_body(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": [{"id": "1"}]},
        status=200,
    )
    response = client.latest_api(q="test")
    assert isinstance(response, dict)
    assert response["status"] == "success"
    assert response["results"] == [{"id": "1"}]


def test_apikey_appended_to_query(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": []},
        status=200,
    )
    client.latest_api(q="test")
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "apikey=test_key_xxx" in sent_url


def test_accept_language_header_sent(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": []},
        status=200,
    )
    client.latest_api()
    headers = mocked_responses.calls[0].request.headers
    assert headers.get("Accept-Language") == "en"


def test_include_headers_merges_into_response(
    mocked_responses: responses.RequestsMock,
) -> None:
    with NewsDataApiClient("k", include_headers=True, max_retries=1) as c:
        mocked_responses.get(
            LATEST_URL,
            json={"status": "success", "results": []},
            status=200,
            headers={"X-API-Limit-Remaining": "100"},
        )
        response = c.latest_api()
    assert isinstance(response, dict)
    assert "response_headers" in response
    assert response["response_headers"]["X-API-Limit-Remaining"] == "100"


def test_include_headers_merges_apikey_limit_header(
    mocked_responses: responses.RequestsMock,
) -> None:
    """``X-APIKEY-Limit-Remaining`` is only sent for API keys with a credit
    cap, but the client passes it through like any other header."""
    with NewsDataApiClient("k", include_headers=True, max_retries=1) as c:
        mocked_responses.get(
            LATEST_URL,
            json={"status": "success", "results": []},
            status=200,
            headers={
                "X-API-Limit-Remaining": "100",
                "X-APIKEY-Limit-Remaining": "25",
            },
        )
        response = c.latest_api()
    assert isinstance(response, dict)
    assert response["response_headers"]["X-APIKEY-Limit-Remaining"] == "25"


def test_status_error_with_200_raises_api_error(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        json={"status": "error", "results": {"code": "BadRequest"}},
        status=200,
    )
    with pytest.raises(NewsdataAPIError):
        client.latest_api()


def test_results_none_treated_as_error(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": None},
        status=200,
    )
    with pytest.raises(NewsdataAPIError):
        client.latest_api()


def test_401_raises_auth_error(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        json={"status": "error", "results": {"code": "Unauthorized"}},
        status=401,
    )
    with pytest.raises(NewsdataAuthError) as exc_info:
        client.latest_api()
    assert exc_info.value.status_code == 401


def test_403_raises_auth_error(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        json={"status": "error"},
        status=403,
    )
    with pytest.raises(NewsdataAuthError):
        client.latest_api()


def test_404_raises_api_error_not_auth(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        json={"status": "error"},
        status=404,
    )
    with pytest.raises(NewsdataAPIError) as exc_info:
        client.latest_api()
    assert exc_info.value.status_code == 404
    assert not isinstance(exc_info.value, NewsdataAuthError)


# ===========================================================================
# Retries
# ===========================================================================


def test_429_then_200_succeeds(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    mocked_responses.get(LATEST_URL, json={"status": "error"}, status=429)
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": [{"id": "1"}]},
        status=200,
    )
    response = client.latest_api()
    assert isinstance(response, dict)
    assert response["status"] == "success"
    assert len(mocked_responses.calls) == 2


def test_429_exhausted_raises_rate_limit_with_retry_after(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    client.retry_backoff_max = 60.0  # a Retry-After above this is not retried
    for _ in range(client.max_retries):
        mocked_responses.get(
            LATEST_URL,
            json={"status": "error"},
            status=429,
            headers={"Retry-After": "5"},
        )
    with pytest.raises(NewsdataRateLimitError) as exc_info:
        client.latest_api()
    assert exc_info.value.retry_after == 5


@pytest.mark.parametrize(
    ("retry_after", "expected_sleep"),
    [("0", 1), ("5", 6), ("60", 61)],
)
def test_429_sleeps_one_second_longer_than_retry_after(
    retry_after: str,
    expected_sleep: int,
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retry-After is in whole seconds: the extra second keeps the retry from
    arriving just before the limit resets, and a ``0`` from retrying at once."""
    slept: list[float] = []
    monkeypatch.setattr("newsdataapi.client.time.sleep", slept.append)
    client.retry_backoff_max = 60.0
    mocked_responses.get(
        LATEST_URL,
        json={"status": "error"},
        status=429,
        headers={"Retry-After": retry_after},
    )
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": []},
        status=200,
    )
    client.latest_api()
    assert slept == [expected_sleep]


def test_429_retry_after_above_backoff_max_raises_without_retry(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Retry-After longer than retry_backoff_max is not waited for."""
    slept: list[float] = []
    monkeypatch.setattr("newsdataapi.client.time.sleep", slept.append)
    client.retry_backoff_max = 60.0
    mocked_responses.get(
        LATEST_URL,
        json={"status": "error"},
        status=429,
        headers={"Retry-After": "61"},
    )
    with pytest.raises(NewsdataRateLimitError) as exc_info:
        client.latest_api()
    assert exc_info.value.retry_after == 61
    assert len(mocked_responses.calls) == 1
    assert slept == []


@pytest.mark.parametrize(
    ("code", "expected_exc"),
    [
        ("ApiLimitExceeded", NewsdataApiLimitExceededError),
        ("ApiKeyLimitExceeded", NewsdataApiKeyLimitExceededError),
        ("RegistrationLimitExceeded", NewsdataRateLimitError),
    ],
)
def test_429_quota_exhausted_raises_without_retry(
    code: str,
    expected_exc: type[NewsdataRateLimitError],
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    """A 429 whose error code waiting cannot fix (exhausted credits, every
    real-time registration in use) is never retried, and raises the
    exception class for that code."""
    body = {"status": "error", "results": {"message": "limit", "code": code}}
    mocked_responses.get(LATEST_URL, json=body, status=429)
    with pytest.raises(expected_exc) as exc_info:
        client.latest_api()
    assert isinstance(exc_info.value, NewsdataRateLimitError)
    assert len(mocked_responses.calls) == 1
    assert exc_info.value.response_body == body


def test_500_then_200_succeeds(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    mocked_responses.get(LATEST_URL, json={"error": "boom"}, status=500)
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": []},
        status=200,
    )
    response = client.latest_api()
    assert isinstance(response, dict)
    assert response["status"] == "success"


def test_500_exhausted_raises_server_error(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    for _ in range(client.max_retries):
        mocked_responses.get(LATEST_URL, json={"error": "boom"}, status=500)
    with pytest.raises(NewsdataServerError) as exc_info:
        client.latest_api()
    assert exc_info.value.status_code == 500


def test_network_error_then_200_succeeds(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        body=requests.exceptions.ConnectionError("dns failed"),
    )
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": []},
        status=200,
    )
    response = client.latest_api()
    assert isinstance(response, dict)
    assert response["status"] == "success"


def test_network_error_exhausted_raises_network_error(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    for _ in range(client.max_retries):
        mocked_responses.get(
            LATEST_URL,
            body=requests.exceptions.ConnectionError("net down"),
        )
    with pytest.raises(NewsdataNetworkError) as exc_info:
        client.latest_api()
    assert exc_info.value.original is not None


def test_non_json_2xx_raises_immediately(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(LATEST_URL, body="<html>not json</html>", status=200)
    with pytest.raises(NewsdataAPIError):
        client.latest_api()


def test_non_json_5xx_retries(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    mocked_responses.get(LATEST_URL, body="<html>500</html>", status=500)
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": []},
        status=200,
    )
    response = client.latest_api()
    assert isinstance(response, dict)
    assert response["status"] == "success"


def test_backoff_grows_then_caps() -> None:
    """Verifies exponential backoff math; doesn't call time.sleep."""
    c = NewsDataApiClient(
        "k", retry_backoff=2.0, retry_backoff_max=60.0, max_retries=10
    )
    assert c._compute_backoff(1) == 2.0
    assert c._compute_backoff(2) == 4.0
    assert c._compute_backoff(3) == 8.0
    assert c._compute_backoff(5) == 32.0
    assert c._compute_backoff(6) == 60.0  # 64 capped to 60
    assert c._compute_backoff(20) == 60.0  # still capped


# ===========================================================================
# Scroll mode
# ===========================================================================


def test_scroll_merges_pages(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        json={
            "status": "success",
            "results": [{"id": "1"}, {"id": "2"}],
            "totalResults": 5,
            "nextPage": "p2",
        },
        status=200,
    )
    mocked_responses.get(
        LATEST_URL,
        json={
            "status": "success",
            "results": [{"id": "3"}, {"id": "4"}],
            "totalResults": 5,
            "nextPage": "p3",
        },
        status=200,
    )
    mocked_responses.get(
        LATEST_URL,
        json={
            "status": "success",
            "results": [{"id": "5"}],
            "totalResults": 5,
            "nextPage": None,
        },
        status=200,
    )
    result = client.latest_api(q="x", scroll=True)
    assert isinstance(result, dict)
    assert result["totalResults"] == 5
    assert [r["id"] for r in result["results"]] == ["1", "2", "3", "4", "5"]
    assert result["nextPage"] is None


def test_scroll_truncates_to_max_result(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        json={
            "status": "success",
            "results": [{"id": str(i)} for i in range(5)],
            "nextPage": "p2",
        },
        status=200,
    )
    mocked_responses.get(
        LATEST_URL,
        json={
            "status": "success",
            "results": [{"id": str(i)} for i in range(5, 10)],
            "nextPage": "p3",
        },
        status=200,
    )
    result = client.latest_api(q="x", scroll=True, max_result=7)
    assert isinstance(result, dict)
    assert len(result["results"]) == 7  # hard cap, not approximate
    assert result["nextPage"] is None


def test_scroll_stops_when_no_next_page(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": [{"id": "a"}], "nextPage": None},
        status=200,
    )
    result = client.latest_api(q="x", scroll=True)
    assert isinstance(result, dict)
    assert len(result["results"]) == 1


def test_scroll_count_merges_bucket_pages(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    """Count scroll concatenates per-bucket rows and captures the final aggregate."""
    count_url = "https://newsdata.io/api/1/count"
    mocked_responses.get(
        count_url,
        json={
            "status": "success",
            "results": [{"dateTime": "2026-01-01", "count": 100}],
            "nextPage": "p2",
        },
        status=200,
    )
    mocked_responses.get(
        count_url,
        json={
            "status": "success",
            "results": [{"dateTime": "2025-12-31", "count": 200}],
            "nextPage": "p3",
        },
        status=200,
    )
    mocked_responses.get(
        count_url,
        json={
            "status": "success",
            "results": {"count": 300},
            "nextPage": None,
        },
        status=200,
    )
    result = client.count_api(
        from_date="2025-01-01 00:00:00",
        to_date="2026-01-01 00:00:00",
        scroll=True,
    )
    assert isinstance(result, dict)
    assert result["results"] == [
        {"dateTime": "2026-01-01", "count": 100},
        {"dateTime": "2025-12-31", "count": 200},
    ]
    assert result["aggregate"] == {"count": 300}
    assert result["nextPage"] is None


def test_scroll_count_truncates_to_max_result(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    """max_result on count scroll caps the buckets list."""
    count_url = "https://newsdata.io/api/1/count"
    mocked_responses.get(
        count_url,
        json={
            "status": "success",
            "results": [{"d": "1"}, {"d": "2"}, {"d": "3"}],
            "nextPage": "p2",
        },
        status=200,
    )
    result = client.count_api(
        from_date="2025-01-01 00:00:00",
        to_date="2026-01-01 00:00:00",
        scroll=True,
        max_result=2,
    )
    assert isinstance(result, dict)
    assert len(result["results"]) == 2
    assert result["nextPage"] is None


def test_scroll_count_single_aggregate_response(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    """Count scroll on a no-buckets response captures the aggregate and stops."""
    mocked_responses.get(
        "https://newsdata.io/api/1/count",
        json={
            "status": "success",
            "results": {"count": 9999},
            "nextPage": None,
        },
        status=200,
    )
    result = client.count_api(
        from_date="2025-01-01 00:00:00",
        to_date="2026-01-01 00:00:00",
        scroll=True,
    )
    assert isinstance(result, dict)
    assert result["results"] == []
    assert result["aggregate"] == {"count": 9999}


def test_scroll_news_does_not_add_aggregate_field(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    """News-endpoint scroll merges as before — no aggregate key added."""
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": [{"id": "1"}], "nextPage": None},
        status=200,
    )
    result = client.latest_api(scroll=True)
    assert isinstance(result, dict)
    assert "aggregate" not in result


# ===========================================================================
# Paginate mode
# ===========================================================================


def test_paginate_yields_one_response_per_page(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": [{"id": "1"}], "nextPage": "p2"},
        status=200,
    )
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": [{"id": "2"}], "nextPage": None},
        status=200,
    )
    result = client.latest_api(q="x", paginate=True)
    pages = list(result)
    assert len(pages) == 2
    assert pages[0]["results"] == [{"id": "1"}]
    assert pages[1]["results"] == [{"id": "2"}]


def test_paginate_max_pages_caps(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    # Register exactly ``max_pages`` mocks. Each claims another page exists,
    # so if the cap weren't enforced the client would try a 4th call and
    # responses would raise ConnectionError (no mock for it).
    for i in range(3):
        mocked_responses.get(
            LATEST_URL,
            json={
                "status": "success",
                "results": [{"id": str(i)}],
                "nextPage": f"p{i + 1}",
            },
            status=200,
        )
    result = client.latest_api(q="x", paginate=True, max_pages=3)
    pages = list(result)
    assert len(pages) == 3


def test_paginate_count_dict_results_terminate(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    """Count APIs return a dict for ``results`` — pagination must stop."""
    mocked_responses.get(
        "https://newsdata.io/api/1/count",
        json={
            "status": "success",
            "results": {"total": 100},
            "nextPage": None,
        },
        status=200,
    )
    pages = list(
        client.count_api(
            from_date="2024-01-01",
            to_date="2024-01-31",
            paginate=True,
        )
    )
    assert len(pages) == 1
    assert pages[0]["results"] == {"total": 100}


def test_scroll_and_paginate_mutually_exclusive(client: NewsDataApiClient) -> None:
    with pytest.raises(ValueError):
        client.latest_api(scroll=True, paginate=True)


# ===========================================================================
# Endpoint URL construction (one mocked round-trip per endpoint)
# ===========================================================================


@pytest.mark.parametrize(
    ("method_name", "endpoint_path"),
    [
        ("latest_api", "latest"),
        ("archive_api", "archive"),
        ("sources_api", "sources"),
        ("crypto_api", "crypto"),
        ("market_api", "market"),
    ],
)
def test_endpoint_url_resolves(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    method_name: str,
    endpoint_path: str,
) -> None:
    mocked_responses.get(
        f"https://newsdata.io/api/1/{endpoint_path}",
        json={"status": "success", "results": []},
        status=200,
    )
    method = getattr(client, method_name)
    method()
    assert len(mocked_responses.calls) == 1


@pytest.mark.parametrize(
    ("method_name", "endpoint_path"),
    [
        ("count_api", "count"),
        ("crypto_count_api", "crypto/count"),
        ("market_count_api", "market/count"),
    ],
)
def test_count_endpoint_url_resolves(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    method_name: str,
    endpoint_path: str,
) -> None:
    mocked_responses.get(
        f"https://newsdata.io/api/1/{endpoint_path}",
        json={
            "status": "success",
            "results": [{"date": "2024-01-01", "count": 5}],
        },
        status=200,
    )
    method = getattr(client, method_name)
    method(from_date="2024-01-01", to_date="2024-01-31")
    assert len(mocked_responses.calls) == 1


@pytest.mark.parametrize(
    ("method_name", "endpoint_path", "args"),
    [
        ("latest_api", "latest", ()),
        ("archive_api", "archive", ()),
        ("crypto_api", "crypto", ()),
        ("market_api", "market", ()),
        ("count_api", "count", ("2024-01-01", "2024-01-31")),
        ("crypto_count_api", "crypto/count", ("2024-01-01", "2024-01-31")),
        ("market_count_api", "market/count", ("2024-01-01", "2024-01-31")),
    ],
)
def test_excludedomainurl_sent_as_csv(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    method_name: str,
    endpoint_path: str,
    args: tuple[str, ...],
) -> None:
    mocked_responses.get(
        f"https://newsdata.io/api/1/{endpoint_path}",
        json={"status": "success", "results": []},
        status=200,
    )
    getattr(client, method_name)(*args, excludedomainurl=["bbc.com", "cnn.com"])
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "excludedomainurl=bbc.com%2Ccnn.com" in sent_url


def test_raw_query_accepts_excludedomainurl(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(
        LATEST_URL,
        json={"status": "success", "results": []},
        status=200,
    )
    client.latest_api(raw_query="excludedomainurl=bbc.com")
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "excludedomainurl=bbc.com" in sent_url


def test_custom_base_url_is_the_api_root(
    mocked_responses: responses.RequestsMock,
) -> None:
    """A custom base URL is the API root; endpoint paths add the version."""
    mocked_responses.get(
        "https://staging.example.com/api/1/latest",
        json={"status": "success", "results": []},
        status=200,
    )
    mocked_responses.get(
        "https://staging.example.com/api/2/news",
        json={"status": "success", "total_results": 0, "results": []},
        status=200,
    )
    with NewsDataApiClient("k", base_url="https://staging.example.com/api") as c:
        c.latest_api()
        c.news()
    assert len(mocked_responses.calls) == 2


# ===========================================================================
# v2 endpoints
# ===========================================================================

NEWS_V2_URL = "https://newsdata.io/api/2/news"
COUNT_NEWS_V2_URL = "https://newsdata.io/api/2/count/news"


@pytest.mark.parametrize(
    ("method_name", "endpoint_path"),
    [
        ("news", "news"),
        ("market", "market"),
        ("crypto", "crypto"),
        ("sources", "sources"),
        ("count_news", "count/news"),
        ("count_market", "count/market"),
        ("count_crypto", "count/crypto"),
    ],
)
def test_v2_endpoint_url_resolves(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    method_name: str,
    endpoint_path: str,
) -> None:
    mocked_responses.get(
        f"https://newsdata.io/api/2/{endpoint_path}",
        json={"status": "success", "total_results": 0, "results": []},
        status=200,
    )
    getattr(client, method_name)()
    assert len(mocked_responses.calls) == 1


def test_v2_sends_v2_param_names(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(
        NEWS_V2_URL,
        json={"status": "success", "total_results": 0, "results": []},
        status=200,
    )
    client.news(
        q_in_title="bitcoin",
        source_url=["bbc.com", "cnn.com"],
        exclude_country="us",
        source_priority="top",
        timeframe=6,
        content=True,
        remove_duplicate=False,
    )
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "q_in_title=bitcoin" in sent_url
    assert "source_url=bbc.com%2Ccnn.com" in sent_url
    assert "exclude_country=us" in sent_url
    assert "source_priority=top" in sent_url
    assert "timeframe=6" in sent_url
    assert "content=1" in sent_url
    assert "remove_duplicate=0" in sent_url
    assert "apikey=test_key_xxx" in sent_url


@pytest.mark.parametrize(
    ("method_name", "endpoint_path"),
    [
        ("news", "news"),
        ("market", "market"),
        ("crypto", "crypto"),
        ("count_news", "count/news"),
        ("count_market", "count/market"),
        ("count_crypto", "count/crypto"),
    ],
)
def test_v2_exclude_source_url_sent_as_csv(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    method_name: str,
    endpoint_path: str,
) -> None:
    mocked_responses.get(
        f"https://newsdata.io/api/2/{endpoint_path}",
        json={"status": "success", "total_results": 0, "results": []},
        status=200,
    )
    getattr(client, method_name)(exclude_source_url=["bbc.com", "cnn.com"])
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "exclude_source_url=bbc.com%2Ccnn.com" in sent_url


def test_v2_sources_sends_filters(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(
        "https://newsdata.io/api/2/sources",
        json={"status": "success", "total_results": 0, "results": []},
        status=200,
    )
    client.sources(country=["us", "gb"], source_priority="top")
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "country=us%2Cgb" in sent_url
    assert "source_priority=top" in sent_url


def test_v2_mutex_validation_applies(client: NewsDataApiClient) -> None:
    with pytest.raises(NewsdataValidationError) as exc_info:
        client.news(q="a", q_in_title="b")
    assert exc_info.value.param == "q"


def test_v2_raw_query_accepts_v2_names(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(
        NEWS_V2_URL,
        json={"status": "success", "total_results": 0, "results": []},
        status=200,
    )
    client.news(raw_query="q_in_title=bitcoin&exclude_source_url=bbc.com")
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "q_in_title=bitcoin" in sent_url
    assert "exclude_source_url=bbc.com" in sent_url


def test_raw_query_rejects_names_of_the_other_version(
    client: NewsDataApiClient,
) -> None:
    """v2 methods reject v1 parameter names in raw_query, and vice versa."""
    with pytest.raises(NewsdataValidationError):
        client.news(raw_query="qInTitle=bitcoin")
    with pytest.raises(NewsdataValidationError):
        client.latest_api(raw_query="q_in_title=bitcoin")


def test_v2_scroll_merges_pages(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    """v2 scroll follows ``next_page`` and returns the v2 response keys."""
    mocked_responses.get(
        NEWS_V2_URL,
        json={
            "status": "success",
            "total_results": 3,
            "results": [{"id": "1"}, {"id": "2"}],
            "next_page": "p2",
        },
        status=200,
    )
    mocked_responses.get(
        NEWS_V2_URL,
        json={
            "status": "success",
            "total_results": 3,
            "results": [{"id": "3"}],
            "next_page": None,
        },
        status=200,
    )
    result = client.news(q="x", scroll=True)
    assert isinstance(result, dict)
    assert result == {
        "total_results": 3,
        "results": [{"id": "1"}, {"id": "2"}, {"id": "3"}],
        "next_page": None,
    }
    second_url = mocked_responses.calls[1].request.url
    assert second_url is not None
    assert "page=p2" in second_url


def test_v2_scroll_truncates_to_max_result(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    mocked_responses.get(
        NEWS_V2_URL,
        json={
            "status": "success",
            "total_results": 20,
            "results": [{"id": str(i)} for i in range(5)],
            "next_page": "p2",
        },
        status=200,
    )
    mocked_responses.get(
        NEWS_V2_URL,
        json={
            "status": "success",
            "total_results": 20,
            "results": [{"id": str(i)} for i in range(5, 10)],
            "next_page": "p3",
        },
        status=200,
    )
    result = client.news(q="x", scroll=True, max_result=7)
    assert isinstance(result, dict)
    assert len(result["results"]) == 7
    assert result["next_page"] is None


def test_v2_paginate_follows_next_page(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    mocked_responses.get(
        NEWS_V2_URL,
        json={
            "status": "success",
            "total_results": 2,
            "results": [{"id": "1"}],
            "next_page": "p2",
        },
        status=200,
    )
    mocked_responses.get(
        NEWS_V2_URL,
        json={
            "status": "success",
            "total_results": 2,
            "results": [{"id": "2"}],
            "next_page": None,
        },
        status=200,
    )
    result = client.news(q="x", paginate=True)
    pages = list(result)
    assert len(pages) == 2
    assert pages[0]["results"] == [{"id": "1"}]
    assert pages[1]["results"] == [{"id": "2"}]
    second_url = mocked_responses.calls[1].request.url
    assert second_url is not None
    assert "page=p2" in second_url


def test_v2_paginate_max_pages_caps(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    # Exactly ``max_pages`` mocks, each claiming another page exists: a
    # third request would raise ConnectionError (no mock for it).
    for i in range(2):
        mocked_responses.get(
            NEWS_V2_URL,
            json={
                "status": "success",
                "total_results": 9,
                "results": [{"id": str(i)}],
                "next_page": f"p{i + 1}",
            },
            status=200,
        )
    pages = list(client.news(q="x", paginate=True, max_pages=2))
    assert len(pages) == 2


def test_v2_count_scroll_merges_list_pages(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    """v2 counts are a list on every page: merged with no aggregate key."""
    mocked_responses.get(
        COUNT_NEWS_V2_URL,
        json={
            "status": "success",
            "total_results": 300,
            "results": [{"date_time": "2026-01-02T00:00:00Z", "count": 100}],
            "next_page": "1767225600000000000",
        },
        status=200,
    )
    mocked_responses.get(
        COUNT_NEWS_V2_URL,
        json={
            "status": "success",
            "total_results": 300,
            "results": [{"date_time": "2026-01-01T00:00:00Z", "count": 200}],
            "next_page": None,
        },
        status=200,
    )
    result = client.count_news(language="en", scroll=True)
    assert isinstance(result, dict)
    assert result == {
        "total_results": 300,
        "results": [
            {"date_time": "2026-01-02T00:00:00Z", "count": 100},
            {"date_time": "2026-01-01T00:00:00Z", "count": 200},
        ],
        "next_page": None,
    }
    second_url = mocked_responses.calls[1].request.url
    assert second_url is not None
    assert "page=1767225600000000000" in second_url


def test_v2_scroll_and_paginate_mutually_exclusive(client: NewsDataApiClient) -> None:
    with pytest.raises(ValueError):
        client.news(scroll=True, paginate=True)


# ===========================================================================
# WebSocket query management (register / fetch / delete)
# ===========================================================================

WS_REGISTER_NEWS_URL = "https://newsdata.io/api/2/websocket/register/news"
WS_REGISTER_MARKET_URL = "https://newsdata.io/api/2/websocket/register/market"
WS_FETCH_URL = "https://newsdata.io/api/2/websocket/fetch"
WS_DELETE_URL = "https://newsdata.io/api/2/websocket/delete"

# NewsDataApiWebSocket can't be constructed below Python 3.10.
requires_websocket = pytest.mark.skipif(
    sys.version_info < (3, 10), reason="WebSocket support requires Python 3.10+"
)


def test_websocket_requires_python_310(
    client: NewsDataApiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Below Python 3.10, construction fails up front with a clear error."""
    monkeypatch.setattr("newsdataapi.websocket._WEBSOCKET_SUPPORTED", False)
    with pytest.raises(NewsdataWebSocketError, match="requires Python 3.10"):
        NewsDataApiWebSocket(client)


@requires_websocket
def test_websocket_register_posts_query_params(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    """register POSTs, with every param (and the apikey) in the query string."""
    mocked_responses.post(
        WS_REGISTER_NEWS_URL,
        json={
            "status": "success",
            "results": {"message": "registered", "registration_id": "abc123"},
        },
        status=200,
    )
    response = NewsDataApiWebSocket(client).websocket_register_news(
        q="pizza", country=["us", "gb"], image=True
    )
    assert response["results"]["registration_id"] == "abc123"
    sent = mocked_responses.calls[0].request
    assert sent.url is not None
    assert "q=pizza" in sent.url
    assert "country=us%2Cgb" in sent.url
    assert "image=1" in sent.url
    assert "apikey=test_key_xxx" in sent.url
    assert not sent.body  # params travel in the query string, not a body


@requires_websocket
def test_websocket_register_news_posts_to_register_news(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    """The endpoint names the stream: no news_type is sent."""
    mocked_responses.post(
        WS_REGISTER_NEWS_URL,
        json={"status": "success", "results": {"registration_id": "abc"}},
        status=200,
    )
    NewsDataApiWebSocket(client).websocket_register_news(q="nvidia")
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert sent_url.startswith(WS_REGISTER_NEWS_URL + "?")
    assert "news_type" not in sent_url


@requires_websocket
def test_websocket_register_mutex_validation_applies(
    client: NewsDataApiClient,
) -> None:
    """The shared mutex groups guard register too — no request is sent."""
    with pytest.raises(NewsdataValidationError):
        NewsDataApiWebSocket(client).websocket_register_news(q="a", q_in_title="b")


@requires_websocket
def test_websocket_register_raw_query(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.post(
        WS_REGISTER_NEWS_URL,
        json={"status": "success", "results": {"registration_id": "abc"}},
        status=200,
    )
    NewsDataApiWebSocket(client).websocket_register_news(raw_query="q=pizza")
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "q=pizza" in sent_url


@requires_websocket
def test_websocket_register_raw_query_rejects_unknown_param(
    client: NewsDataApiClient,
) -> None:
    """size is valid on latest_api but not on the register endpoints."""
    with pytest.raises(NewsdataValidationError):
        NewsDataApiWebSocket(client).websocket_register_news(raw_query="q=pizza&size=10")


@requires_websocket
def test_websocket_register_raw_query_rejects_v1_name(
    client: NewsDataApiClient,
) -> None:
    """Register takes the v2 parameter names only — no request is sent."""
    with pytest.raises(NewsdataValidationError):
        NewsDataApiWebSocket(client).websocket_register_news(raw_query="qInTitle=pizza")


@requires_websocket
def test_websocket_register_is_deprecated_and_registers_news(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    """The original name still registers news, with a DeprecationWarning that
    names the new methods and points at the caller's line."""
    mocked_responses.post(
        WS_REGISTER_NEWS_URL,
        json={"status": "success", "results": {"registration_id": "abc"}},
        status=200,
    )
    with pytest.warns(DeprecationWarning) as record:
        response = NewsDataApiWebSocket(client).websocket_register(
            q="pizza", category="business"
        )
    assert len(record) == 1
    message = str(record[0].message)
    assert "websocket_register_news()" in message
    assert "websocket_register_market()" in message
    assert "removed in a future release" in message
    assert Path(record[0].filename).name == Path(__file__).name  # stacklevel=2
    assert response["results"]["registration_id"] == "abc"
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "q=pizza" in sent_url
    assert "category=business" in sent_url


@requires_websocket
def test_websocket_register_keeps_its_signature() -> None:
    """The deprecated name takes exactly what websocket_register_news takes."""
    assert (
        inspect.signature(NewsDataApiWebSocket.websocket_register).parameters
        == inspect.signature(NewsDataApiWebSocket.websocket_register_news).parameters
    )


@requires_websocket
def test_websocket_register_new_methods_do_not_warn(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    for url in (WS_REGISTER_NEWS_URL, WS_REGISTER_MARKET_URL):
        mocked_responses.post(
            url,
            json={"status": "success", "results": {"registration_id": "abc"}},
            status=200,
        )
    ws = NewsDataApiWebSocket(client)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        ws.websocket_register_news(q="pizza")
        ws.websocket_register_market(market_id="aapl-us-vy")
    assert len(mocked_responses.calls) == 2


@requires_websocket
def test_websocket_register_market_params_are_news_params_adjusted() -> None:
    """Market takes the news filters without category, exclude_category and
    region, plus market_id; neither method takes news_type."""
    news = set(inspect.signature(NewsDataApiWebSocket.websocket_register_news).parameters)
    market = set(inspect.signature(NewsDataApiWebSocket.websocket_register_market).parameters)
    assert market == (news - {"category", "exclude_category", "region"}) | {"market_id"}
    assert "news_type" not in news
    assert "news_type" not in market


@requires_websocket
def test_websocket_register_news_sends_its_filters(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.post(
        WS_REGISTER_NEWS_URL,
        json={"status": "success", "results": {"registration_id": "abc"}},
        status=200,
    )
    NewsDataApiWebSocket(client).websocket_register_news(q="nvidia", category="business")
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "category=business" in sent_url


@requires_websocket
def test_websocket_register_market_posts_to_register_market(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    """The endpoint names the stream: no news_type is sent."""
    mocked_responses.post(
        WS_REGISTER_MARKET_URL,
        json={"status": "success", "results": {"registration_id": "abc"}},
        status=200,
    )
    response = NewsDataApiWebSocket(client).websocket_register_market(
        market_id=["aapl-us-vy", "msft-us-vy"], image=True
    )
    assert response["results"]["registration_id"] == "abc"
    sent = mocked_responses.calls[0].request
    assert sent.url is not None
    assert sent.url.startswith(WS_REGISTER_MARKET_URL + "?")
    assert "news_type" not in sent.url
    assert "market_id=aapl-us-vy%2Cmsft-us-vy" in sent.url
    assert "image=1" in sent.url
    assert "apikey=test_key_xxx" in sent.url
    assert not sent.body  # params travel in the query string, not a body


@requires_websocket
def test_websocket_register_market_shared_validation_applies(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    """The shared mutex and sentiment_score rules guard market too."""
    ws = NewsDataApiWebSocket(client)
    with pytest.raises(NewsdataValidationError):
        ws.websocket_register_market(q="a", q_in_title="b")
    with pytest.raises(NewsdataValidationError):
        ws.websocket_register_market(q="a", sentiment_score=50)
    assert len(mocked_responses.calls) == 0


@requires_websocket
def test_websocket_register_market_raw_query(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.post(
        WS_REGISTER_MARKET_URL,
        json={"status": "success", "results": {"registration_id": "abc"}},
        status=200,
    )
    NewsDataApiWebSocket(client).websocket_register_market(
        raw_query="q=earnings&market_id=aapl-us-vy"
    )
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "q=earnings" in sent_url
    assert "market_id=aapl-us-vy" in sent_url


@requires_websocket
@pytest.mark.parametrize(
    ("method", "raw_query", "param"),
    [
        ("websocket_register_market", "q=earnings&category=business", "category"),
        ("websocket_register_market", "q=earnings&region=london", "region"),
        ("websocket_register_market", "news_type=news&q=earnings", "news_type"),
        ("websocket_register_news", "market_id=aapl-us-vy", "market_id"),
        ("websocket_register_news", "news_type=market&q=earnings", "news_type"),
    ],
)
def test_websocket_register_raw_query_takes_only_own_params(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    method: str,
    raw_query: str,
    param: str,
) -> None:
    """Each method's raw_query takes only that method's parameters; no request is sent."""
    with pytest.raises(NewsdataValidationError) as exc_info:
        getattr(NewsDataApiWebSocket(client), method)(raw_query=raw_query)
    assert exc_info.value.param == param
    assert len(mocked_responses.calls) == 0


@requires_websocket
def test_websocket_register_sends_exclude_source_url(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.post(
        WS_REGISTER_NEWS_URL,
        json={"status": "success", "results": {"registration_id": "abc"}},
        status=200,
    )
    NewsDataApiWebSocket(client).websocket_register_news(
        q="pizza", exclude_source_url=["bbc.com", "cnn.com"]
    )
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "exclude_source_url=bbc.com%2Ccnn.com" in sent_url


@requires_websocket
def test_websocket_register_duplicate_409(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    """A duplicate registration raises immediately, carrying the existing id."""
    mocked_responses.post(
        WS_REGISTER_NEWS_URL,
        json={
            "status": "error",
            "results": {
                "message": "already registered",
                "code": "Conflict",
                "registration_id": "existing123",
            },
        },
        status=409,
    )
    with pytest.raises(NewsdataAPIError) as exc_info:
        NewsDataApiWebSocket(client).websocket_register_news(q="pizza")
    assert exc_info.value.status_code == 409
    assert exc_info.value.response_body is not None
    assert (
        exc_info.value.response_body["results"]["registration_id"] == "existing123"
    )
    assert len(mocked_responses.calls) == 1  # 4xx is never retried


@requires_websocket
def test_websocket_register_403_raises_auth(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    """No WebSocket entitlement on the plan -> NewsdataAuthError."""
    mocked_responses.post(WS_REGISTER_NEWS_URL, json={"status": "error"}, status=403)
    with pytest.raises(NewsdataAuthError):
        NewsDataApiWebSocket(client).websocket_register_news(q="pizza")


@requires_websocket
def test_websocket_register_429_exhausts_to_rate_limit(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
    no_sleep: None,
) -> None:
    """429 retries with backoff, then raises."""
    for _ in range(client.max_retries):
        mocked_responses.post(WS_REGISTER_NEWS_URL, json={"status": "error"}, status=429)
    with pytest.raises(NewsdataRateLimitError):
        NewsDataApiWebSocket(client).websocket_register_news(q="pizza")


@requires_websocket
def test_websocket_fetch_returns_queries(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.get(
        WS_FETCH_URL,
        json={
            "status": "success",
            "total_results": 1,
            "results": [
                {
                    "registration_id": "abc123",
                    "active_clients": 2,
                    "last_used": "2026-11-20T10:15:00Z",
                    "stream_type": "news",
                    "query": {"q": "pizza"},
                }
            ],
        },
        status=200,
    )
    response = NewsDataApiWebSocket(client).websocket_fetch()
    assert response["total_results"] == 1
    assert response["results"][0]["registration_id"] == "abc123"
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "apikey=test_key_xxx" in sent_url


@requires_websocket
def test_websocket_delete_sends_registration_id(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.delete(
        WS_DELETE_URL,
        json={
            "status": "success",
            "results": {"message": "deleted", "registration_id": "abc123"},
        },
        status=200,
    )
    response = NewsDataApiWebSocket(client).websocket_delete("abc123")
    assert response["results"]["registration_id"] == "abc123"
    sent_url = mocked_responses.calls[0].request.url
    assert sent_url is not None
    assert "registration_id=abc123" in sent_url


@requires_websocket
def test_websocket_delete_unknown_id_404(
    client: NewsDataApiClient,
    mocked_responses: responses.RequestsMock,
) -> None:
    mocked_responses.delete(WS_DELETE_URL, json={"status": "error"}, status=404)
    with pytest.raises(NewsdataAPIError) as exc_info:
        NewsDataApiWebSocket(client).websocket_delete("nope")
    assert exc_info.value.status_code == 404


@requires_websocket
@pytest.mark.parametrize("bad_id", ["", None, 123])
def test_websocket_delete_rejects_bad_registration_id(
    client: NewsDataApiClient,
    bad_id: object,
) -> None:
    with pytest.raises(NewsdataValidationError) as exc_info:
        NewsDataApiWebSocket(client).websocket_delete(bad_id)  # type: ignore[arg-type]
    assert exc_info.value.param == "registration_id"


# ===========================================================================
# Client.save_to_csv (instance method delegation + folder fallback)
# ===========================================================================


def test_client_save_to_csv_uses_constructor_folder(tmp_path: Path) -> None:
    with NewsDataApiClient("k", folder_path=tmp_path) as c:
        out = c.save_to_csv({"results": [{"a": 1}]}, filename="frominit")
    assert out == tmp_path / "frominit.csv"


def test_client_save_to_csv_call_arg_overrides_constructor(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    with NewsDataApiClient("k", folder_path=tmp_path) as c:
        out = c.save_to_csv({"results": [{"a": 1}]}, folder_path=other, filename="x")
    assert out.parent == other


def test_client_save_to_csv_no_folder_raises(client: NewsDataApiClient) -> None:
    with pytest.raises(ValueError):
        client.save_to_csv({"results": [{"a": 1}]}, filename="x")
