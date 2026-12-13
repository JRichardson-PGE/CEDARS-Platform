"""No run purposes to start with (Jake, 2026-12-13): a CPUC system administrator sets up the ones wanted on Reference data, Run purposes.
The five 0010 added are removed where no run has used them; one a run has used stays, for that run's record, and is no longer offered
(offered through yesterday). A purpose already changed by an administrator (more than its first version) is left as it is."""

import datetime

from django.db import migrations

STARTING = ("2025-claims", "2026-claims", "2027-claims", "2028-2035-application", "true-up-advice-letter-september-2027")
FIRST_REASON = "One of the purposes the platform starts with."


def remove_starting(apps, schema_editor):
    RunPurpose = apps.get_model("calculations", "RunPurpose")
    RunPurposeVersion = apps.get_model("calculations", "RunPurposeVersion")
    yesterday = datetime.date.today() - datetime.timedelta(days=1)
    for p in RunPurpose.objects.filter(key__in=STARTING):
        versions = list(RunPurposeVersion.objects.filter(purpose=p))
        if len(versions) != 1 or versions[0].reason != FIRST_REASON:
            continue  # an administrator has made it their own
        if versions[0].runs.exists():
            if p.offered_until is None or p.offered_until > yesterday:
                p.offered_until = max(yesterday, p.offered_from) if p.offered_from else yesterday
                p.save(update_fields=["offered_until"])
            continue
        versions[0].delete()
        p.delete()


class Migration(migrations.Migration):
    dependencies = [("calculations", "0013_run_purpose_corrections")]
    operations = [migrations.RunPython(remove_starting, migrations.RunPython.noop)]
