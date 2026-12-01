"""Switching views (CEDARS_VIEW_SWITCHING, the sandbox and demo): an account holds only the acting organization's permissions for a
request, and may take the community view, so one test account in the CPUC and a PA sees each as a person in that one alone would."""

import pytest

from cedars.services.accounts import permissions as perms
from cedars.services.accounts import service
from cedars.services.accounts.middleware import ORG_SESSION_KEY

pytestmark = pytest.mark.django_db


@pytest.fixture
def tester(make_user, cpuc_admin, cpuc, pge, pge_admin):
    """A CPUC system administrator who is also a PG&E filer."""
    u = make_user("tester@testers.example.org")
    service.grant(cpuc_admin, u, cpuc, perms.SYSTEM_ADMIN)
    service.grant(pge_admin, u, pge, "claims.read")
    return u


def _switch(c, code):
    return c.post("/account/organization", {"organisation": code, "next": "/account/"})


def test_acting_for_one_organization_holds_only_its_permissions(settings, signed_in, tester, cpuc, pge):
    settings.CEDARS_VIEW_SWITCHING = True
    c = signed_in(tester)
    _switch(c, "CPUC")
    assert c.get("/admin/organizations/").status_code == 200  # a system administrator while acting for the CPUC
    _switch(c, "PGE")
    assert c.session[ORG_SESSION_KEY] == pge.pk
    assert c.get("/admin/organizations/").status_code == 404  # acting for PG&E: a PG&E filer only
    page = c.get("/account/").content.decode()
    assert "Acting for</dt><dd>PGE" in page and '<option value="community">Community</option>' in page
    # Outside a request the account keeps every grant.
    assert service.is_system_admin(tester) and {o.code for o in service.organisations_of(tester)} == {"CPUC", "PGE"}


def test_the_community_view_holds_nothing_and_switches_back(settings, signed_in, tester):
    settings.CEDARS_VIEW_SWITCHING = True
    c = signed_in(tester)
    r = _switch(c, "community")
    assert r.status_code == 302 and c.session[ORG_SESSION_KEY] == "community"
    page = c.get("/account/").content.decode()
    assert "a community account" in page and '<option value="community" selected>Community</option>' in page
    assert '<option value="PGE">PGE</option>' in page and '<option value="CPUC">CPUC</option>' in page
    assert c.get("/admin/organizations/").status_code == 404
    _switch(c, "CPUC")
    assert c.get("/admin/organizations/").status_code == 200


def test_without_view_switching_nothing_changes(settings, signed_in, tester):
    settings.CEDARS_VIEW_SWITCHING = False
    c = signed_in(tester)
    _switch(c, "community")  # not offered: refused as an organization the account is not a member of
    assert c.session.get(ORG_SESSION_KEY) != "community"
    _switch(c, "PGE")
    assert c.get("/admin/organizations/").status_code == 200  # every grant counts, whichever organization it acts for
    assert '<option value="community">' not in c.get("/account/").content.decode()


def test_production_never_switches_views(settings):
    settings.CEDARS_VIEW_SWITCHING = True
    settings.ENVIRONMENT = "prod"
    assert not service.view_switching()
