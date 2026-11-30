"""On-demand, non-signing mobile smoke tests backed by GitHub Actions."""
import re
from urllib.parse import quote

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect, get_object_or_404
from django.views.decorators.http import require_POST

from .models import MobileApp, Release

WORKFLOW = "mobile-testing.yml"
PROFILES = {
    "ios": ("iPhone 16", "iPhone 16 Pro", "iPhone 16 Pro Max"),
    "android": ("pixel_6", "pixel_7", "pixel_8"),
}
RUNTIMES = {"ios": ("latest", "18.5", "26"), "android": ("34", "35", "36")}
REPOSITORY_RE = re.compile(r"https://github\.com/(hsdarestani/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")
SOURCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,119}$")
ACTIVE = {"queued", "in_progress", "waiting", "pending", "requested"}


class MobileTestingError(Exception):
    pass


def _api(method, path, *, anonymous=False, **kwargs):
    token = getattr(settings, "PUBLISHER_GITHUB_TOKEN", "").strip()
    if not anonymous and not token:
        raise MobileTestingError("Publisher's GitHub Actions token is not configured.")
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if not anonymous:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.request(method, "https://api.github.com" + path, headers=headers,
                                    timeout=12, **kwargs)
    except requests.RequestException as exc:
        raise MobileTestingError("GitHub Actions is temporarily unreachable.") from exc
    if not response.ok:
        raise MobileTestingError(f"GitHub API returned HTTP {response.status_code}.")
    return response.json() if response.content else {}


def _publisher_repo():
    return getattr(settings, "PUBLISHER_GITHUB_REPOSITORY", "hsdarestani/publisher")


def _workflow_path():
    return f"/repos/{_publisher_repo()}/actions/workflows/{WORKFLOW}"


def sessions():
    return _api("GET", _workflow_path() + "/runs", params={"per_page": 40}).get("workflow_runs", [])


def start_session(app, platform, source, device, runtime, *, suite=False):
    if platform not in PROFILES or device not in PROFILES[platform] or runtime not in RUNTIMES[platform]:
        raise MobileTestingError("Choose a supported device and OS.")
    if app.platform not in {"both", platform}:
        raise MobileTestingError("The application does not support this platform.")
    match = REPOSITORY_RE.fullmatch(app.repository_url)
    if not match or not SOURCE_RE.fullmatch(source) or ".." in source:
        raise MobileTestingError("A valid application repository and branch or commit are required.")
    repo = match.group(1)
    # Public workflow logs/artifacts are unsuitable for confidential source,
    # accounts, or patient data. Do not send repository tokens to the runner.
    metadata = _api("GET", f"/repos/{repo}", anonymous=True)
    if metadata.get("private") is not False:
        raise MobileTestingError("Private repositories are not supported by this public test runner.")
    commit = _api("GET", f"/repos/{repo}/commits/{quote(source, safe='')}", anonymous=True).get("sha", "")
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise MobileTestingError("Unable to resolve the selected source to a commit.")
    if any(run.get("status") in ACTIVE and f" · {platform} · " in run.get("display_title", "")
           for run in sessions()):
        raise MobileTestingError(f"An active {platform} test session already exists.")
    scheme = app.build_config.get("mobile_test_ios_scheme", "App")
    if not isinstance(scheme, str) or not re.fullmatch(r"[A-Za-z0-9_. -]{1,80}", scheme):
        raise MobileTestingError("Invalid iOS test scheme.")
    _api("POST", _workflow_path() + "/dispatches", json={"ref": "main", "inputs": {
        "repository": repo, "commit": commit, "platform": platform, "device": device,
        "runtime": runtime, "scheme": scheme, "suite": "true" if suite else "false",
    }})
    return commit


@login_required
def mobile_testing(request):
    try:
        runs, error = sessions(), ""
    except MobileTestingError as exc:
        runs, error = [], str(exc)
    apps = MobileApp.objects.exclude(repository_url="").exclude(status="archived")
    releases = Release.objects.filter(app__in=apps).select_related("app")[:100]
    return render(request, "publisher/mobile_testing.html", {
        "apps": apps, "releases": releases, "runs": runs, "error": error, "profiles": PROFILES,
        "runtimes": RUNTIMES, "active_statuses": ACTIVE,
    })


@login_required
@require_POST
def mobile_testing_start(request):
    try:
        if not request.POST.get("app", "").isdigit() or (request.POST.get("release") and not request.POST["release"].isdigit()):
            raise MobileTestingError("Choose a valid application and release.")
        app = get_object_or_404(MobileApp.objects.exclude(status="archived"), pk=request.POST["app"])
        if request.POST.get("synthetic") != "yes":
            raise MobileTestingError("Confirm public, synthetic test data only.")
        source = request.POST.get("source", "").strip() or app.default_branch
        if request.POST.get("release"):
            release = get_object_or_404(Release, pk=request.POST["release"], app=app)
            source = release.source_commit or release.source_branch or app.default_branch
        commit = start_session(app, request.POST.get("platform"), source,
                               request.POST.get("device"), request.POST.get("runtime"),
                               suite=request.POST.get("suite") == "yes")
        messages.success(request, f"Test requested for {commit[:12]}. Refresh to see the run.")
    except MobileTestingError as exc:
        messages.error(request, str(exc))
    return redirect("mobile_testing")


@login_required
def mobile_testing_detail(request, run_id):
    try:
        run = _api("GET", f"/repos/{_publisher_repo()}/actions/runs/{run_id}")
        if run.get("path", "").split("@")[0] != f".github/workflows/{WORKFLOW}":
            raise MobileTestingError("Not a mobile testing session.")
        artifacts = _api("GET", f"/repos/{_publisher_repo()}/actions/runs/{run_id}/artifacts").get("artifacts", [])
        return render(request, "publisher/mobile_testing_detail.html", {
            "run": run, "artifacts": artifacts, "active_statuses": ACTIVE,
        })
    except MobileTestingError as exc:
        messages.error(request, str(exc))
        return redirect("mobile_testing")


@login_required
@require_POST
def mobile_testing_stop(request, run_id):
    try:
        # Never cancel a deployment or release workflow.
        run = next((r for r in sessions() if r.get("id") == run_id), None)
        if not run or run.get("status") not in ACTIVE:
            raise MobileTestingError("No active mobile testing session found.")
        _api("POST", f"/repos/{_publisher_repo()}/actions/runs/{run_id}/cancel")
        messages.success(request, "Cancellation requested.")
    except MobileTestingError as exc:
        messages.error(request, str(exc))
    return redirect("mobile_testing")
