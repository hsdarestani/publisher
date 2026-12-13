# ZIEMER external demo accounts

The manual **TaskService ZIEMER external demo accounts** Publisher workflow targets
the existing `Muster Service · ERP-Demo` tenant. The dedicated ZIEMER review environment must approve the run before the production job uses
the established Publisher host identity and release lock. It requires the running
API and worker revision that was reviewed for this operation. Recheck that pin
against the application before accepting a new release revision.

## Provision

Create an RSA recipient certificate locally. OpenSSL prompts for a passphrase
to protect the private key.

```bash
umask 077
openssl req -x509 -newkey rsa:3072 -sha256 -days 45 \
  -subj '/CN=ZIEMER demo credential recipient' \
  -keyout ziemer-recipient.key -out ziemer-recipient.pem
openssl x509 -in ziemer-recipient.pem -outform DER | openssl base64 -A
openssl x509 -in ziemer-recipient.pem -noout -sha256 -fingerprint
```

On Publisher main, dispatch the workflow with `operation=provision` and paste
only the single-line public certificate into `recipient_certificate`. Compare the
validate job fingerprint to the local fingerprint before approving the dedicated ZIEMER review environment.

The job checks a new business login and a new customer login with passwords only.
It also checks customer isolation against a rehearsal request, administrative
denials, platform MFA, and access to a dedicated synthetic request, message and
Relay PDF. The workflow preserves the existing hosted rehearsal invoice and the
separate Relay canary. German is the application's default in a fresh browser.

After success, download the **ziemer-recipient-encrypted-credentials** artifact
within one day and extract the CMS file. Decrypt it directly into a protected
local file and import the two entries into your password manager.

```bash
umask 077
openssl cms -decrypt -binary -inform DER -in ziemer-credentials.cms \
  -recip ziemer-recipient.pem -inkey ziemer-recipient.key \
  -out ziemer-credentials.json
```

The passwords are generated on the host. The private key stays with the
recipient. GitHub receives the public certificate and the encrypted package.
A retry before the revocation deadline preserves the identities, passwords,
sample records and original deadline. Dispatch with the same recipient
certificate when repeating delivery.

## Rotate the current passwords

Dispatch `rotate-passwords` with the original recipient certificate and approve
the dedicated review job. The job replaces both passwords with unique,
random 14-character values and revokes sessions through native account
recovery. It keeps both identities and their original 30-day deadline.
A retry after completion republishes the same encrypted replacement passwords.
The password-only workforce policy requires the existing synthetic email domain.

## Manual 30-day revocation

The credential package states the UTC deadline. At or before that date,
dispatch `revoke-business` and `revoke-customer` separately and approve each
review job. Leave the certificate input empty. The native account recovery
command replaces the selected password with an undisclosed random value and
invalidates every session for that identity. Revocation checks that the issued
password is rejected and, when active, that the other identity can still sign in.
The synthetic data and account audit history remain available for the operator.
The application has no automatic account expiry for these identities.
