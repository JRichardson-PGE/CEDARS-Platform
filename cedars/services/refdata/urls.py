from django.urls import path

from . import builder_views, rate_views, views

app_name = "refdata"
urlpatterns = [
    path("packs/", views.index, name="index"),
    path("packs/checks/", views.checks, name="checks"),
    path("packs/checks/<int:pk>/retire", views.retire_check, name="retire_check"),
    path("packs/etrm-permutations/", views.etrm_upload, name="etrm_upload"),
    path("<int:pk>/", views.detail, name="detail"),
    path("<int:pk>/record-check", views.record_check, name="record_check"),
    path("<int:pk>/definition.yaml", views.cost_test_file, name="cost_test_file"),
    path("cost-tests/", views.cost_test_sets, name="cost_tests"),
    path("rates/", rate_views.index, name="rates"),
    path("rates/<str:code>/<int:acc>/", rate_views.rate_set, name="rate_set"),
    path("rates/<str:code>/<int:acc>/upload/", rate_views.upload, name="rate_upload"),
    path("rates/<str:code>/<int:acc>/template.xlsx", rate_views.template, name="rate_template"),
    path("rates/<str:code>/<int:acc>/v<int:number>.xlsx", rate_views.version_file, name="rate_version_file"),
    path("cost-tests/build/", builder_views.build_start, name="build_start"),
    path("cost-tests/build/<int:pk>/definition.yaml", builder_views.build_file, name="build_file"),
    path("cost-tests/build/<int:pk>/action/", builder_views.build_action, name="build_action"),
    path("cost-tests/build/<int:pk>/discard/", builder_views.build_discard, name="build_discard"),
    path("cost-tests/build/<int:pk>/inputs/new/", builder_views.build_input, name="build_input_new"),
    path("cost-tests/build/<int:pk>/inputs/<str:name>/", builder_views.build_input, name="build_input"),
    path("cost-tests/build/<int:pk>/aggregates/new/", builder_views.build_aggregate, name="build_aggregate_new"),
    path("cost-tests/build/<int:pk>/aggregates/<str:name>/", builder_views.build_aggregate, name="build_aggregate"),
    path("cost-tests/build/<int:pk>/tests/new/", builder_views.build_test, name="build_test_new"),
    path("cost-tests/build/<int:pk>/tests/<str:tid>/", builder_views.build_test, name="build_test"),
    path("cost-tests/build/<int:pk>/<slug:step>/", builder_views.build_step, name="build_step"),
]
