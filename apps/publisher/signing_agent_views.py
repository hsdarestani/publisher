from __future__ import annotations

import hashlib

from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .cloud_auth import github_cloud_agent
from .models import BuildAgent, Job
from apps.signing.services import ensure_be_different_ios_signing_bundle, ensure_ios_signing_bundle


def _agent_from_request(request):
    token = request.headers.get("X-Agent-Token", "")
    if token:
        agent = BuildAgent.objects.filter(
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            enabled=True,
        ).first()
        if agent:
            return agent
    return github_cloud_agent(request)


@csrf_exempt
@require_POST
def ios_signing_material(request, job_pk):
    """Return signing data only to the agent currently executing this iOS job.

    The endpoint is intentionally job-scoped. It never renders credentials in
    the Publisher UI and the Cloud Mac runner discards them after the build.
    """

    agent = _agent_from_request(request)
    job = get_object_or_404(
        Job.objects.select_related("app", "app__apple_account"),
        pk=job_pk,
    )
    if not agent or agent.current_job_id != job.pk or job.type != "build_ios":
        return JsonResponse({"error": "unauthorized"}, status=401)

    app = job.app
    try:
        if app.slug == "be-different":
            distribution, profiles = ensure_be_different_ios_signing_bundle(app)
        else:
            distribution, profiles = ensure_ios_signing_bundle(app)
    except Exception as exc:
        return JsonResponse(
            {"error": "ios_signing_not_configured", "detail": str(exc)},
            status=409,
        )

    dist_data = distribution.get_credentials()
    required = {
        "private_key_pem": dist_data.get("private_key_pem", ""),
        "certificate_content_base64": dist_data.get("certificate_content_base64", ""),
        "profiles": profiles,
        "bundle_id": app.bundle_id,
    }
    if not required["private_key_pem"] or not required["certificate_content_base64"] or not profiles:
        return JsonResponse({"error": "ios_signing_incomplete"}, status=409)
    if any(not profile.get("profile_content_base64") for profile in profiles):
        return JsonResponse({"error": "ios_signing_incomplete"}, status=409)
    return JsonResponse(required)
