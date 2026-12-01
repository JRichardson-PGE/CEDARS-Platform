import getpass

from allauth.account.models import EmailAddress
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from cedars.services.accounts import permissions as perms
from cedars.services.accounts import service
from cedars.services.accounts.models import STATEWIDE_CODE, Membership, Organisation, User

# A program administrator's filer: reads, submits and confirms in every module. Approving stays with the CPUC, and administering
# the organization is --org-admin.
SUBMITTER = [f"{m}.{a}" for m in perms.MODULES for a in ("read", "submit", "confirm")]
# A CPUC administrator: every module permission (reading, approving and administering every module), the CPUC's organization
# administrator, a CPUC system administrator and a data steward, so every menu and admin page opens.
CPUC_ADMIN = perms.module_permissions() + [perms.ORG_ADMIN, perms.SYSTEM_ADMIN, perms.STEWARD]


class Command(BaseCommand):
    help = (
        "Sandbox or developer database only: create (or refresh) a test account that signs in with a password, a member of one or more "
        "program administrators (--org, repeatable, every active PA of a --pa-type, or every active PA with --all-pas) "
        "with read, submit and confirm in every module. "
        "With --cpuc it is a CPUC administrator (system administrator, data steward, the CPUC's organization administrator and "
        "every module permission), and with --org, --pa-type or --all-pas as well, a filer for those PAs too. --super is a tester's "
        "account: --cpuc --all-pas --org-admin, switched between the CPUC, each PA and the community view from the header where views "
        "can be switched (CEDARS_VIEW_SWITCHING). Re-runnable: resets the password and adds missing grants. Audited as the system."
    )

    def add_arguments(self, parser):
        parser.add_argument("email")
        parser.add_argument("--org", action="append", default=[], help="a program administrator's code; repeat for several (default PGE)")
        parser.add_argument("--pa-type", default="", help="also every active program administrator of this type (IOU, REN or CCA)")
        parser.add_argument(
            "--all-pas",
            action="store_true",
            help="every active program administrator (with --org-admin: an administrator of every PA, for testing)",
        )
        parser.add_argument("--name", default="", help="the account's full name")
        parser.add_argument("--password", default="", help="the sign-in password (asked for when left out)")
        parser.add_argument("--org-admin", action="store_true", help="also make the account each organization's administrator")
        parser.add_argument(
            "--cpuc",
            action="store_true",
            help="a CPUC administrator: system administrator, data steward, every CPUC permission (with --org and the like, a filer too)",
        )
        parser.add_argument(
            "--super",
            dest="super_user",
            action="store_true",
            help="a tester's account: a CPUC administrator and every active PA's administrator and filer (--cpuc --all-pas --org-admin)",
        )

    @transaction.atomic
    def handle(self, email, org, pa_type, all_pas, name, password, org_admin, cpuc, super_user, **opts):
        if settings.ENVIRONMENT not in ("sandbox", "dev", "test"):
            raise CommandError(f"demo_account runs only in the sandbox or a developer database, not in {settings.ENVIRONMENT}.")
        if super_user:
            if org or pa_type:
                raise CommandError("--super already takes every active program administrator; leave out --org and --pa-type.")
            cpuc = all_pas = org_admin = True
        if cpuc and org_admin and not (org or pa_type or all_pas):
            raise CommandError("--cpuc already makes the CPUC's organization administrator; --org-admin is for the PAs named.")
        if all_pas and (org or pa_type):
            raise CommandError("--all-pas already takes every active program administrator; leave out --org and --pa-type.")
        cpuc_org = None
        if cpuc:
            cpuc_org = service.cpuc() or service.create_organisation(
                None, code="CPUC", name="California Public Utilities Commission", kind="cpuc"
            )
        organisations = []
        for code in org or ([] if pa_type or all_pas or cpuc else ["PGE"]):
            organisation = service.by_code(code)
            if organisation is None:
                raise CommandError(f"There is no organization {code}. Run `manage.py seed_sandbox` first.")
            if not organisation.files:
                raise CommandError(f"{organisation.code} is not a program administrator.")
            organisations.append(organisation)
        if pa_type:
            typed = Organisation.objects.filter(kind=Organisation.Kind.PA, pa_type=pa_type.upper(), active=True).order_by("code")
            if not typed:
                raise CommandError(f"There is no active program administrator of type {pa_type}.")
            organisations += [o for o in typed if o not in organisations and o.files]
        if all_pas:
            # Every PA that files; the statewide (SW) pseudo-PA is not one.
            organisations = list(
                Organisation.objects.filter(kind=Organisation.Kind.PA, active=True).exclude(code=STATEWIDE_CODE).order_by("code")
            )
            if not organisations:
                raise CommandError("There is no active program administrator. Run `manage.py seed_sandbox` first.")
        if not password:
            password = getpass.getpass(f"Password for {email}: ")
        if not password:
            raise CommandError("A password is needed.")

        user = User.objects.filter(email__iexact=email).first()
        created = user is None
        if created:
            user = User.objects.create_user(email=email, name=name)
        elif name:
            user.name = name
        user.set_password(password)
        user.save()
        EmailAddress.objects.update_or_create(user=user, email=user.email, defaults={"verified": True, "primary": True})

        # Leaves the statewide pseudo-PA if an earlier run put the account in it.
        left = []
        for membership in Membership.objects.filter(user=user, organisation__code=STATEWIDE_CODE, ended_at__isnull=True):
            service.end_membership(None, membership, reason="demo account: the statewide pseudo-PA is not a program administrator")
            left.append(STATEWIDE_CODE)

        wanted = SUBMITTER + ([perms.ORG_ADMIN] if org_admin else [])
        plan = ([(cpuc_org, CPUC_ADMIN)] if cpuc_org else []) + [(o, wanted) for o in organisations]
        added = 0
        for organisation, codes in plan:
            held = service.effective_permissions(user, organisation)
            for code in codes:
                if code not in held:
                    service.grant(None, user, organisation, code, reason="demo account")
                    added += 1
        left_note = f"; left {', '.join(left)}" if left else ""
        self.stdout.write(
            f"{user.email}: {'created' if created else 'password reset'}, a member of {', '.join(o.code for o, _ in plan)} "
            f"({added} permission{'s' if added != 1 else ''} added{left_note}). Sign in with the password given."
        )
