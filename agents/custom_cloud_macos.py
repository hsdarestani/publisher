#!/usr/bin/env python3
"""Cloud Mac wrapper that exposes short-lived Apple signing data to custom builds.

App Store Connect API keys, Distribution private keys and provisioning profiles
exist on the runner only for the duration of the claimed job. The distribution
private key is generated/stored encrypted by Publisher and imported into an
ephemeral macOS keychain; the profile is installed only for this build.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import shlex
import shutil
import subprocess
from pathlib import Path

from cloud_macos import CloudMacAgent


class CustomBuildMacAgent(CloudMacAgent):
    def _fetch_ios_signing(self, job_id):
        response = self.session.post(
            f"{self.server}/apps/agent-api/jobs/{job_id}/ios-signing/",
            timeout=45,
        )
        if response.status_code == 409:
            detail = ""
            try:
                detail = response.json().get("detail") or response.json().get("error") or ""
            except Exception:
                detail = response.text[:1200]
            suffix = f": {detail}" if detail else ""
            raise RuntimeError("Publisher iOS Distribution signing/profile is not provisioned yet" + suffix)
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _run_local(command, *, input_text=None, label=None):
        """Run a local signing command without ever echoing secret arguments.

        subprocess.CalledProcessError includes the whole argv, which may contain
        temporary keychain/P12 passwords. Convert failures to a sanitized error
        that contains only stdout/stderr from the command.
        """
        try:
            return subprocess.run(
                command,
                input=input_text,
                text=True,
                check=True,
                capture_output=True,
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "unknown error").strip()
            if len(detail) > 4000:
                detail = detail[-4000:]
            raise RuntimeError(f"{label or Path(command[0]).name} failed: {detail}") from None

    @staticmethod
    def _openssl3():
        candidates = [
            "/opt/homebrew/opt/openssl@3/bin/openssl",
            "/usr/local/opt/openssl@3/bin/openssl",
            shutil.which("openssl"),
        ]
        for candidate in candidates:
            if candidate and Path(candidate).exists():
                return candidate
        raise RuntimeError("OpenSSL is not available on Cloud Mac.")

    def _install_distribution_signing(self, job_id, workspace):
        signing = self._fetch_ios_signing(job_id)
        workspace = Path(workspace)
        key_pem = workspace / "APlusPublisherDistributionKey.pem"
        cert_der = workspace / "APlusPublisherDistribution.cer"
        cert_pem = workspace / "APlusPublisherDistribution.pem"
        p12_path = workspace / "APlusPublisherDistribution.p12"
        keychain_path = workspace / "APlusPublisherSigning.keychain-db"

        key_pem.write_text(signing["private_key_pem"])
        key_pem.chmod(0o600)
        cert_der.write_bytes(base64.b64decode(signing["certificate_content_base64"]))

        profiles_dir = Path.home() / "Library" / "MobileDevice" / "Provisioning Profiles"
        profiles_dir.mkdir(parents=True, exist_ok=True)
        installed_profiles = []
        target_profiles = {}
        bundle_profiles = {}

        profiles = signing.get("profiles") or [
            {
                "target_name": "",
                "bundle_id": signing["bundle_id"],
                "profile_name": signing["profile_name"],
                "profile_uuid": signing["profile_uuid"],
                "profile_content_base64": signing["profile_content_base64"],
            }
        ]
        for profile in profiles:
            profile_uuid = profile["profile_uuid"]
            profile_path = profiles_dir / f"{profile_uuid}.mobileprovision"
            profile_path.write_bytes(base64.b64decode(profile["profile_content_base64"]))
            profile_path.chmod(0o600)
            installed_profiles.append(profile_path)
            if profile.get("target_name"):
                target_profiles[profile["target_name"]] = profile["profile_name"]
            bundle_profiles[profile["bundle_id"]] = profile["profile_name"]

        keychain_password = secrets.token_urlsafe(32)
        p12_password = secrets.token_urlsafe(32)
        openssl = self._openssl3()
        self._run_local(
            [openssl, "x509", "-inform", "DER", "-in", str(cert_der), "-out", str(cert_pem)],
            label="Apple certificate conversion",
        )
        self._run_local(
            ["security", "create-keychain", "-p", keychain_password, str(keychain_path)],
            label="Temporary keychain creation",
        )
        self._run_local(
            ["security", "set-keychain-settings", "-lut", "21600", str(keychain_path)],
            label="Temporary keychain settings",
        )
        self._run_local(
            ["security", "unlock-keychain", "-p", keychain_password, str(keychain_path)],
            label="Temporary keychain unlock",
        )

        existing_raw = self._run_local(
            ["security", "list-keychains", "-d", "user"],
            label="Keychain list",
        ).stdout
        existing = []
        for line in existing_raw.splitlines():
            existing.extend(shlex.split(line.strip()))
        keychains = [str(keychain_path)] + [item for item in existing if item != str(keychain_path)]
        self._run_local(
            ["security", "list-keychains", "-d", "user", "-s", *keychains],
            label="Keychain search-list update",
        )

        # macOS Security can import an X.509 certificate and its matching
        # unencrypted PKCS#8/OpenSSL private key directly. Prefer this path so
        # we do not depend on PKCS#12 cipher compatibility between OpenSSL and
        # the macOS Security framework.
        direct_import_error = None
        try:
            self._run_local(
                ["security", "import", str(cert_der), "-k", str(keychain_path), "-t", "cert", "-f", "x509"],
                label="Apple Distribution certificate import",
            )
            self._run_local(
                [
                    "security", "import", str(key_pem), "-k", str(keychain_path),
                    "-t", "priv", "-f", "openssl",
                    "-T", "/usr/bin/codesign", "-T", "/usr/bin/security",
                ],
                label="Apple Distribution private-key import",
            )
        except RuntimeError as exc:
            direct_import_error = str(exc)

        identities = self._run_local(
            ["security", "find-identity", "-v", "-p", "codesigning", str(keychain_path)],
            label="Code-signing identity verification",
        ).stdout

        if "Apple Distribution" not in identities:
            # Fallback: OpenSSL 3's default PKCS#12 uses PBES2/AES, which some
            # macOS Security versions reject. -legacy emits the long-supported
            # 3DES/SHA-1 compatibility envelope while the contained RSA key and
            # Apple certificate themselves remain unchanged.
            self._run_local(
                [
                    openssl, "pkcs12", "-export", "-legacy",
                    "-inkey", str(key_pem), "-in", str(cert_pem),
                    "-out", str(p12_path), "-passout", f"pass:{p12_password}",
                    "-name", "A+ Publisher Apple Distribution",
                ],
                label="Legacy-compatible PKCS12 creation",
            )
            self._run_local(
                [
                    "security", "import", str(p12_path), "-k", str(keychain_path),
                    "-f", "pkcs12", "-P", p12_password,
                    "-T", "/usr/bin/codesign", "-T", "/usr/bin/security",
                ],
                label="Apple Distribution PKCS12 import",
            )
            identities = self._run_local(
                ["security", "find-identity", "-v", "-p", "codesigning", str(keychain_path)],
                label="Code-signing identity verification",
            ).stdout

        if "Apple Distribution" not in identities:
            suffix = f" Direct import detail: {direct_import_error}" if direct_import_error else ""
            raise RuntimeError("Apple Distribution signing identity is not available in the temporary keychain." + suffix)

        self._run_local(
            [
                "security", "set-key-partition-list",
                "-S", "apple-tool:,apple:", "-s", "-k", keychain_password,
                str(keychain_path),
            ],
            label="Apple key partition configuration",
        )

        return {
            "profile_paths": installed_profiles,
            "keychain_path": keychain_path,
            "target_profiles": target_profiles,
            "bundle_profiles": bundle_profiles,
            "temporary_files": [key_pem, cert_der, cert_pem, p12_path],
        }

    def _cleanup_distribution_signing(self, installed):
        if not installed:
            return
        try:
            subprocess.run(
                ["security", "delete-keychain", str(installed["keychain_path"])],
                check=False,
                capture_output=True,
                text=True,
            )
        finally:
            for path in installed.get("profile_paths", []):
                path.unlink(missing_ok=True)
            for path in installed["temporary_files"]:
                path.unlink(missing_ok=True)

    def _prepare_xcodegen_signing(self, workspace):
        """Create a short-lived source hook for explicit target signing.

        Native XcodeGen projects commonly leave CODE_SIGN_STYLE=Automatic in
        their source because a developer account is unavailable on hosted Macs.
        The Publisher endpoint already supplies the Distribution identity and
        one App Store profile per target. This helper makes those profiles the
        target settings immediately before XcodeGen runs, so Xcode never falls
        back to account-based development provisioning.
        """

        script = Path(workspace) / "prepare_ios_signing.py"
        script.write_text(
            '''from __future__ import annotations

import json
import os
import re
from pathlib import Path

profiles = json.loads(os.environ.get("IOS_TARGET_PROFILES_JSON", "{}"))
team_id = os.environ.get("IOS_TEAM_ID", "").strip()
if not profiles:
    raise SystemExit("No target provisioning profiles were supplied by Publisher.")

explicit = os.environ.get("IOS_PROJECT_YML", "").strip()
candidates = []
if explicit:
    candidates.append(Path(explicit))
candidates.extend(sorted(Path.cwd().glob("**/project.yml")))
project = next(
    (candidate for candidate in candidates
     if candidate.is_file() and all(f"  {target}:" in candidate.read_text() for target in profiles)),
    None,
)
if project is None:
    raise SystemExit("XcodeGen project.yml with all signing targets was not found.")

text = project.read_text()
for target, profile_name in profiles.items():
    target_re = re.compile(
        rf"(?ms)^  {re.escape(target)}:\\n.*?(?=^  [A-Za-z0-9_][^:]*:\\n|\\Z)"
    )
    match = target_re.search(text)
    if not match:
        raise SystemExit(f"XcodeGen target {target!r} was not found in {project}.")
    block = match.group(0)
    settings = re.search(r"(?m)^    settings:\\n", block)
    additions = [
        "      CODE_SIGN_STYLE: Manual",
        '      CODE_SIGN_IDENTITY: "Apple Distribution"',
        f"      PROVISIONING_PROFILE_SPECIFIER: {json.dumps(profile_name)}",
    ]
    if team_id and not re.search(r"(?m)^      DEVELOPMENT_TEAM:", block):
        additions.insert(0, f"      DEVELOPMENT_TEAM: {json.dumps(team_id)}")
    if settings:
        start = settings.end()
        block = block[:start] + "\\n".join(additions) + "\\n" + block[start:]
    else:
        block = block.replace(
            f"  {target}:\\n",
            f"  {target}:\\n    settings:\\n" + "\\n".join(additions) + "\\n",
            1,
        )
    text = text[:match.start()] + block + text[match.end():]

project.write_text(text)
print(f"Prepared explicit App Store signing for {len(profiles)} XcodeGen targets in {project}")
''',
            encoding="utf-8",
        )
        script.chmod(0o700)
        return script

    def build(self, job_id, job_type, payload, workspace):
        config = payload.get("build_config") or {}
        if job_type != "build_ios" or not config.get("ios_command"):
            return super().build(job_id, job_type, payload, workspace)

        apple = payload.get("apple") or {}
        missing = [key for key in ("issuer_id", "key_id", "private_key", "team_id") if not apple.get(key)]
        if missing:
            raise RuntimeError("iOS custom-build signing needs Apple credentials: " + ", ".join(missing))

        workspace = Path(workspace)
        key_path = workspace / f"AuthKey_{apple['key_id']}.p8"
        key_path.write_text(apple["private_key"])
        key_path.chmod(0o600)
        installed = None

        try:
            installed = self._install_distribution_signing(job_id, workspace)
            payload = dict(payload)
            config = dict(config)
            bundle_id = str(payload.get("bundle_id") or "")
            profile_specifier = installed.get("bundle_profiles", {}).get(bundle_id, "")
            if not profile_specifier:
                raise RuntimeError(
                    f"No installed App Store provisioning profile matches bundle id {bundle_id!r}."
                )
            custom_env = dict(config.get("env") or {})
            custom_env.update(
                {
                    "APPLE_API_KEY_PATH": str(key_path),
                    "APPLE_KEY_ID": apple["key_id"],
                    "APPLE_ISSUER_ID": apple["issuer_id"],
                    "IOS_TEAM_ID": apple["team_id"],
                    "IOS_BUNDLE_ID": bundle_id,
                    "IOS_SIGNING_STYLE": "Manual",
                    "IOS_TARGET_PROFILES_JSON": json.dumps(installed.get("target_profiles", {})),
                    "IOS_BUNDLE_PROFILES_JSON": json.dumps(installed.get("bundle_profiles", {})),
                    "IOS_PROVISIONING_PROFILE_SPECIFIER": profile_specifier,
                    "IOS_CODE_SIGN_IDENTITY": "Apple Distribution",
                    "IOS_SIGNING_KEYCHAIN": str(installed["keychain_path"]),
                }
            )
            custom_env["IOS_PROJECT_YML"] = "apps/ios/project.yml"
            config["env"] = custom_env
            prepare_script = self._prepare_xcodegen_signing(workspace)
            config["ios_command"] = (
                f"python3 {shlex.quote(str(prepare_script))} && "
                + str(config["ios_command"])
            )
            self.log(
                job_id,
                f"Publisher signing material installed for {len(installed.get('target_profiles', {}))} iOS targets; using explicit App Store profiles.",
                18,
            )
            payload["build_config"] = config
            return super().build(job_id, job_type, payload, workspace)
        finally:
            self._cleanup_distribution_signing(installed)
            key_path.unlink(missing_ok=True)


def main():
    server = os.getenv("PUBLISHER_URL", "https://publisher.smarbiz.sbs")
    max_jobs = int(os.getenv("PUBLISHER_MAX_JOBS", "3"))
    CustomBuildMacAgent(server, max_jobs=max_jobs).run()


if __name__ == "__main__":
    main()
