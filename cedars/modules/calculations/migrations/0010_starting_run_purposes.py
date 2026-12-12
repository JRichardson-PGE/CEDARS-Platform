"""The run purposes New run starts with, from the engine's filing table: claims use the ACC of the program year's final budget filing,
and a budget filing its own ACC. They are data: a CPUC system administrator changes them (a new version, with a reason), adds others and
stops offering them on Reference data, Run purposes. A purpose not named here takes calculations.purposes.FIELDS' defaults."""

from django.db import migrations

CLAIMS = {"market_effects": 0.05, "acc_purpose": "claims", "filing_validation": "claims", "allocate_statewide": True}
BUDGET = {"market_effects": 0.0, "filing_validation": "budget_filing", "allocate_statewide": True}
STARTING = [
    # key, name, kind, position, description, settings
    ("2025-claims", "2025 Claims", "claims", 10, "Claims for program year 2025, priced on the 2022 ACC.",
     {**CLAIMS, "acc_version": "2022", "include_societal": False}),
    ("2026-claims", "2026 Claims", "claims", 20, "Claims for program year 2026, priced on the 2024 ACC.",
     {**CLAIMS, "acc_version": "2024", "include_societal": True}),
    ("2027-claims", "2027 Claims", "claims", 30, "Claims for program year 2027, priced on the 2024 ACC.",
     {**CLAIMS, "acc_version": "2024", "include_societal": True}),
    ("2028-2035-application", "2028-2035 application", "budget_filing", 40,
     "The 2028-2035 budget application, priced on the 2024 ACC.",
     {**BUDGET, "acc_version": "2024", "acc_purpose": "2028-2035-application", "include_societal": True}),
    ("true-up-advice-letter-september-2027", "Sep 2027 true-up advice letter", "budget_filing", 50,
     "The true-up advice letter of September 2027 for program years 2028-2031, priced on the 2026 ACC.",
     {**BUDGET, "acc_version": "2026", "acc_purpose": "true-up-advice-letter-september-2027", "include_societal": True}),
]  # fmt: skip
FULL = {
    "release": "",
    "calculation": "recet",
    "acc_version": "2024",
    "market_effects": 0.0,
    "base_year": None,
    "acc_purpose": "",
    "filing_validation": "",
    "filing_year": None,
    "cost_test_set": None,
    "include_societal": True,
    "allocate_statewide": False,
    "allocation_version": None,
}


def add(apps, schema_editor):
    RunPurpose = apps.get_model("calculations", "RunPurpose")
    RunPurposeVersion = apps.get_model("calculations", "RunPurposeVersion")
    for key, name, kind, position, description, settings in STARTING:
        p, made = RunPurpose.objects.get_or_create(
            key=key, defaults={"name": name, "kind": kind, "position": position, "description": description}
        )
        if made:
            RunPurposeVersion.objects.create(
                purpose=p, number=1, settings={**FULL, **settings}, reason="One of the purposes the platform starts with."
            )


def remove(apps, schema_editor):
    RunPurpose = apps.get_model("calculations", "RunPurpose")
    keys = [s[0] for s in STARTING]
    apps.get_model("calculations", "RunPurposeVersion").objects.filter(purpose__key__in=keys, runs__isnull=True).delete()
    RunPurpose.objects.filter(key__in=keys, versions__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [("calculations", "0009_run_purposes")]
    operations = [migrations.RunPython(add, remove)]
