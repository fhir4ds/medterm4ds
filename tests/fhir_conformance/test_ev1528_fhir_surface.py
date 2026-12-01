"""EV1528 SKEPTIC: the FHIR surface reads every request shape without a 500.

A Parameters body or a ValueSet compose block that cannot be read used to
reach the client as a bare ``500 Internal Server Error`` (``text/plain``):
the readers iterated values that are not arrays, keyed a dict on a name that
is not a string, or forwarded a non-URI ``system`` to the URI resolver. Each
such body now answers with the operation's own OperationOutcome.
"""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

SCT = "http://snomed.info/sct"
ICD10CM = "http://hl7.org/fhir/sid/icd-10-cm"
JSON = {"content-type": "application/fhir+json"}


def _parameters(*entries: dict) -> dict:
    return {"resourceType": "Parameters", "parameter": list(entries)}


def _post(client, path: str, body) -> object:
    return client.post(path, content=json.dumps(body).encode(), headers=JSON)


def P(response) -> dict:
    """Out parameters by name; a value[x] parameter maps to {x-kind: value}."""
    out = {}
    for parameter in response.json().get("parameter", []):
        value = {key[5:].lower(): item for key, item in parameter.items() if key.startswith("value")}
        out[parameter["name"]] = value or parameter
    return out


def _outcome(response) -> tuple[int, str, str]:
    payload = response.json()
    return (
        response.status_code,
        payload["resourceType"],
        payload["issue"][0]["diagnostics"] if "issue" in payload else "",
    )


GOOD_SYSTEM = {"name": "system", "valueUri": SCT}
GOOD_CODE = {"name": "code", "valueCode": "73211009"}


class TestParametersBodyBoundary:
    """A Parameters body that cannot be read gets the operation's own 4xx."""

    @pytest.mark.parametrize(
        "path,diagnostic",
        [
            ("/fhir/CodeSystem/$lookup", "system and code are required."),
            ("/fhir/CodeSystem/$validate-code", "system and code are required."),
            ("/fhir/CodeSystem/$subsumes", "system, codeA, and codeB are required."),
            ("/fhir/ValueSet/$expand", "Provide a ValueSet body"),
        ],
    )
    def test_parameter_that_is_not_an_array_reads_as_absent(
        self, fhir_client, path: str, diagnostic: str
    ) -> None:
        body = {"resourceType": "Parameters", "parameter": 5}
        status, resource_type, text = _outcome(_post(fhir_client, path, body))
        assert (status, resource_type) == (400, "OperationOutcome")
        assert diagnostic in text

    def test_null_parameter_on_value_set_validate_code(self, fhir_client) -> None:
        body = {"resourceType": "Parameters", "parameter": None}
        status, resource_type, _ = _outcome(
            _post(fhir_client, "/fhir/ValueSet/$validate-code", body)
        )
        assert (status, resource_type) == (400, "OperationOutcome")

    @pytest.mark.parametrize(
        "path",
        [
            "/fhir/ConceptMap/$translate",
            "/fhir/CodeSystem/$closure?name=q1",
        ],
    )
    def test_parameter_name_that_is_not_a_string(self, fhir_client, path: str) -> None:
        body = _parameters({"name": ["code"], "valueString": "73211009"})
        status, resource_type, _ = _outcome(_post(fhir_client, path, body))
        assert (status, resource_type) == (400, "OperationOutcome")

    @pytest.mark.parametrize(
        "path",
        [
            "/fhir/CodeSystem/$validate-code",
            "/fhir/ValueSet/$validate-code",
            "/fhir/ConceptMap/$translate",
        ],
    )
    def test_codeable_concept_coding_that_is_not_an_array(
        self, fhir_client, path: str
    ) -> None:
        body = _parameters(
            {"name": "codeableConcept", "valueCodeableConcept": {"coding": 5}}
        )
        status, resource_type, _ = _outcome(_post(fhir_client, path, body))
        assert (status, resource_type) == (400, "OperationOutcome")

    @pytest.mark.parametrize(
        "coding",
        [
            {"system": 5, "code": "73211009"},
            {"system": SCT, "code": 5},
        ],
    )
    def test_closure_concept_coding_fields_that_are_not_strings(
        self, fhir_client, coding: dict
    ) -> None:
        body = _parameters(
            {"name": "name", "valueString": "ev1528-shape"},
            {"name": "concept", "valueCoding": coding},
        )
        status, resource_type, text = _outcome(_post(fhir_client, "/fhir/CodeSystem/$closure", body))
        assert (status, resource_type) == (400, "OperationOutcome")
        assert "concept entries present" in text

    @pytest.mark.parametrize(
        "path",
        [
            "/fhir/CodeSystem/$validate-code",
            "/fhir/ValueSet/$validate-code",
            "/fhir/ConceptMap/$translate",
            "/fhir/CodeSystem/$subsumes",
        ],
    )
    def test_coding_fields_that_are_not_strings_are_not_a_coding(
        self, fhir_client, path: str
    ) -> None:
        """Coding.system and Coding.code are strings. A list in their place
        was str()-coerced and looked up as a code nobody sent."""
        name = "codingA" if path.endswith("$subsumes") else "coding"
        body = _parameters(
            {"name": "system", "valueUri": SCT},
            {"name": name, "valueCoding": {"system": SCT, "code": ["73211009"]}},
        )
        status, resource_type, _ = _outcome(_post(fhir_client, path, body))
        assert (status, resource_type) == (400, "OperationOutcome")

    def test_mixed_closure_body_keeps_the_well_formed_concepts(self, fhir_client) -> None:
        body = _parameters(
            {"name": "name", "valueString": "ev1528-mixed"},
            {"name": "concept", "valueCoding": {"system": 5, "code": "73211009"}},
            {"name": "concept", "valueCoding": {"system": SCT, "code": "73211009"}},
        )
        response = _post(fhir_client, "/fhir/CodeSystem/$closure", body)
        assert response.status_code == 200
        assert response.json()["resourceType"] == "Parameters"

    def test_batch_entry_with_an_unreadable_parameters_body_is_a_400_entry(
        self, fhir_client
    ) -> None:
        entry = {
            "request": {"method": "POST", "url": "CodeSystem/$lookup"},
            "resource": {"resourceType": "Parameters", "parameter": 5},
        }
        response = _post(
            fhir_client, "/fhir", {"resourceType": "Bundle", "type": "batch", "entry": [entry]}
        )
        assert response.status_code == 200
        assert response.json()["entry"][0]["response"]["status"] == "400"


class TestComposeSystemBoundary:
    """``compose.include[]``/``exclude[]`` ``system`` values."""

    @pytest.mark.parametrize("system", [5, [SCT], {"uri": SCT}])
    def test_wrong_typed_system_is_refused(self, fhir_client, system) -> None:
        body = {"resourceType": "ValueSet", "compose": {"include": [{"system": system}]}}
        status, resource_type, text = _outcome(
            _post(fhir_client, "/fhir/ValueSet/$expand", body)
        )
        assert (status, resource_type) == (400, "OperationOutcome")
        assert "system must be a string URI" in text

    def test_null_system_reads_as_a_system_less_block(self, fhir_client) -> None:
        body = {
            "resourceType": "ValueSet",
            "compose": {
                "include": [
                    {"system": SCT, "concept": [{"code": "73211009"}]},
                    {"system": None},
                ]
            },
        }
        response = _post(fhir_client, "/fhir/ValueSet/$expand", body)
        assert response.status_code == 200
        expansion = response.json()["expansion"]
        assert expansion["total"] == 1
        assert expansion["contains"][0]["code"] == "73211009"

    @pytest.mark.parametrize(
        "concept",
        [
            {"code": {"a": 1}},
            {"code": ["73211009"]},
            {"code": "73211009", "display": ["Type 2 diabetes mellitus"]},
        ],
    )
    def test_wrong_typed_concept_code_or_display_is_refused(
        self, fhir_client, concept: dict
    ) -> None:
        """A code of the wrong type was str()-coerced into a contains entry
        ("{'a': 1}") and answered 200."""
        body = {
            "resourceType": "ValueSet",
            "compose": {"include": [{"system": SCT, "concept": [concept]}]},
        }
        status, resource_type, text = _outcome(
            _post(fhir_client, "/fhir/ValueSet/$expand", body)
        )
        assert (status, resource_type) == (400, "OperationOutcome")
        assert "must be a non-empty string" in text or "must be a string" in text

    def test_wrong_typed_excluded_code_is_refused(self, fhir_client) -> None:
        body = {
            "resourceType": "ValueSet",
            "compose": {
                "include": [{"system": SCT, "concept": [{"code": "73211009"}]}],
                "exclude": [{"system": SCT, "concept": [{"code": 73211009}]}],
            },
        }
        status, resource_type, text = _outcome(
            _post(fhir_client, "/fhir/ValueSet/$expand", body)
        )
        assert (status, resource_type) == (400, "OperationOutcome")
        assert "must be a non-empty string" in text

    def test_exclude_system_of_the_wrong_type_is_refused(self, fhir_client) -> None:
        body = {
            "resourceType": "ValueSet",
            "compose": {
                "include": [{"system": SCT, "concept": [{"code": "73211009"}]}],
                "exclude": [{"system": 5}],
            },
        }
        status, resource_type, text = _outcome(
            _post(fhir_client, "/fhir/ValueSet/$expand", body)
        )
        assert (status, resource_type) == (400, "OperationOutcome")
        assert "system must be a string URI" in text


# ---------------------------------------------------------------------------
# Advertised service address
# ---------------------------------------------------------------------------


@contextmanager
def _endpoint_env(monkeypatch, **env: str | None):
    """Run the FHIR facade under the given endpoint variables (None = unset)."""
    from starlette.testclient import TestClient

    from medterm4ds.apps.fhir_api import create_fhir_app

    names = ("MEDTERM4DS_API_HOST", "MEDTERM4DS_API_SCHEME", "MEDTERM4DS_FHIR_API_PORT")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        if value is not None:
            monkeypatch.setenv(name, value)
    app = create_fhir_app(_settings())
    with TestClient(app) as client:
        yield client


_CONF_DB: list[Path] = []


def _settings():
    return _settings_for(_conf_db_path())


def _settings_for(db_path: Path):
    from medterm4ds.apps.fhir_api import FhirApiSettings

    return FhirApiSettings(
        db_path=db_path,
        memory_profile="low",
        search_index_dir=str(db_path.parent / "no_index"),
        prepare_cache=False,
    )


def _conf_db_path() -> Path:
    """One conformance database per test module (built on first use)."""
    from .conftest import _make_conformance_db

    if not _CONF_DB:
        directory = Path(tempfile.mkdtemp(prefix="ev1528-"))
        _make_conformance_db(directory / "umls.duckdb")
        _CONF_DB.append(directory / "umls.duckdb")
    return _CONF_DB[0]


def _advertised(client, headers: dict | None = None) -> tuple[str, str]:
    """(CapabilityStatement.implementation.url, TerminologyCapabilities.url)."""
    statement = client.get("/fhir/metadata", headers=headers)
    capabilities = client.get("/fhir/metadata?mode=terminology", headers=headers)
    assert (statement.status_code, capabilities.status_code) == (200, 200), (
        statement.text[:200],
        capabilities.text[:200],
    )
    return (
        statement.json()["implementation"]["url"],
        capabilities.json()["url"],
    )


class TestAdvertisedServiceAddress:
    """The address a client reads off the server is the FHIR base it can call."""

    def test_named_host_advertises_the_fhir_service_base(self, monkeypatch) -> None:
        with _endpoint_env(
            monkeypatch,
            MEDTERM4DS_API_HOST="https://fhir.example.com",
            MEDTERM4DS_FHIR_API_PORT="443",
        ) as client:
            assert _advertised(client) == (
                "https://fhir.example.com:443/fhir",
                "https://fhir.example.com:443/fhir/metadata?mode=terminology",
            )

    def test_wildcard_bind_host_advertises_the_request_address(self, monkeypatch) -> None:
        """A host bound to 0.0.0.0 (HF Spaces) has no address a client can call."""
        with _endpoint_env(
            monkeypatch, MEDTERM4DS_API_HOST="0.0.0.0", MEDTERM4DS_FHIR_API_PORT="7860"
        ) as client:
            root = _advertised(
                client,
                {"host": "terms-demo.hf.space", "x-forwarded-proto": "https"},
            )[0]
        assert root == "https://terms-demo.hf.space/fhir"

    def test_proxy_headers_name_the_public_address(self, monkeypatch) -> None:
        with _endpoint_env(monkeypatch) as client:
            behind_proxy = _advertised(
                client,
                {"x-forwarded-proto": "https", "x-forwarded-host": "proxy.example.org"},
            )[0]
            direct = _advertised(client)[0]
        assert behind_proxy == "https://proxy.example.org/fhir"
        assert direct == "http://testserver/fhir"

    def test_port_alone_keeps_the_loopback_address(self, monkeypatch) -> None:
        with _endpoint_env(monkeypatch, MEDTERM4DS_FHIR_API_PORT="9001") as client:
            assert _advertised(client)[0] == "http://127.0.0.1:9001/fhir"

    def test_https_address_without_a_port_variable_is_used_as_written(self, monkeypatch) -> None:
        """The server's default port is not an https port: appending it named
        an address no client could call."""
        with _endpoint_env(monkeypatch, MEDTERM4DS_API_HOST="https://fhir.example.org") as client:
            assert _advertised(client) == (
                "https://fhir.example.org/fhir",
                "https://fhir.example.org/fhir/metadata?mode=terminology",
            )

    def test_path_prefix_stays_after_the_port(self, monkeypatch) -> None:
        with _endpoint_env(
            monkeypatch, MEDTERM4DS_API_HOST="example.org/terminology/", MEDTERM4DS_FHIR_API_PORT="8001"
        ) as client:
            assert _advertised(client)[0] == "http://example.org:8001/terminology/fhir"

    @pytest.mark.parametrize(
        "host",
        [
            "https://user:pw@fhir.example.org",
            "https://",
            "ftp://fhir.example.org",
            "fhir.example.org?x=1",
            "fhir.example.org#frag",
            "fhir.example.org ",
            "fhir.example.org:99999",
        ],
    )
    def test_unusable_host_is_an_operator_error(
        self, monkeypatch, host: str
    ) -> None:
        with _endpoint_env(monkeypatch, MEDTERM4DS_API_HOST=host) as client:
            status, resource_type, text = _outcome(client.get("/fhir/metadata"))
        assert (status, resource_type) == (500, "OperationOutcome")
        assert "MEDTERM4DS_API_HOST" in text
        assert "pw" not in text

    @pytest.mark.parametrize("port", ["abc", "8001.0", "0", "65536", "-1"])
    def test_unusable_port_is_one_named_error_everywhere(
        self, monkeypatch, port: str
    ) -> None:
        """The same error from the port reader, startup and the bind call."""
        from starlette.testclient import TestClient

        from medterm4ds.apps import fhir_api

        monkeypatch.setenv("MEDTERM4DS_FHIR_API_PORT", port)
        with pytest.raises(ValueError, match="MEDTERM4DS_FHIR_API_PORT"):
            fhir_api.fhir_api_port()
        with pytest.raises(ValueError, match="MEDTERM4DS_FHIR_API_PORT"):
            fhir_api.main()
        app = fhir_api.create_fhir_app(_settings())
        with pytest.raises(ValueError, match="MEDTERM4DS_FHIR_API_PORT"), TestClient(app):
            pass

    def test_port_parser_reads_the_default_and_the_value(self, monkeypatch) -> None:
        from medterm4ds.apps.fhir_api import DEFAULT_PORT, fhir_api_port

        monkeypatch.delenv("MEDTERM4DS_FHIR_API_PORT", raising=False)
        assert fhir_api_port() == DEFAULT_PORT
        monkeypatch.setenv("MEDTERM4DS_FHIR_API_PORT", " 8001 ")
        assert fhir_api_port() == 8001


# ---------------------------------------------------------------------------
# Request-body limits
# ---------------------------------------------------------------------------


def _lookup_entry() -> dict:
    return {
        "request": {
            "method": "GET",
            "url": f"/fhir/CodeSystem/$lookup?system={SCT}&code=73211009",
        },
    }


class TestBodyLimits:
    """A body the server will not read is refused before any handler runs."""

    @pytest.mark.parametrize(
        "media_type",
        [
            "text/plain",
            "application/fhir+xml",
            "application/xml",
            "text/xml",
            "application/x-www-form-urlencoded",
            "multipart/form-data; boundary=x",
            "application/octet-stream",
        ],
    )
    def test_non_json_body_is_an_unsupported_media_type(
        self, fhir_client, media_type: str
    ) -> None:
        response = fhir_client.post(
            "/fhir/CodeSystem/$lookup",
            content=b'{"resourceType": "Parameters"}',
            headers={"content-type": media_type},
        )
        status, resource_type, text = _outcome(response)
        assert (status, resource_type) == (415, "OperationOutcome")
        assert "Unsupported Media Type" in text
        assert media_type.split(";")[0] in text

    def test_unsupported_media_type_honours_the_negotiated_format(
        self, fhir_client
    ) -> None:
        response = fhir_client.post(
            "/fhir/CodeSystem/$lookup",
            content=b"<Parameters/>",
            headers={"content-type": "application/fhir+xml", "accept": "application/fhir+xml"},
        )
        assert response.status_code == 415
        assert response.headers["content-type"].startswith("application/fhir+xml")
        assert "OperationOutcome" in response.text

    @pytest.mark.parametrize("with_length", [True, False])
    def test_oversized_body_is_refused(self, fhir_client, with_length: bool) -> None:
        from medterm4ds.apps._request_limits import MAX_REQUEST_BODY_BYTES

        head = b'{"resourceType": "Parameters", "parameter": [{"name": "display", "valueString": "'
        pad = b"a" * MAX_REQUEST_BODY_BYTES
        tail = b'"}]}'
        if with_length:
            response = fhir_client.post(
                "/fhir/CodeSystem/$lookup", content=head + pad + tail, headers=JSON
            )
        else:
            response = asyncio.run(
                _post_streamed(fhir_client.app, [head, pad, tail])
            )
        text = response.json()["issue"][0]["diagnostics"]
        assert response.status_code == 413
        assert str(MAX_REQUEST_BODY_BYTES) in text

    def test_body_within_the_limit_reaches_the_operation(self, fhir_client) -> None:
        from medterm4ds.apps._request_limits import MAX_REQUEST_BODY_BYTES

        body = _parameters(GOOD_SYSTEM, GOOD_CODE)
        assert len(json.dumps(body)) < MAX_REQUEST_BODY_BYTES
        response = _post(fhir_client, "/fhir/CodeSystem/$lookup", body)
        assert (response.status_code, response.json()["resourceType"]) == (200, "Parameters")

    def test_batch_over_the_entry_cap_is_refused(self, fhir_client) -> None:
        bundle = {"resourceType": "Bundle", "type": "batch", "entry": [_lookup_entry()] * 1001}
        status, resource_type, text = _outcome(_post(fhir_client, "/fhir", bundle))
        assert (status, resource_type) == (413, "OperationOutcome")
        assert "1001" in text and "1000" in text

    def test_batch_at_the_entry_cap_is_processed(self, fhir_client) -> None:
        bundle = {"resourceType": "Bundle", "type": "batch", "entry": [_lookup_entry()] * 1000}
        response = _post(fhir_client, "/fhir", bundle)
        assert (response.status_code, response.json()["resourceType"]) == (200, "Bundle")
        assert [e["response"]["status"] for e in response.json()["entry"]][:1] == ["200"]
        assert len(response.json()["entry"]) == 1000

    def test_rest_facade_refuses_a_streamed_body_and_a_form_body(self) -> None:
        """The facade checked Content-Length alone: a body sent without one
        was parsed whole, and a body in a format the facade does not read was
        answered 422 as if it were a malformed object."""
        import httpx
        from starlette.testclient import TestClient

        from medterm4ds.apps import api as rest_api
        from medterm4ds.apps._request_limits import MAX_REQUEST_BODY_BYTES

        app = rest_api.create_app(rest_api.ApiSettings(db_path=Path("unused.duckdb")))

        async def stream():
            yield b"a" * (MAX_REQUEST_BODY_BYTES + 1)

        async def post_streamed():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                return await client.post("/lookup", content=stream(), headers=JSON)

        response = asyncio.run(post_streamed())
        assert response.status_code == 413
        assert str(MAX_REQUEST_BODY_BYTES) in response.json()["detail"]
        form = TestClient(app).post(
            "/lookup",
            content=b"a=b",
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        assert form.status_code == 415
        assert "Unsupported Media Type" in form.json()["detail"]

    @pytest.mark.parametrize("value", ["abc", "0", "70000"])
    def test_rest_facade_port_is_one_named_error_too(self, monkeypatch, value: str) -> None:
        """The facade's entry point converted its port with a bare int(): the
        same mistake the FHIR surface reports in one named message was a
        traceback here."""
        from medterm4ds.apps import api as rest_api

        monkeypatch.setenv("MEDTERM4DS_API_PORT", value)
        with pytest.raises(
            ValueError, match=r"MEDTERM4DS_API_PORT must be an integer between 1 and 65535"
        ):
            rest_api.main()

    def test_rest_facade_shares_the_limit(self) -> None:
        pytest.importorskip("fastapi")
        from medterm4ds.apps import _request_limits
        from medterm4ds.apps import api as rest_api

        assert rest_api.MAX_REQUEST_BODY_BYTES is _request_limits.MAX_REQUEST_BODY_BYTES


async def _post_streamed(app, chunks: list[bytes]):
    """POST a body in chunks, so no Content-Length is sent."""
    import httpx

    async def stream():
        for chunk in chunks:
            yield chunk

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.post(
            "/fhir/CodeSystem/$lookup", content=stream(), headers=JSON
        )


# ---------------------------------------------------------------------------
# Validation diagnostics
# ---------------------------------------------------------------------------


class TestBodyDiagnostics:
    """A body that fails validation is named as the body, not as a parameter."""

    def test_missing_body(self, fhir_client) -> None:
        status, resource_type, text = _outcome(
            fhir_client.post("/fhir/CodeSystem/$lookup", headers=JSON)
        )
        assert (status, resource_type) == (422, "OperationOutcome")
        assert "Request body is required" in text

    @pytest.mark.parametrize("content", [b'{"resourceType": ', b"{42}", b"[1, 2]", b'"x"'])
    def test_unreadable_json_body(self, fhir_client, content: bytes) -> None:
        status, resource_type, text = _outcome(
            fhir_client.post("/fhir/CodeSystem/$lookup", content=content, headers=JSON)
        )
        assert (status, resource_type) == (422, "OperationOutcome")
        assert text.startswith("Request body")
        assert "Parameter" not in text

    def test_unterminated_json_names_the_parser_error(self, fhir_client) -> None:
        """The parser's reason, not the byte offset at which it gave up."""
        status, resource_type, text = _outcome(
            fhir_client.post("/fhir/CodeSystem/$lookup", content=b'{"resourceType": ', headers=JSON)
        )
        assert (status, resource_type) == (422, "OperationOutcome")
        assert text.startswith("Request body is not valid JSON: ")

    def test_missing_query_parameter_keeps_its_name(self, fhir_client) -> None:
        status, resource_type, text = _outcome(fhir_client.get("/fhir/CodeSystem/$lookup"))
        assert (status, resource_type) == (422, "OperationOutcome")
        assert "Parameter 'system'" in text


class TestFormatParameterWithMediaTypeParameters:
    """Media-type parameters on ``_format`` are ignored, as they are on ``Accept``."""

    @pytest.mark.parametrize(
        "fmt,xml",
        [
            ("application/fhir+xml; fhirVersion=4.0", True),
            ("application/fhir+xml;charset=UTF-8", True),
            ("application/xml; charset=utf-8", True),
            ("xml", True),
            ("application/fhir+json; fhirVersion=4.0", False),
            ("json", False),
        ],
    )
    def test_format(self, fhir_client, fmt: str, xml: bool) -> None:
        response = fhir_client.get("/fhir/metadata", params={"_format": fmt})
        assert response.status_code == 200
        assert ("xml" in response.headers["content-type"]) is xml, (
            fmt,
            response.headers["content-type"],
        )

    def test_accept_with_a_media_type_parameter(self, fhir_client) -> None:
        response = fhir_client.get(
            "/fhir/metadata", headers={"accept": "application/fhir+xml; fhirVersion=4.0"}
        )
        assert "xml" in response.headers["content-type"]


# ---------------------------------------------------------------------------
# Catch-all diagnostics
# ---------------------------------------------------------------------------


class TestCatchAllDiagnostics:
    """An unknown path is described by what is served, in bounded words."""

    def test_metadata_with_a_trailing_slash_points_to_the_route(self, fhir_client) -> None:
        status, resource_type, text = _outcome(fhir_client.get("/fhir/metadata/"))
        assert (status, resource_type) == (404, "OperationOutcome")
        assert "/fhir/metadata" in text
        assert "not supported" not in text

    @pytest.mark.parametrize(
        "path,method",
        [
            ("/fhir/CodeSystem/$lookup/", "post"),
            ("/fhir/CodeSystem/$translate", "post"),
            ("/fhir/ValueSet/$nothing", "post"),
        ],
    )
    def test_known_type_without_a_route_is_pointed_to_its_operations(
        self, fhir_client, path: str, method: str
    ) -> None:
        response = getattr(fhir_client, method)(path, content=b"{}", headers=JSON)
        status, resource_type, text = _outcome(response)
        assert (status, resource_type) == (405, "OperationOutcome")
        assert "/fhir/CodeSystem/$" in text or "/fhir/" in text
        assert "is not supported by this" not in text

    def test_long_resource_type_is_bounded(self, fhir_client) -> None:
        resource_type = "A" * 5000
        status, resource_type_, text = _outcome(fhir_client.get(f"/fhir/{resource_type}/1"))
        assert (status, resource_type_) == (404, "OperationOutcome")
        assert len(text) < 400
        assert "5000" in text
        assert "A" * 100 not in text

    def test_unknown_type_keeps_its_sentence(self, fhir_client) -> None:
        status, _, text = _outcome(fhir_client.get("/fhir/Patient/123"))
        assert status == 404
        assert "Resource type 'Patient' is not supported by this" in text


# ---------------------------------------------------------------------------
# CapabilityStatement search parameters
# ---------------------------------------------------------------------------

_SEARCH_PARAMETER_DEFINITIONS = {
    "url": "http://hl7.org/fhir/SearchParameter/conformance-url",
    "version": "http://hl7.org/fhir/SearchParameter/conformance-version",
    "name": "http://hl7.org/fhir/SearchParameter/conformance-name",
    "title": "http://hl7.org/fhir/SearchParameter/conformance-title",
    "status": "http://hl7.org/fhir/SearchParameter/conformance-status",
}


class TestSearchParameterDefinition:
    def test_every_advertised_search_parameter_names_its_definition(
        self, fhir_client
    ) -> None:
        resources = fhir_client.get("/fhir/metadata").json()["rest"][0]["resource"]
        assert {r["type"] for r in resources} == {"CodeSystem", "ValueSet", "ConceptMap"}
        for resource in resources:
            advertised = {p["name"]: p.get("definition") for p in resource["searchParam"]}
            assert advertised == _SEARCH_PARAMETER_DEFINITIONS, resource["type"]


# ---------------------------------------------------------------------------
# Subsumption advertisement
# ---------------------------------------------------------------------------


def _subsumption_uris(capabilities: dict) -> set[str]:
    return {entry["uri"] for entry in capabilities["codeSystem"] if entry.get("subsumption")}


class TestSubsumptionAdvertisement:
    """Subsumption is promised for a code system only when the database has its hierarchy."""

    def test_live_advertisement_follows_the_database(self, fhir_client) -> None:
        capabilities = fhir_client.get("/fhir/metadata?mode=terminology").json()
        flagged = _subsumption_uris(capabilities)
        assert SCT in flagged
        assert {ICD10CM, "http://loinc.org", "http://www.ama-assn.org/go/cpt"} - flagged

    def test_engine_reports_whether_a_source_has_hierarchy(self, fhir_client) -> None:
        engine = fhir_client.app.state.engine
        assert engine.has_hierarchy("SNOMEDCT_US") is True
        assert engine.has_hierarchy("HCPCS") is False
        assert engine.has_hierarchy("CVX") is False
        assert engine.has_hierarchy("NO_SUCH_SAB") is False

    @pytest.mark.parametrize(
        "source,uri",
        [
            ("RXNORM", "http://www.nlm.nih.gov/research/umls/rxnorm"),
            ("ICD10CM", "http://hl7.org/fhir/sid/icd-10-cm"),
            ("LNC", "http://loinc.org"),
            ("HCPCS", "http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets"),
        ],
    )
    def test_a_system_is_promised_once_its_rows_are_present(
        self, monkeypatch, source: str, uri: str
    ) -> None:
        import duckdb
        from starlette.testclient import TestClient

        from medterm4ds.apps.fhir_api import create_fhir_app

        monkeypatch.delenv("MEDTERM4DS_API_HOST", raising=False)
        monkeypatch.delenv("MEDTERM4DS_FHIR_API_PORT", raising=False)
        directory = Path(tempfile.mkdtemp(prefix="ev1528-hier-"))
        db_path = directory / "umls.duckdb"
        from .conftest import _make_conformance_db

        _make_conformance_db(db_path)
        con = duckdb.connect(str(db_path))
        parent = con.execute(
            "SELECT AUI FROM mrconso WHERE SAB = ? LIMIT 1", [source]
        ).fetchone()
        assert parent is not None, source
        con.execute(
            "INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)",
            [f"{source}-CHILD", "PT", "Child concept", f"A{source}CHILD", "N", source, "C9999999"],
        )
        con.execute(
            "INSERT INTO mrrel VALUES (?, ?, ?, ?)",
            [f"A{source}CHILD", parent[0], "isa", "PAR"],
        )
        con.close()
        app = create_fhir_app(_settings_for(db_path))
        with TestClient(app) as client:
            promised = _subsumption_uris(
                client.get("/fhir/metadata?mode=terminology").json()
            )
            again = _subsumption_uris(
                client.get("/fhir/metadata?mode=terminology").json()
            )
        assert uri in promised
        assert promised == again == {
            "http://snomed.info/sct",
            uri,
        }

    def test_prepared_tables_answer_first(self) -> None:
        """With mt4ds.walk_edges built, the answer reads that table."""
        import duckdb

        from medterm4ds.core.config import local_duckdb_config
        from medterm4ds.engines.duckdb import LocalDuckDBEngine

        directory = Path(tempfile.mkdtemp(prefix="ev1528-prepared-"))
        db_path = directory / "umls.duckdb"
        from .conftest import _make_conformance_db

        _make_conformance_db(db_path)
        con = duckdb.connect(str(db_path))
        con.execute(
            "INSERT INTO mrconso VALUES (?, ?, ?, ?, ?, ?, ?)",
            ["HCPCS-CHILD", "PT", "Child concept", "AHCPCSCHILD", "N", "HCPCS", "C9999999"],
        )
        # The HCPCS strategy reads PAR rows that carry no RELA.
        con.execute(
            "INSERT INTO mrrel VALUES (?, ?, ?, ?)",
            ["AHCPCSCHILD", "AJ0570", None, "PAR"],
        )
        from medterm4ds.engines.duckdb.prepared import prepare_mt4ds_schema

        prepare_mt4ds_schema(con, replace=True)
        engine = LocalDuckDBEngine(con, config=local_duckdb_config("low"))
        try:
            assert con.execute(
                "SELECT count(*) FROM mt4ds.walk_edges WHERE source IN ('HCPCS', 'SNOMEDCT_US')"
            ).fetchone()[0] == 2
            assert engine.has_hierarchy("HCPCS") is True
            assert engine.has_hierarchy("CVX") is False
        finally:
            con.close()

        con = duckdb.connect(str(db_path))
        engine = LocalDuckDBEngine(con, config=local_duckdb_config("low"))
        try:
            # No prepared tables here: the raw relationship table answers.
            assert engine.has_hierarchy("HCPCS") is True
            assert engine.has_hierarchy("CVX") is False
        finally:
            con.close()

    def test_builder_keeps_the_static_rule_unless_the_database_is_known(self) -> None:
        from medterm4ds.engines.fhir.responses import build_terminology_capabilities

        assert ICD10CM in _subsumption_uris(build_terminology_capabilities())
        known = build_terminology_capabilities(subsumption_sources=frozenset({"SNOMEDCT_US"}))
        assert _subsumption_uris(known) == {SCT}
        assert "subsumption" not in known["codeSystem"][0] or known["codeSystem"][0]["uri"] == SCT


# ---------------------------------------------------------------------------
# Lateral combinations
# ---------------------------------------------------------------------------

LNC = "http://loinc.org"


class TestValueSetValidateCodeImplicitUrl:
    """`$validate-code` scopes membership by the implicit value set URLs `$expand` resolves."""

    def _result(self, fhir_client, **params) -> object:
        response = fhir_client.get("/fhir/ValueSet/$validate-code", params=params)
        assert (response.status_code, response.json()["resourceType"]) == (200, "Parameters"), response.text[:200]
        return P(response)["result"]["boolean"]

    def test_whole_system_url_of_the_code_system(self, fhir_client) -> None:
        """`<system>/vs` names all codes of the system (was: "Unknown root concept 'vs'")."""
        assert self._result(fhir_client, url=f"{SCT}/vs", system=SCT, code="73211009") is True

    def test_code_of_another_system_is_not_a_member(self, fhir_client) -> None:
        assert self._result(fhir_client, url=f"{ICD10CM}/vs", system=SCT, code="73211009") is False

    def test_whole_system_url_for_a_non_snomed_system(self, fhir_client) -> None:
        assert self._result(fhir_client, url=f"{LNC}/vs", system=LNC, code="2160-0") is True

    def test_trailing_slash_and_unknown_code(self, fhir_client) -> None:
        assert self._result(fhir_client, url=f"{SCT}/vs/", system=SCT, code="nope") is False

    def test_unrecognized_url_is_still_refused(self, fhir_client) -> None:
        response = fhir_client.get(
            "/fhir/ValueSet/$validate-code",
            params={"url": "http://example.org/vs", "system": SCT, "code": "73211009"},
        )
        assert (response.status_code, "Unresolvable ValueSet url" in response.text) == (400, True)

    def test_intensional_form_is_unchanged(self, fhir_client) -> None:
        url = f"{SCT}/73211009?fhir_vs=isa"
        assert self._result(fhir_client, url=url, system=SCT, code="44054006") is True
        assert self._result(fhir_client, url=url, system=SCT, code="nope") is False


class TestForwardedHost:
    """Only an authority is taken from X-Forwarded-Host."""

    @pytest.mark.parametrize(
        "value",
        [
            "https://evil.example.org/x",
            "user:pw@evil.example.org",
            "evil.example.org:abc",
            "evil .example.org",
            "evil.example.org?x=1",
        ],
    )
    def test_anything_else_is_ignored(self, fhir_client, value: str) -> None:
        advertised = fhir_client.get(
            "/fhir/metadata", headers={"x-forwarded-host": value}
        ).json()["implementation"]["url"]
        assert advertised == "http://testserver/fhir", value

    @pytest.mark.parametrize(
        "value,advertised",
        [
            ("APP.Example.ORG:8443", "http://app.example.org:8443/fhir"),
            ("[::1]:9001", "http://[::1]:9001/fhir"),
            ("app.example.org, proxy.internal", "http://app.example.org/fhir"),
            ("app.example.org:", "http://app.example.org/fhir"),
        ],
    )
    def test_an_authority_is_advertised(
        self, fhir_client, value: str, advertised: str
    ) -> None:
        body = fhir_client.get(
            "/fhir/metadata", headers={"x-forwarded-host": value}
        ).json()
        assert body["implementation"]["url"] == advertised, value




class TestMethodNotAllowedOutcome:
    """A method the path does not serve is a not-supported outcome that names what it serves."""

    def test_router_405(self, fhir_client) -> None:
        response = fhir_client.delete("/fhir/CodeSystem/abc")
        issue = response.json()["issue"][0]
        assert (response.status_code, issue["code"]) == (405, "not-supported")
        assert "DELETE" in issue["diagnostics"] and "GET" in issue["diagnostics"]
        assert response.headers["allow"] == "GET"

    def test_in_xml(self, fhir_client) -> None:
        response = fhir_client.put("/fhir/metadata", headers={"accept": "application/fhir+xml"})
        assert (response.status_code, response.headers["content-type"].startswith("application/fhir+xml")) == (405, True)
        assert "not-supported" in response.text and "PUT" in response.text

    def test_explicit_read_only_handler_is_unchanged(self, fhir_client) -> None:
        response = fhir_client.post("/fhir/Patient", content=b"{}", headers=JSON)
        assert (response.status_code, response.json()["issue"][0]["code"]) == (405, "not-supported")
