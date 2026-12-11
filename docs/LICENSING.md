# AskRex licensing and contributions

The project is public and source-available. The intended policy is free
personal/noncommercial use, meaningful community participation, and separate
permission for commercial exploitation of new covered code. The binding terms
are in [LICENSE](../LICENSE); this guide does not change them.

## Practical examples

| Scenario | Treatment for newly licensed material |
| --- | --- |
| Use at home or share a hobby fork for noncommercial use | Permitted |
| University, charitable or government use within the base license | Permitted |
| Paid developer fixes a bug and contributes a patch | Permitted |
| Vendor develops, tests or sells an independent integration communicating through documented interfaces | Permitted within the additional permission |
| Vendor sells AskRex itself, bundles new covered code in a paid product, or hosts AskRex commercially | Separate written license needed |
| Company runs covered AskRex material in ordinary business production, outside the integration exception | Separate written license needed |
| Use of previously MIT-licensed code under its original grant | Original MIT rights remain available |

See the full license for boundaries and notices. Integration permissions do
not make unrelated third-party software or AI models commercially licensable.

## Contributor permission

For original material submitted after the policy takes effect, contributors
must explicitly confirm the following before their contribution is merged:

- I have the right to submit my contribution and grant the permissions below.
  If another party owns or controls relevant rights (for example my employer),
  I have obtained its authorization. I identify third-party material and its
  original license and notices rather than granting rights I do not own.
- I license my original contribution to recipients under the project LICENSE,
  including its additional permission.
- I retain ownership of my contribution and grant James Ramsey, as AskRex's
  maintainer, a perpetual, worldwide, nonexclusive, royalty-free, irrevocable
  copyright license to use, reproduce, modify, prepare derivative works,
  distribute, publicly display and perform, and sublicense my original
  contribution under the project license or other terms, including commercial
  terms. I also grant the corresponding nonexclusive, worldwide, royalty-free,
  irrevocable, sublicensable patent license for patent claims I can license
  that are necessarily infringed by my contribution alone or by its combination
  with the project as submitted. These grants do not transfer ownership.

Use the pull request acknowledgment or provide equivalent explicit written
acceptance. A maintainer must record the contributor identity, the contribution
revision, the exact terms accepted (an immutable Git commit or blob reference),
and the explicit acceptance before merging;
a bot or a commit author field is not proof of permission. Dependency-only
updates preserve upstream licenses and do not require a bot to claim ownership
of upstream code. Other exceptions require documented rights review.

This process is prospective, not an assertion that past contributors assigned
copyright or agreed to commercial relicensing. Existing MIT permissions and
separately licensed material are preserved. A commercial license must not
promise rights the project cannot grant.

## Commercial licensing

Contact the project maintainer (@Blueibear on GitHub) privately with the
intended use, distribution and integration details. Commercial terms are
negotiated separately; no price or approval is implied. The project license
does not grant trademark rights.

## Separate upstream license restrictions

The following preliminary findings are based on the repository dependency
manifests and the upstream terms; they are not a complete software bill of
materials (SBOM) or legal clearance for a release.

| Component | Verified upstream terms | Release implications |
| --- | --- | --- |
| Coqui XTTS v2 weights and output | [Coqui Public Model License](https://huggingface.co/coqui/XTTS-v2/blob/main/LICENSE.txt) | Noncommercial terms cover the model and its output; an AskRex commercial license cannot override them. The model remains optional in the managed desktop Voice profile. |
| openWakeWord | [Apache-2.0 code; CC BY-NC-SA 4.0 included pretrained models](https://github.com/dscripka/openWakeWord#license) | The managed Voice dependency manifest includes openWakeWord. Audit the exact installed weights, notices, training-data rights, and distribution. Commercial wake-word operation needs a separately cleared model. |
| Coqui TTS library | [MPL-2.0 source](https://github.com/idiap/coqui-ai-TTS) | Keep applicable library notices and comply with source obligations for covered files; distinguish library rights from model rights. |
| Inter font | [SIL OFL 1.1](https://github.com/rsms/inter/blob/master/LICENSE.txt) | The GUI declares @fontsource/inter. Include applicable font notices with distributed assets and retain the font's independent terms. |
| FFmpeg | [Upstream legal and build guidance](https://ffmpeg.org/legal.html) | Inspect the exact binary's configuration, notices, source availability, and distribution obligations, including the managed runtime's imageio-ffmpeg dependency. |

Also inventory all resolved Python, npm, container and mobile dependencies,
packaged binaries, models, sample audio, branding, icons, external services,
and vendored source, including transitive dependencies. Treat unknown or
conflicting license terms as unresolved, not as permission to distribute.
Do not offer a commercial profile containing restrictive models without
independent clearance or a replacement; document the selected model terms
and confirm them again when the artifact or model changes.

## Transition and release checks

Before accepting the change on master, the maintainer should verify the
copyright and contributor provenance of the proposed new licensing scope,
review the additional permission and contributor grant with qualified
software licensing counsel, confirm all previously published and separately
licensed materials retain their notices, and review dependencies and AI
model terms. New material may not be represented as commercially licensable
unless those rights are established.

Record the exact final pre-transition master commit and any other earlier
MIT-licensed public branches, tags and releases in the transition record.
The known baseline in LICENSE is evidence, not the exclusive boundary.
Keep a provenance record for imported code, assets, contributor grants and
AI-assisted changes; commit author identities alone do not prove ownership.

The transition does not rewrite history, remove old release downloads or
change the MIT grants on prior publicly available copies. Verify source
distributions, Python wheels, containers and desktop packages include the
applicable license and original MIT notice; independently verify the same
for mobile or other distribution paths before their next release.
