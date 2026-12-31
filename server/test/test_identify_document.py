"""
test_identify_document.py - Tests for POST /api/identify-document/<document_id>.

R1..R6 refer to the security requirements listed in API.md.
"""
import http.client
import io
import uuid
from urllib.parse import urlsplit

import requests

METHOD = "HMAC-Signed"
KEY = "identify-test-key"


# ---------- helpers ----------

def _create_version(base_url, headers, document_id, secret):
    """Create a watermarked version. Returns (version info, PDF bytes)."""
    recipient = f"recipient-{uuid.uuid4().hex}"
    resp = requests.post(
        f"{base_url}/api/create-watermark/{document_id}",
        headers=headers,
        json={
            "method": METHOD,
            "position": "na",
            "key": KEY,
            "secret": secret,
            "intended_for": recipient,
        },
    )
    assert resp.status_code == 201, resp.text
    version = resp.json()
    pdf = requests.get(f"{base_url}/api/get-version/{version['link']}")
    assert pdf.status_code == 200, pdf.text
    return {"versionid": version["id"], "intended_for": recipient}, pdf.content


def _identify(base_url, headers, document_id, pdf, method=METHOD, key=KEY):
    """Call the route. Pass None for pdf, method or key to leave it out."""
    data = {k: v for k, v in (("method", method), ("key", key)) if v is not None}
    files = None
    if pdf is not None:
        files = {"file": ("leaked copy.pdf", io.BytesIO(pdf), "application/pdf")}
    return requests.post(
        f"{base_url}/api/identify-document/{document_id}",
        headers=headers,
        data=data,
        files=files,
    )


def _assert_error(resp, status):
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body) == {"error"}
    assert isinstance(body["error"], str)


def _second_user_headers(base_url):
    run_id = uuid.uuid4().hex[:8]
    email, password = f"other_{run_id}@example.com", "TestPassword123!"
    resp = requests.post(
        f"{base_url}/api/create-user",
        json={"email": email, "login": f"other_{run_id}", "password": password},
    )
    assert resp.status_code == 201, resp.text
    resp = requests.post(
        f"{base_url}/api/login", json={"email": email, "password": password}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


# ---------- the route works ----------

def test_identify_returns_the_right_version(base_url, auth_headers, uploaded_document):
    first, first_pdf = _create_version(base_url, auth_headers, uploaded_document, "secret-one")
    _create_version(base_url, auth_headers, uploaded_document, "secret-two")

    resp = _identify(base_url, auth_headers, uploaded_document, first_pdf)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "documentid": uploaded_document,
        "method": METHOD,
        "secret": "secret-one",
        "matches": [first],
    }


def test_identify_returns_all_versions_with_the_same_secret(
    base_url, auth_headers, uploaded_document
):
    first, pdf = _create_version(base_url, auth_headers, uploaded_document, "shared")
    second, _ = _create_version(base_url, auth_headers, uploaded_document, "shared")

    resp = _identify(base_url, auth_headers, uploaded_document, pdf)

    assert resp.status_code == 200, resp.text
    found = {m["versionid"] for m in resp.json()["matches"]}
    assert found == {first["versionid"], second["versionid"]}


def test_identify_compares_secrets_exactly(base_url, auth_headers, uploaded_document):
    upper, pdf = _create_version(base_url, auth_headers, uploaded_document, "CaseSecret")
    _create_version(base_url, auth_headers, uploaded_document, "casesecret")

    resp = _identify(base_url, auth_headers, uploaded_document, pdf)

    assert resp.status_code == 200, resp.text
    assert resp.json()["matches"] == [upper]


def test_identify_no_match_returns_empty_list(base_url, auth_headers, uploaded_document):
    _, pdf = _create_version(base_url, auth_headers, uploaded_document, "no-match")
    # The same user uploads a second document, which has no versions.
    upload = requests.post(
        f"{base_url}/api/upload-document",
        headers=auth_headers,
        files={"file": ("second.pdf", io.BytesIO(pdf), "application/pdf")},
    )
    assert upload.status_code == 201, upload.text

    resp = _identify(base_url, auth_headers, upload.json()["id"], pdf)

    assert resp.status_code == 200, resp.text
    assert resp.json()["secret"] == "no-match"
    assert resp.json()["matches"] == []


# ---------- API contract errors ----------

def test_identify_unknown_method_returns_405(base_url, auth_headers, uploaded_document):
    _, pdf = _create_version(base_url, auth_headers, uploaded_document, "s")
    resp = _identify(base_url, auth_headers, uploaded_document, pdf, method="no-such-method")
    _assert_error(resp, 405)


def test_identify_missing_method_or_key(base_url, auth_headers, uploaded_document):
    _, pdf = _create_version(base_url, auth_headers, uploaded_document, "s")
    _assert_error(_identify(base_url, auth_headers, uploaded_document, pdf, method=None), 400)
    _assert_error(_identify(base_url, auth_headers, uploaded_document, pdf, key=None), 400)


# ---------- R1: authentication ----------

def test_r1_identify_requires_login(base_url, uploaded_document):
    pdf = b"%PDF-1.4\n%%EOF"
    _assert_error(_identify(base_url, {}, uploaded_document, pdf), 401)
    fake = {"Authorization": "Bearer not-a-real-token"}
    _assert_error(_identify(base_url, fake, uploaded_document, pdf), 401)


# ---------- R2: ownership ----------

def test_r2_other_users_document_looks_nonexistent(base_url, auth_headers, uploaded_document):
    _, pdf = _create_version(base_url, auth_headers, uploaded_document, "private")
    other = _second_user_headers(base_url)

    not_owned = _identify(base_url, other, uploaded_document, pdf)
    missing = _identify(base_url, other, 2147483647, pdf)

    _assert_error(not_owned, 404)
    _assert_error(missing, 404)
    assert not_owned.json() == missing.json()


# ---------- R3: file checks ----------

def test_r3_rejects_missing_empty_and_non_pdf(base_url, auth_headers, uploaded_document):
    for bad_file in (None, b"", b"just some text, not a PDF"):
        _assert_error(_identify(base_url, auth_headers, uploaded_document, bad_file), 400)


def test_r3_rejects_too_large_file_with_json(base_url, auth_headers, uploaded_document):
    # Announce a 51 MB body without sending it: the server must refuse from
    # the header alone, so the test stays fast.
    url = urlsplit(base_url)
    conn = http.client.HTTPConnection(url.hostname, url.port or 80, timeout=30)
    try:
        conn.putrequest("POST", f"/api/identify-document/{uploaded_document}")
        conn.putheader("Authorization", auth_headers["Authorization"])
        conn.putheader("Content-Type", "multipart/form-data; boundary=test")
        conn.putheader("Content-Length", str(51 * 1024 * 1024))
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 413
        assert "application/json" in resp.getheader("Content-Type", "")
        assert b'"error"' in resp.read()
    finally:
        conn.close()


# ---------- R4: unreadable watermark ----------

def test_r4_broken_pdf_and_wrong_key_do_not_crash(base_url, auth_headers, uploaded_document):
    _, pdf = _create_version(base_url, auth_headers, uploaded_document, "s")
    broken = b"%PDF-1.4\n\x00\xff this is not really a PDF"

    _assert_error(_identify(base_url, auth_headers, uploaded_document, broken), 400)
    _assert_error(
        _identify(base_url, auth_headers, uploaded_document, pdf, key="wrong-key"), 400
    )


# ---------- R5: error messages ----------

def test_r5_errors_do_not_leak_details(base_url, auth_headers, uploaded_document):
    _, pdf = _create_version(base_url, auth_headers, uploaded_document, "hidden-secret")
    wrong_key = "my-private-wrong-key"

    resp = _identify(base_url, auth_headers, uploaded_document, pdf, key=wrong_key)

    _assert_error(resp, 400)
    # The fixed message proves that no exception text is included.
    assert resp.json()["error"] == "could not read a watermark from this file"
    assert wrong_key not in resp.text
    assert "hidden-secret" not in resp.text


# ---------- R6: the upload is not stored ----------

def test_r6_identify_does_not_create_a_document(base_url, auth_headers, uploaded_document):
    _, pdf = _create_version(base_url, auth_headers, uploaded_document, "s")

    def documents():
        resp = requests.get(f"{base_url}/api/list-documents", headers=auth_headers)
        assert resp.status_code == 200, resp.text
        return resp.json()

    before = documents()
    assert _identify(base_url, auth_headers, uploaded_document, pdf).status_code == 200
    assert documents() == before
