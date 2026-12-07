"""Sign-ins and page views: every sign-in, sign-out and failed sign-in is audited; where CEDARS_PAGE_VIEWS is on (the sandbox and demo)
each page a signed-in account opens is recorded with the organization it acted for, and a CPUC system administrator sees both, summed per
account and per organization, on Sign-ins and page views."""

from datetime import timedelta

import pytest
from django.utils import timezone

from cedars.services.accounts import permissions as perms
from cedars.services.accounts import service
from cedars.services.audit.models import AuditEvent, PageView
from cedars.services.retention import service as retention

pytestmark = pytest.mark.django_db

PAGE = {"HTTP_ACCEPT": "text/html,application/xhtml+xml"}


@pytest.fixture
def tester(make_user, cpuc_admin, cpuc, pge, pge_admin):
    """A shared test account in the CPUC and PG&E, as demo_account --super makes."""
    u = make_user("super@testers.example.org")
    service.grant(cpuc_admin, u, cpuc, perms.SYSTEM_ADMIN)
    service.grant(pge_admin, u, pge, "claims.read")
    return u


def test_signing_in_and_out_is_audited(client, signed_in, tester):
    signed_in(tester)
    e = AuditEvent.objects.filter(action="user.signed_in").latest("id")
    assert e.actor == tester and e.actor_label == tester.email and e.object_id == str(tester.pk)
    client.post("/accounts/logout/")
    assert AuditEvent.objects.filter(action="user.signed_out", actor=tester).exists()


def test_a_failed_sign_in_names_the_address_never_the_password(client, tester):
    client.post("/accounts/login/", {"login": tester.email, "password": "not-the-password-xyz"})
    e = AuditEvent.objects.filter(action="user.sign_in_failed").latest("id")
    assert e.actor == tester and e.actor_label == tester.email
    assert "not-the-password-xyz" not in str(e.after) + e.object_repr + e.reason
    client.post("/accounts/login/", {"login": "nobody@example.org", "password": "x"})
    e = AuditEvent.objects.filter(action="user.sign_in_failed").latest("id")
    assert e.actor is None and e.actor_label == "nobody@example.org"


def test_pages_are_recorded_with_the_organization_acted_for(settings, signed_in, tester, pge):
    settings.CEDARS_PAGE_VIEWS = True
    settings.CEDARS_VIEW_SWITCHING = True
    c = signed_in(tester)
    c.post("/account/organization", {"organisation": "PGE", "next": "/account/"})
    c.get("/account/?tab=x", **PAGE)
    c.get("/account/")  # not asked for as a page (a page's own background request): not counted
    c.post("/account/organization", {"organisation": "community", "next": "/account/"})
    c.get("/account/", **PAGE)
    views = list(PageView.objects.order_by("id"))
    assert [(v.path, v.organisation, v.community, v.status) for v in views] == [
        ("/account/", pge, False, 200),
        ("/account/", None, True, 200),
    ]
    assert views[0].user == tester and views[0].view_name


def test_page_views_are_off_unless_set(settings, signed_in, tester, client):
    settings.CEDARS_PAGE_VIEWS = False
    signed_in(tester).get("/account/", **PAGE)
    assert not PageView.objects.exists()
    settings.CEDARS_PAGE_VIEWS = True
    client.logout()
    client.get("/", **PAGE)  # signed out: never recorded
    assert not PageView.objects.exists()


def test_the_page_sums_per_account_and_organization(settings, signed_in, tester, cpuc_admin, pge):
    settings.CEDARS_PAGE_VIEWS = True
    settings.CEDARS_VIEW_SWITCHING = True
    c = signed_in(tester)
    c.post("/account/organization", {"organisation": "PGE", "next": "/account/"})
    for _ in range(3):
        c.get("/account/", **PAGE)
    c = signed_in(cpuc_admin)
    html = c.get("/admin/activity/").content.decode()
    by_account = html.split('id="by-account"', 1)[1].split("</table>", 1)[0]
    assert tester.email in by_account and "PGE 3" in by_account
    by_org = html.split('id="by-organization"', 1)[1].split("</table>", 1)[0]
    assert ">PGE <" in by_org and ">3<" in by_org
    assert "Page views are recorded on this site" in html
    filtered = c.get("/admin/activity/", {"organisation": "community"}).content.decode()
    assert "PGE 3" not in filtered.split('id="by-account"', 1)[1].split("</table>", 1)[0]
    only = c.get("/admin/activity/", {"account": "super@"}).content.decode()
    assert cpuc_admin.email not in only.split('id="by-account"', 1)[1].split("</table>", 1)[0]


def test_only_system_administrators_see_it(signed_in, pge_admin):
    assert signed_in(pge_admin).get("/admin/activity/").status_code == 404


def test_page_views_expire(settings, signed_in, tester):
    settings.CEDARS_PAGE_VIEWS = True
    signed_in(tester).get("/account/", **PAGE)
    PageView.objects.update(at=timezone.now() - timedelta(days=200))
    run = retention.purge()
    assert not PageView.objects.exists() and run.counts["page_view"]["deleted"] == 1


def test_the_logs_download_as_csv_with_the_filters(settings, client, signed_in, tester, cpuc_admin, pge):
    settings.CEDARS_PAGE_VIEWS = True
    settings.CEDARS_VIEW_SWITCHING = True
    client.post("/accounts/login/", {"login": "=cmd@example.org", "password": "x"})  # a typed address a spreadsheet would run
    c = signed_in(tester)
    c.post("/account/organization", {"organisation": "PGE", "next": "/account/"})
    c.get("/account/", **PAGE)
    c = signed_in(cpuc_admin)
    c.get("/admin/", **PAGE)
    html = c.get("/admin/activity/", {"account": "super@"}).content.decode()
    assert 'href="/admin/activity/pages.csv?account=super%40"' in html

    r = c.get("/admin/activity/pages.csv", {"account": "super@"})
    assert r["Content-Type"].startswith("text/csv") and "attachment" in r["Content-Disposition"]
    lines = b"".join(r.streaming_content).decode().splitlines()
    assert lines[0] == "at,account,acting_for,community,path,view_name,status"
    assert len(lines) == 2 and f"{tester.email},PGE,,/account/," in lines[1]

    signins = b"".join(c.get("/admin/activity/sign-ins.csv").streaming_content).decode()
    assert f"Account signed in,{tester.email},yes" in signins
    assert "'=cmd@example.org" in signins and ",=cmd" not in signins

    accounts = b"".join(c.get("/admin/activity/accounts.csv", {"organisation": "PGE"}).streaming_content).decode().splitlines()
    assert accounts[0].startswith("account,sign_ins,") and len(accounts) == 2 and accounts[1].startswith(tester.email)
    assert c.get("/admin/activity/other.csv").status_code == 404


def test_only_system_administrators_download(signed_in, pge_admin):
    assert signed_in(pge_admin).get("/admin/activity/pages.csv").status_code == 404
