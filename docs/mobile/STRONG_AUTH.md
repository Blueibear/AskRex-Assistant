# Mobile Strong Authentication (S8)

Status: desktop and server source implemented. Native iOS build and physical verification are pending.

## Security boundary

Pairing proves that a phone possesses its enrolled P-256 private key. It does
not authorize a privileged operation by itself. High- and critical-risk mobile
actions require a fresh, action-bound strong-authentication exchange.

The server owns:

- action allowlisting and canonicalization;
- risk classification;
- required capability scope and live user permission checks;
- challenge, nonce, expiry, and single-use state;
- current session/device/grant/version/desktop binding;
- proof verification, approval consumption, and audit records.

Client-supplied risk labels, biometric flags, timestamps, scopes, roles, or
permissions never grant authority.

## Protocol

1. The client submits one structured action to
   `POST /mobile/auth/strong-auth/challenge`.
2. The server canonicalizes the exact action, assigns risk and scope, validates
   the current paired session/grant, and issues a 90-second challenge.
3. The phone signs the `AskRex-Strong-Auth-v2` transcript with its separately
   enrolled presence key, whose Secure Enclave access control requires Face ID,
   Touch ID or the device passcode for each private-key use (see "Key-bound
   presence" below). The pairing key is never accepted for this step.
4. `POST /mobile/auth/strong-auth/verify` verifies the signature and current
   grant, then returns a separate 45-second approval ID.
5. The exact execution route atomically consumes that approval before invoking
   the action. A changed action, another session/device/user/grant, expiry, or
   replay is denied.

The signed transcript binds:

- challenge ID and nonce;
- canonical action name and SHA-256 action hash;
- server-owned risk level and required scope;
- desktop, session, user, device, grant, and grant version;
- challenge expiry;
- presence key ID (SHA-256 of its canonical SPKI), presence enrollment version,
  presence policy version and key role (`presence`).

## Key-bound presence (strong-auth v2, contract `2026-11-22.combined.4`)

The phone holds two P-256 keys. The pairing key proves device possession for
pairing and session activation and signs without a prompt. The presence key is
created by the native module in the Secure Enclave with
`[.privateKeyUsage, .userPresence]` and `WhenPasscodeSetThisDeviceOnly`, so the
OS requires Face ID, Touch ID or the passcode at each signing operation.

Enrollment (`rex/mobile_api/presence.py`):

1. `POST /mobile/auth/presence/enroll-challenge` issues a 120-second,
   single-use challenge bound to the paired session, user, device, grant and
   desktop.
2. The phone signs `AskRex-Presence-Enroll-v1` with both keys and submits
   `POST /mobile/auth/presence/enroll`. The server verifies both signatures,
   rejects a presence key equal to any pairing key or already registered, and
   stores a `pending` enrollment.
3. The owner opens **Mobile Pairing** on Rex desktop, selects the pending
   request, and compares its code to the iPhone's code in the native desktop
   confirmation dialog. The code is the first 12 hex characters of the
   presence key ID. The bridge scopes enrollment requests and decisions to
   the active desktop user. Approval rotates any earlier active key and
   activates the new one with the next enrollment version.

A fresh challenge and dual proof for the same pending key and unchanged
device grant return the existing request. Each challenge is still single use.
When the same device proves possession of a retired key, enrollment returns
`409 PRESENCE_KEY_RETIRED`. The app can discard that matching local key and
the person must explicitly start a new enrollment. This never approves a key.

Challenges are issued only for devices with an active presence key
(`403 PRESENCE_ENROLLMENT_REQUIRED` otherwise). Verification uses the stored
active presence key with the same key ID and version; approval consumption
rechecks it. Rotation, revocation and legacy v1 rows fail closed. There is no
switch that re-enables v1. Existing devices keep ordinary features and must
enroll before approving high-risk actions. `GET /mobile/auth/session` reports
`presence` (`status`, `key_id`, `enrollment_version`, `policy_version`).
When a replacement is pending while the earlier key is active, the same
projection includes `pending_key_id`.

Assurance boundary: enrollment proves possession of both keys and binds the
presence key to an approved device. It does not remotely attest that the key
is in the Secure Enclave or that its access control requires presence; a
modified client could register an unprotected key. The protection holds for
the genuine app. App Attest does not attest arbitrary CryptoKit key access
control, and no attestation is claimed. A protected key operation also does
not prove the person understood the action; the app shows the exact target
and operation, and the server binds the signature to the exact action hash.

A verified proof is not evidence that the requested action succeeded. The
execution response independently reports `verified`, `attempted_unverified`,
`denied`, or `failed` based on the real action/readback lifecycle.

## Current action surface

`home_assistant_call_service` is the first enabled privileged mobile action.
Its action object contains exactly `domain`, `service`, `entity_id`, and
optional `data`. Domain/service are normalized and the entity domain must
match. Unknown, malformed, unsupported, or prohibited Home Assistant actions
fail before a challenge is issued.
The canonical command route is `POST /mobile/home/command`. It consumes the
approval, revalidates the principal, executes through the shared Home Assistant
mutation policy/readback service, and removes internal confirmation tokens from
the response.

Free-form Home Assistant transcript routing and post-processing are desktop
only while a mobile action context is active. Mobile pre-LLM tool dispatch is
also read-only. These restrictions prevent an unstructured transcript from
bypassing the exact action hash.

When structured chat discovers a privileged action without a valid approval,
HTTP and SSE return `STRONG_AUTH_REQUIRED` with:

- the complete signable challenge;
- the exact canonical action to execute;
- the canonical execution path and approval field.

The original chat message is terminally recorded as requiring strong auth. The
client verifies the challenge and executes the returned structured action; it
does not rerun the language model and hope it reconstructs the same action.

## Persistence and privacy

`mobile_strong_auth_challenges` stores protocol binding fields, action hashes,
expiry, verification, approval, and consumption timestamps. It does not store
raw action payloads, signatures, biometric data, passwords, or private keys.

`mobile_strong_auth_audit` stores event type, identities, action hash, risk,
reason, and timestamp. Denials, replay, expiry, verification, and consumption
are auditable without logging the action body or cryptographic proof.
## Validation status

Automated coverage includes canonicalization, risk classification, scope and
permission intersection, wrong-session/device/grant denial, invalid signature,
expiry, replay, changed action, revocation, audit privacy, route validation,
HTTP/SSE challenge delivery, nested authorization layers, and truthful Home
Assistant execution outcomes.

The physical mobile factor is not verified in this repository. The mobile app
must still:

- require Face ID/passcode for high and critical actions and fail closed on
  unavailable, cancel, error, or timeout;
- sign the exact server transcript using its non-exportable presence key;
- verify and consume the returned approval through pinned HTTPS;
- display the exact action/risk before approval;
- handle expiry, revocation, changed action, and replay without fallback.

Those checks require the mobile repository, an Xcode development build, and a
physical iPhone. They must remain labeled pending until exercised successfully.
