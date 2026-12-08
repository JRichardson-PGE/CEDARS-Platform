"""Screenshots sent with feedback: the button on every page, the image checked and kept with the request (the text a file carries
removed), the marks listed in words, the log of requests read by every member of the CPUC (read only, security concerns aside),
the image served to those who may read the request, the vendored capture library and retention."""

import hashlib
import json
import struct
import zlib
from datetime import timedelta
from pathlib import Path

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from cedars.core import nav, storage
from cedars.services.accounts import permissions as perms
from cedars.services.accounts import service as access
from cedars.services.audit.models import AuditEvent
from cedars.services.feedback import screenshots, service
from cedars.services.feedback.models import Feedback, Screenshot
from tests.conftest import page_only

pytestmark = pytest.mark.django_db


def png(width=4, height=3, extra=b""):
    """A small valid PNG (grey pixels), with any chunks in `extra` before its image data."""

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + b"\x80" * width for _ in range(height))
    return (
        screenshots.PNG_SIGNATURE
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
        + extra
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def text_chunk(words: bytes) -> bytes:
    data = b"Comment\x00" + words
    return struct.pack(">I", len(data)) + b"tEXt" + data + struct.pack(">I", zlib.crc32(b"tEXt" + data) & 0xFFFFFFFF)


def jpeg(width=640, height=480, exif=b"Exif\x00\x00GPS 37.77N"):
    """The parts of a JPEG the checks read: JFIF, an Exif segment (a phone's place), a comment, a frame header and the scan."""

    def seg(marker, payload):
        return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload

    sof = bytes([8]) + struct.pack(">HH", height, width) + bytes([1, 1, 0x11, 0])
    return (
        b"\xff\xd8"
        + seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
        + seg(0xE1, exif)
        + seg(0xFE, b"taken at home")
        + seg(0xC0, sof)
        + seg(0xDA, bytes([1, 1, 0, 0, 63, 0]))
        + b"\x12\x34\x56"
        + b"\xff\xd9"
    )


@pytest.fixture
def reviewer(make_user, cpuc_admin, cpuc):
    """A member of the CPUC who neither administers the system nor works on requests: a claims approver."""
    u = make_user("reviewer@cpuc.example.org", "Rae Viewer")
    access.grant(cpuc_admin, u, cpuc, "claims.approve", reason="approves claims")
    return u


@pytest.fixture
def analyst(make_user, cpuc_admin, pge):
    u = make_user("analyst@pge.example.org", "Ann Alyst")
    access.grant(cpuc_admin, u, pge, "budgets.read", reason="reads budgets")
    return u


# ---- the image checks


def test_a_png_keeps_its_picture_and_loses_its_text():
    data = png(5, 2, extra=text_chunk(b"Author: someone@example.org"))
    image = screenshots.check(data)
    assert (image.content_type, image.width, image.height) == ("image/png", 5, 2)
    assert b"tEXt" not in image.data and b"someone@example.org" not in image.data
    assert image.data == png(5, 2)  # every other chunk kept, byte for byte


def test_a_jpeg_keeps_its_picture_and_loses_its_camera_details():
    image = screenshots.check(jpeg(800, 600))
    assert (image.content_type, image.width, image.height) == ("image/jpeg", 800, 600)
    assert b"GPS" not in image.data and b"taken at home" not in image.data
    assert b"JFIF" in image.data and image.data.endswith(b"\x12\x34\x56\xff\xd9")


@pytest.mark.parametrize(
    "data, words",
    [
        (b"GIF89a....", "PNG or a JPEG"),
        (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "PNG or a JPEG"),
        (png()[:30], "could not be read as a PNG"),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", "could not be read as a JPEG"),
        (png(20000, 10), "at most 16,384 pixels a side"),
        (png(10000, 10000), "40 million pixels"),
    ],
)
def test_what_is_refused(data, words):
    with pytest.raises(screenshots.ScreenshotRefused, match=words):
        screenshots.check(data)


def test_marks_are_kept_to_what_the_pages_list():
    raw = json.dumps(
        [
            {"kind": "box", "color": "red", "x": -5, "y": 10.4, "x2": 9999, "y2": 50},
            {"kind": "text", "color": "blue", "x": 20, "y": 30, "text": "  This   total is wrong  "},
            {"kind": "text", "x": 1, "y": 1, "text": "   "},  # empty: dropped
            {"kind": "script", "x": 1},  # not a mark
            {"kind": "hide", "color": "purple", "x": 0, "y": 0, "x2": 40, "y2": 20},
            "nonsense",
        ]
    )
    marks = screenshots.clean_marks(raw, 200, 100)
    assert marks == [
        {"kind": "box", "color": "red", "x": 0, "y": 10, "x2": 200, "y2": 50},
        {"kind": "text", "color": "blue", "x": 20, "y": 30, "x2": 20, "y2": 30, "text": "This total is wrong"},
        {"kind": "hide", "color": "", "x": 0, "y": 0, "x2": 40, "y2": 20},
    ]
    assert screenshots.clean_marks("not json", 10, 10) == [] and screenshots.clean_marks('{"a": 1}', 10, 10) == []
    assert screenshots.describe(marks[0], 200, 100) == "Box, red from 0% across and 10% down to 100% across and 50% down"
    assert screenshots.describe(marks[1], 200, 100) == 'Text, blue at 10% across and 30% down: "This total is wrong"'
    assert screenshots.describe(marks[2], 200, 100) == "Hidden area from 0% across and 0% down to 20% across and 20% down"


# ---- sending one


def test_every_page_offers_screenshot_feedback_but_the_form_itself(client):
    page = client.get("/limits/").content.decode()
    assert 'id="screenshot-feedback"' in page and "feedback/capture.js" in page
    assert "/feedback/?from=/limits/&amp;help=releases/limits&amp;shot=1" in page
    assert "feedback/vendor/html-to-image-1.11.13/html-to-image.js" in page  # loaded only when chosen, from this site
    assert 'class="shot-fab" id="shot-fab" hidden' in page  # shown by the script, where the browser can take one
    form = client.get("/feedback/?from=/limits/").content.decode()
    assert 'id="screenshot-feedback"' not in form
    assert 'enctype="multipart/form-data"' in form and 'id="shot-editor"' in form and "feedback/annotate.js" in form


def test_a_signed_in_member_sends_a_marked_up_screenshot(client, signed_in, cpuc_admin, pge, pge_admin, django_capture_on_commit_callbacks):
    signed_in(pge_admin)
    marks = json.dumps([{"kind": "arrow", "color": "red", "x": 1, "y": 1, "x2": 3, "y2": 2}])
    with django_capture_on_commit_callbacks(execute=True):
        r = client.post(
            "/feedback/",
            {
                "page": "/budgets/",
                "kind": "problem",
                "message": "The total is wrong.",
                "screenshot": SimpleUploadedFile("screenshot.png", png(4, 3, extra=text_chunk(b"secret")), "image/png"),
                "screenshot_description": "The budgets table, with an arrow at the total",
                "marks": marks,
                "captured": "1",
            },
        )
    assert r.status_code == 302 and r["Location"] == "/budgets/"
    fb = Feedback.objects.get()
    shot = fb.screenshot
    assert (shot.kind, shot.content_type, shot.width, shot.height) == ("captured", "image/png", 4, 3)
    assert shot.key == f"feedback/{fb.pk}/screenshot.png" and shot.description.startswith("The budgets table")
    kept = storage.store("uploads").get_bytes(shot.key)
    assert kept == png(4, 3) and shot.sha256 == hashlib.sha256(kept).hexdigest() and shot.size == len(kept)
    assert shot.marks == [{"kind": "arrow", "color": "red", "x": 1, "y": 1, "x2": 3, "y2": 2}]
    after = AuditEvent.objects.get(action="feedback.received").after
    assert after["screenshot"] == {"kind": "captured", "bytes": len(kept), "sha256": shot.sha256, "marks": 1}


def test_signed_out_people_send_one_too(client, cpuc_admin):
    r = client.post(
        "/feedback/",
        {"page": "/data/overview/", "message": "The chart is cut off", "screenshot": SimpleUploadedFile("photo.jpg", jpeg(), "image/jpeg")},
    )
    assert r.status_code == 302
    shot = Feedback.objects.get().screenshot
    assert (shot.kind, shot.content_type, shot.key.endswith(".jpg")) == ("file", "image/jpeg", True)
    assert b"GPS" not in storage.store("uploads").get_bytes(shot.key)


def test_a_file_that_is_not_an_image_or_too_large_is_refused(client, cpuc_admin, settings):
    r = client.post(
        "/feedback/",
        {"page": "/", "message": "See this", "screenshot": SimpleUploadedFile("page.png", b"<html>not a picture</html>", "image/png")},
    )
    assert r.status_code == 200 and "A screenshot must be a PNG or a JPEG image." in r.content.decode()
    settings.CEDARS_FEEDBACK_SCREENSHOT_MB = 0
    r = client.post("/feedback/", {"page": "/", "message": "See this", "screenshot": SimpleUploadedFile("s.png", png(), "image/png")})
    assert "larger than the 0 MB one may be" in r.content.decode()
    assert not Feedback.objects.exists() and not Screenshot.objects.exists()


def test_a_question_with_a_screenshot_is_not_held_for_matching_help(client, signed_in, cpuc_admin, pge_admin, monkeypatch):
    from cedars.services.feedback import suggestions

    monkeypatch.setattr(suggestions, "matching", lambda *a, **k: [suggestions.Suggestion("User guide", "Budgets", "/help/budgets/")])
    signed_in(pge_admin)
    held = client.post("/feedback/", {"page": "/budgets/", "kind": "help", "message": "Where is the budget total?"})
    assert held.status_code == 200 and not Feedback.objects.exists()
    sent = client.post(
        "/feedback/",
        {"page": "/budgets/", "kind": "help", "message": "Where is the budget total?", "screenshot": SimpleUploadedFile("s.png", png())},
    )
    assert sent.status_code == 302 and Feedback.objects.get().screenshot


def test_the_screenshot_limit_is_listed(client):
    assert "Size of a screenshot sent with feedback" in client.get("/limits/").content.decode()


# ---- who reads them


def _sent(**kw):
    fb = service.submit(page="/claims/", message="The claim total is wrong.", screenshot=png(), marks=[], **kw)
    return fb


def test_every_member_of_the_cpuc_reads_the_log_without_answering(client, signed_in, reviewer, analyst, pge):
    fb = _sent(user=analyst, organisation=pge, kind="problem")
    signed_in(reviewer)
    assert service.reads_log(reviewer, fb) and not service.can_answer(reviewer, fb)
    log = client.get("/admin/feedback/?status=all").content.decode()
    assert f"/admin/feedback/{fb.pk}/" in log and "With a screenshot" in log
    assert "Every member of the CPUC can read them" in log
    page = client.get(f"/admin/feedback/{fb.pk}/").content.decode()
    assert f'src="/feedback/{fb.pk}/screenshot"' in page and 'alt="Screenshot of /claims/ sent with the request"' in page
    assert 'id="read-only"' in page
    body = page_only(page)
    assert f"/admin/feedback/{fb.pk}/answer" not in body and f"/admin/feedback/{fb.pk}/close" not in body
    image = client.get(f"/feedback/{fb.pk}/screenshot")
    assert image.status_code == 200 and image["Content-Type"] == "image/png" and image.content == png()
    assert client.get(f"/feedback/{fb.pk}/").status_code == 302  # the sender's page sends a CPUC reader to the log's
    assert client.post(f"/admin/feedback/{fb.pk}/answer", {"body": "Thanks"}).status_code == 404  # reading is all


def test_the_cpuc_role_shows_feedback_in_the_header(reviewer, analyst):
    assert "cpuc" in nav.roles_of(reviewer) and "cpuc" not in nav.roles_of(analyst)
    item = next(i for m in nav.MENUS for i in m.items if i.url_name == "feedback:inbox")
    assert nav._sees(item, nav.roles_of(reviewer)) and not nav._sees(item, nav.roles_of(analyst))


def test_a_security_concern_stays_with_the_system_administrators(client, signed_in, reviewer, cpuc_admin, analyst, pge):
    fb = _sent(user=analyst, organisation=pge, kind="security")
    assert not service.reads_log(reviewer, fb) and service.reads_log(cpuc_admin, fb)
    signed_in(reviewer)
    assert f"/admin/feedback/{fb.pk}/" not in client.get("/admin/feedback/?status=all").content.decode()
    assert client.get(f"/admin/feedback/{fb.pk}/").status_code == 404
    assert client.get(f"/feedback/{fb.pk}/screenshot").status_code == 404


def test_others_do_not_read_the_log_or_the_image(client, signed_in, analyst, pge, pge_admin, make_user, cpuc_admin):
    fb = _sent(user=analyst, organisation=pge, kind="idea")
    assert client.get(f"/feedback/{fb.pk}/screenshot").status_code == 302  # signed out: sign in first
    signed_in(pge_admin)  # an administrator of the sender's organization never reads an idea
    assert client.get("/admin/feedback/").status_code == 404
    assert client.get(f"/feedback/{fb.pk}/screenshot").status_code == 404
    signed_in(analyst)  # the sender reads their own, with the picture
    own = client.get(f"/feedback/{fb.pk}/").content.decode()
    assert 'id="request-screenshot"' in own and client.get(f"/feedback/{fb.pk}/screenshot").status_code == 200
    stranger = make_user("someone@sce.example.org", "Sam Else")
    signed_in(stranger)
    assert client.get(f"/feedback/{fb.pk}/screenshot").status_code == 404


def test_a_cpuc_member_acting_for_a_pa_does_not_read_the_log(reviewer, pge, cpuc_admin, settings):
    settings.CEDARS_VIEW_SWITCHING = True
    access.grant(cpuc_admin, reviewer, pge, "budgets.read", reason="tests both views")
    token = access.act_for(reviewer, pge)
    try:
        assert not service.reads_log(reviewer)
    finally:
        access.stop_acting(token)
    assert service.reads_log(reviewer)


def test_the_support_desk_still_answers(client, signed_in, make_user, cpuc_admin, cpuc, analyst, pge):
    desk = make_user("desk@cpuc.example.org", "Desk Person")
    access.grant(cpuc_admin, desk, cpuc, perms.SUPPORT, reason="support desk")
    fb = _sent(user=analyst, organisation=pge, kind="problem")
    signed_in(desk)
    page = client.get(f"/admin/feedback/{fb.pk}/").content.decode()
    assert f"/admin/feedback/{fb.pk}/answer" in page and 'id="read-only"' not in page


# ---- retention and the library


def test_retention_deletes_the_file_with_the_request(cpuc_admin, django_capture_on_commit_callbacks):
    fb = _sent()
    service.close(cpuc_admin, fb, "done")
    key = fb.screenshot.key
    assert storage.store("uploads").exists(key)
    with django_capture_on_commit_callbacks(execute=True):
        for _name, delete in service.expired(timezone.now() + timedelta(days=1)):
            delete()
    assert not Feedback.objects.exists() and not Screenshot.objects.exists()
    assert not storage.store("uploads").exists(key)


VENDOR = Path(__file__).resolve().parents[1] / "cedars/services/feedback/static/feedback/vendor/html-to-image-1.11.13"
HASHES = {
    "html-to-image.js": "a90b42909d80964269ef6d5f3d1e4a5a7e2a4c263a5d2a76a9e7151901343262",
    "html-to-image.js.map": "08d578b3ebca8854895c208a101eb9ac088adf6ad766137cb9a4ef260d9c5c8d",
    "LICENSE": "9fe73723f7a9e91057f73aafc9b6a3c3b2174db2b3ddc0a3a6a8ddf2bad68e37",
}


def test_the_vendored_capture_library_is_the_published_package():
    assert sorted(p.name for p in VENDOR.iterdir()) == sorted([*HASHES, "README.md"])
    for name, digest in HASHES.items():
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == digest, name
        assert digest in (VENDOR / "README.md").read_text()
    assert "MIT License" in (VENDOR / "LICENSE").read_text()
