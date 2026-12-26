# AppFlowy Builder

Release jobs build Flutter from a verified project prepared on private hosts.
Each platform receives the Dart sources, generated bindings, runtime assets and
the native binaries for its target. The controller collects a single revision
and sends the platform digests in a one-use release manifest. Builder never
needs access to the private source repository.

## Release inputs

The private controller starts all runs from the newest
[`builder-vN` tag](#builder-tags). It dispatches `release.yml` with a manifest
SHA-256.
Only the original, pinned workflow run may claim the manifest or a project.
Use `BUILDER_TS_CLIENT_ID` and `BUILDER_TS_AUDIENCE` as Actions variables. The
address of the private delivery service is part of the
[input action](.github/actions/release-input/action.yml), so that a change needs
a review. Scope the federated identity to this repository, its `builder-v*`
tags and the release workflow. Connect with `tag:builder`
and grant it only HTTPS to the private delivery service. Each runner validates
the input and disconnects before running Flutter. A failed transfer requires
a fresh dispatch. Automatic retries and standalone source builds are disabled.

The platform jobs expect `FIREBASE_OPTIONS_DART_BASE64` and
`BUILDER_CLIENT_DEFINES_JSON`. The latter contains the string values for
`UNSPLASH_ACCESS_KEY_A`, `UNSPLASH_ACCESS_KEY_B`, `UNSPLASH_SECRET_KEY_A`,
`UNSPLASH_SECRET_KEY_B`, `DRIVE_PICKER_APP_ID` and
`DRIVE_PICKER_DEVELOPER_KEY`. Only the last value may be empty. Use only
client configuration approved for embedding in a shipped application.
Android also needs `ANDROID_GOOGLE_SERVICES_JSON_BASE64` and iOS needs
`IOS_GOOGLE_SERVICE_INFO_PLIST_BASE64`. Keep signing material separate.
The job checks the application payload before upload. Compiled libraries
can still contain strings and linker symbols.

### Builder tags

Every merge to `main` starts
[Create Builder tag](.github/workflows/builder_tag.yml). Its summary links to the
changes since the last tag. The run then waits until a reviewer of the
environment `builder-tag` chooses **Review deployments** and **Approve and
deploy**. Everyone with write access can start the workflow, but only that
reviewer can let it create a tag. A newer merge replaces a run that still waits.

The environment admits only the branch `main`. Its secret `BUILDER_TAG_TOKEN` is
a fine-grained token of an admin, limited to this repository with **Contents**
read and write. A tag ruleset stops everyone except admins from creating, moving
or deleting these tags. It lets every token of an admin pass, so never store
another one as a repository secret. The release guide of the private controller
has the review steps and the setup commands.

### Shorebird on mobile and desktop

Standard builds keep the existing Flutter and signing steps. To enable
Shorebird, register separate apps for production and internal builds and set
`SHOREBIRD_APP_ID` and `SHOREBIRD_INTERNAL_APP_ID` to their UUIDs in Builder
Actions variables. Keep those IDs fixed for the lifetime of the releases.

Two GitHub environments hold the
[Shorebird service account keys](https://docs.shorebird.dev/code-push/ci/github/).
Limit both to the tags `builder-v*`. A key works for every app of its Shorebird
organization, so keep only the apps that this builder releases and patches there.

| Environment | Secret | Used by | Reviewers |
| --- | --- | --- | --- |
| `shorebird-release` | `SHOREBIRD_TOKEN` | Release and patch builds | Leave empty |
| `shorebird-production` | `SHOREBIRD_MANAGE_TOKEN` | Promotion, rollout and rollback | Required |

The federated identity must also accept jobs from the `shorebird-release`
environment, whose subject names the environment instead of the tag. Keep the
workflow and tag conditions.

Start builds from the private controller. Its verified manifest selects
one of three operations for the whole run.

| Operation | Result |
| --- | --- |
| `release` | Build a new native version, verify the packages and register the supported builds with Shorebird. Distribute these binaries to enable patching. |
| `dry-run` | Build a patch against the exact installed release and reject asset or native differences detected by Shorebird. |
| `patch` | Repeat the checks, then publish a Dart patch to `staging`. Record the patch number from each platform's run summary. |

Desktop releases still require the server compatibility policy and follow the
native update workflow. Both Linux packages ship together. Shorebird's
[Linux CLI](https://github.com/shorebirdtech/shorebird/blob/v1.6.162/packages/shorebird_cli/lib/src/artifact_manager.dart#L690-L694)
targets x64. Linux ARM64 uses the standard Flutter build and receives updates
through native releases. Patch jobs receive only the x64 Linux project.
Neither patch operation receives signing keys, uploads desktop update metadata
or creates a GitHub release.

Each platform job ends with **Wait for every selected platform**. It registers
its build with Shorebird only after every selected platform has been built,
tested and uploaded to the draft release. If one of them fails, the others stop
without registering. The macOS and Windows jobs start the packaged app first and
fail if it closes within 30 seconds. For Linux this includes the smoke tests on
both architectures. Its registration uses the tested x64 tarball and a one-day
encrypted artifact containing the Shorebird manifest and supplement. Keep the
same service account key until the run finishes.

Never publish the draft of a Shorebird release by hand. The publish job does it
once every platform is registered, and an app from an unregistered build can
never receive a hotfix. If the run fails after a platform has registered, check
the registrations in Shorebird first. Delete them and the draft to repeat the
same version if nobody received the files. Otherwise use a new version. Only
`register-linux`, within a day, and the final publish job can be re-run.

Before publishing the GitHub release, Builder saves the app UUID and each
platform's Shorebird release ID in the public `shorebird-registration`
artifact. Preserve it for the patch lifetime, up to 90 days. The controller
uses the original run and registration record for dry runs and staging.
Inspect the publication step if the controller loses contact. Slack
notifications are optional and have no effect on patch eligibility.

Keep the private controller's Dart-only source checks and frozen native
inputs in place. Ship native, dependency and asset changes in a new release.

Keep each release's app configuration, Flutter SDK and build number fixed.
Shorebird builds use strict patch verification. iOS, macOS, Windows and Linux
x64 use the `flavors.shorebird` version from the project's `.fvmrc`, 3.50.4 or
newer, with `pubspec.shorebird.lock`. Android uses the project's ordinary
`flutter` version and lockfile. Android builds before 3.50.4 omit Dart
obfuscation, because Shorebird cannot patch obfuscated builds of older versions
reliably. Standard builds retain it. Patch builds check that the preflight
resolved the packages of the release and reuse them for staging with `--no-pub`.
Shorebird builds of iOS and macOS also pin Xcode, so that a later patch can use
the same one. The summary of a release records the Flutter revision. Every iOS
and macOS summary records the Xcode version.

On iOS and macOS a patch reports how much of the app still runs the released
machine code. Builder refuses less than 90%. The Actions variable
`SHOREBIRD_MIN_LINK_PERCENTAGE` changes that limit for every patch. It takes a
whole number from 20 to 100. Delete it after the fix that needed it.

The signed macOS main app needs
`com.apple.security.cs.allow-unsigned-executable-memory` for Intel patches.
Nested code retains its original entitlements. Review the
[Shorebird release notes](https://github.com/shorebirdtech/shorebird/blob/v1.6.162/RELEASE_NOTES.md)
before upgrading the CLI pin across the build and management workflows.

After device testing, use Premium's **Shorebird** action on protected `main`.
Copy the selected platform's `registration` (app UUID/release ID), exact
release version and patch number from its successful Builder staging summary.
Each platform uses a distinct Shorebird version so it can pin its own
Flutter revision. Premium sends the commit of the tag as `expected_sha`. The
[management workflow](.github/workflows/shorebird_manage.yml) checks the
commit before checkout and verifies the registered release before the change
and again before reporting success. Keep these identifiers for rollback even
after the native release artifacts expire.

| Platform | Shorebird release version |
| --- | --- |
| Android ARM64 | `X.Y.Z+<original Android version code>` |
| iOS | `X.Y.Z+2`, or `X.Y.Z+1` for internal builds |
| macOS universal | `X.Y.Z+X.Y.Z` (Sparkle's increasing bundle version) |
| Windows x64 | `X.Y.Z+3` |
| Linux x64 | `X.Y.Z+4` |

Choose `internal_build=0` for the production app.
Use `promote` to move a staging patch to stable or `rollout` to increase its
coverage. Supply a percentage from 0.01 to 100 for either operation.
Use `rollback` with an empty percentage to withdraw the selected patch.
Internal builds (`internal_build=1`) use staging and only support rollback
here. A rollback never waits for another run, and its summary names the patch
that devices get next. Builder refuses to promote a patch older than the one on
stable. If a change is unconfirmed, inspect the patch and any
[track approvals](https://docs.shorebird.dev/code-push/guides/staging-patches/)
in Shorebird before retrying.

### Requirements for iOS

To build for iOS, set the following secrets in your repository:

- `IOS_CERTIFICATE_BASE64`
- `IOS_KEYCHAIN_PASSWORD`
- `IOS_PROVISION_PROFILE_BASE64`
- `IOS_WIDGET_PROVISION_PROFILE_BASE64`
- `IOS_SHARE_PROVISION_PROFILE_BASE64`
- `P12_PASSWORD`

The signing identity must support App Store distribution. Supply profiles for the
app, widget and share extension from the same team. Builder uses those profiles
to sign the staged Release targets and export the archive. If Flutter creates an
archive without an IPA, Builder retries export from that archive.
The release requires a signed IPA and a matching signed Xcode archive.
Download `AppFlowy-<version>.xcarchive.zip` from the Builder release and
open the extracted `Runner.xcarchive` in Xcode Organizer. The ZIP contains
the archive metadata and signed app, including its extensions. Debug symbols
and signing logs stay out of the release. The Actions artifact remains the IPA.

Internal builds use build number 1 and production builds use 2, so both can be
uploaded for one version. Upload the internal build first. In Organizer choose
**Custom** and turn off **Manage version and build number**, or upload the IPA
with Transporter. Check the number in App Store Connect afterwards. A changed
build number would disconnect the app from its Shorebird release.

For instructions on creating these secrets, refer to [GitHub's guide on deploying Xcode applications](https://docs.github.com/en/actions/deployment/deploying-xcode-applications/installing-an-apple-certificate-on-macos-runners-for-xcode-development).

### Requirements for Android

To build for Android, set the following secrets:

- `ANDROID_UPLOAD_KEYSTORE_BASE64`
- `ANDROID_UPLOAD_KEYSTORE_KEY_PASSWORD`
- `ANDROID_UPLOAD_KEYSTORE_STORE_PASSWORD`

Flutter regenerates the Android plugin list in release mode so the Java code
matches Gradle's runtime dependencies. Packaging stops if the lockfile changes.
Builder reports the failed format and recognized Gradle errors without exposing
the compiler log. A transient download or daemon failure retries that format once.

For instructions on creating these secrets, see [Flutter's deployment guide for Android](https://docs.flutter.dev/deployment/android#sign-the-app).

### Requirements for macOS

Every macOS native release produces universal, Apple silicon (ARM64), and Intel (x86_64)
packages as `AppFlowy-<version>-macos-<architecture>.dmg` and `.zip` assets,
where `<architecture>` is `universal`, `arm64`, or `x86_64`. Each package
contains `AppFlowy.app`. A private Xcode host supplies universal static
archives for macOS. Builder produces one universal app, then thins it
for each architecture before signing and notarizing all three packages.
Auto-update generates separate ARM64 and x86_64 appcasts. As before the
ARM64-only change, the ARM64 appcast points to the universal DMG and the x86_64
appcast points to the x86_64 DMG.

Shorebird macOS releases require Developer ID signing and notarization.
Standard builds can skip these steps if credentials are absent. Patch and
dry-run jobs receive no signing or notarization secrets.

Configure these signing secrets in Builder.

- `MACOS_CERTIFICATE_BASE64`
- `MACOS_CODESIGN_ID`
- `P12_PASSWORD` if the certificate archive is password-protected

Refer to [GitHub's guide on deploying Xcode applications](https://docs.github.com/en/actions/deployment/deploying-xcode-applications/installing-an-apple-certificate-on-macos-runners-for-xcode-development) for details.

Configure all three notarization secrets before starting a Shorebird release.

- `MACOS_NOTARY_PWD`
- `MACOS_NOTARY_USER`
- `MACOS_TEAM_ID`

For instructions on creating these secrets, see [this guide on notarizing a command-line tool with NotaryTool](https://scriptingosx.com/2021/07/notarize-a-command-line-tool-with-notarytool).

Example command for macOS notarization:

```sh
xcrun notarytool submit AppFlowy.dmg --apple-id [YOUR_APPLE_ID] --team-id [YOUR_TEAM_ID] --password [YOUR_APPLE_APP_SPECIFIC_PASSWORD] -v -f "json" --wait
```

### Linux architectures

The Linux workflow builds x86_64 and ARM64 natively on Ubuntu 22.04. GitHub's
`ubuntu-22.04-arm` and `ubuntu-24.04-arm` runners must be available to the
repository. The builder selects the frontend's existing
`production-linux-aarch64` profile for ARM64.

| Machine | Debian package | AppImage | Tarball |
| --- | --- | --- | --- |
| Linux x86_64 / amd64 | `AppFlowy-<version>-linux-x86_64.deb` | `AppFlowy-<version>-linux-x86_64.AppImage` | `AppFlowy-<version>-linux.tar.gz` |
| Linux ARM64 / aarch64 | `AppFlowy-<version>-linux-arm64.deb` | `AppFlowy-<version>-linux-arm64.AppImage` | `AppFlowy-<version>-linux-arm64.tar.gz` |

Each architecture also produces an RPM. The x86_64 tarball keeps its existing
name for release consumers. Linux ARM64 artifacts are suitable for ARM Ubuntu;
macOS ARM64 artifacts are a different operating-system build.

The ARM job bootstraps Flutter from the same upstream release tag.
Both architectures receive their own private production libraries.
Release upload waits for both builds, native Debian installation on Ubuntu
22.04/24.04/26.04 for each architecture, and native tarball/AppImage startup
on Ubuntu 24.04. RPM conversion and architecture metadata are checked; RPM
installation is not part of these Ubuntu gates. Logs and screenshots have
architecture-specific artifact names.

See [Linux packaging checks](.github/scripts/tests/README.md) for local checks.

### Desktop update metadata

The private controller generates `desktop-update.json` from the same
compatibility policy compiled into the application. Builder accepts the
release version and minimum server version for that exact source revision,
attaches the file to its release draft and preserves it as an Actions artifact.
Mobile-only builds omit it.

When promoting Builder packages to the public `AppFlowy-IO/AppFlowy` release,
copy this generated file unchanged alongside the installers before publishing
the release. Builder does not publish to that public repository automatically.
The server discovers the public release's `desktop-update.json` asset and
exposes its `minimum_server_version` to Desktop and Admin.

To generate the same file locally, run from the Desktop repository root:

```sh
python3 frontend/scripts/tool/generate_desktop_update_manifest.py \
  --version 0.14.9 --output desktop-update.json
```

### Windows PDF release gate

Before uploading either Windows package, the Windows build job extracts the
final ZIP and silently installs the generated Inno Setup EXE into a temporary
directory on its disposable runner. It checks that both payloads declare and
contain an x64 `pdfium.dll` beside `AppFlowy.exe`, then loads each payload's
own DLL in a separate process and renders a known PDF. The check compares
black and white pixels and requires identical application/PDFium hashes across
the ZIP and installed payload. Missing DLLs, load errors, crashes, timeouts,
and incorrect pixels stop both package uploads.

The `windows-pdf-release-smoke` artifact retains package hashes, probe logs,
the installer log, and rendered PNGs. This validates native PDF packaging and
rendering; release validation still needs an inline PDF check in the actual
AppFlowy UI. The script never launches AppFlowy or changes an existing account.
Run it only on a disposable Windows runner because the installer executes.

The `Test Windows PDF release gate` workflow validates the gate with real
PDFium and small Inno Setup fixtures, including a missing DLL in each package
and a DLL that lacks PDFium's exports. Unit tests run with
`python -m unittest discover -s scripts -p test_verify_windows_pdf.py -v`.

## Starting a release

Run **Prepare private native release** in the private Desktop repository.
First leave publication disabled to verify the selected inputs. For an actual
release, enable publication for the reviewed revision. The private controller
reports the link to Builder. Builder creates a draft and publishes it only
when all selected platforms pass. Missing prerequisites stop the release.
Check failed drafts before retrying. The release name includes the version,
short source SHA, Singapore time and run ID.

## Desktop auto-update checks

**Auto Update Workflow finishes before feed publication.** Select a tag such as
`0.15.1`. The default selection covers both Mac architectures, Windows x64 and
the Linux legacy notification.

1. Builder resolves the previous published stable version (for example,
   `0.15.0`), verifies its release installer and installs it on a standard hosted
   runner. It signs the target installer and generates the selected XML feeds.
2. A loopback HTTP server serves the candidate feed and the signed installer.
   Sparkle upgrades the installed Mac bundle and relaunches it. On Windows a
   test driver uses the previous installation’s WinSparkle DLL and matching key
   to run Inno Setup against the existing installation, then starts the updated
   executable. The tests check both requests, the installed target version and
   process startup. The app’s Flutter button and the live update API are outside
   this staging check.
3. **Verify staged upgrade** checks every selected XML filename and matches the
   installer digest to the successful upgrade evidence. The run saves the XML
   artifacts and a JSON record of their SHA-256 hashes. `testOnly=true` also
   accepts drafts. Staging keeps the reviewed Builder commit unchanged.
   Each future build receives its version from the private release manifest.
4. After the run succeeds, copy its XML artifacts unchanged to the same GitHub
   release. Run **Verify published desktop update** with the successful staging
   run ID. This read-only workflow checks the tagged and latest public URLs
   against the recorded hashes. For every selected native platform, the live
   API must return the correct version, enabled policy, exact appcast and matching
   installer for a client on the previous version. It allows up to 20 minutes
   for the server’s release cache to refresh.

| Selection | Feeds |
| --- | --- |
| `legacy` | `appcast-{os}-{arch}.xml`, discovered through GitHub’s latest release |
| `native` | `native-appcast-{os}-{arch}.xml`, discovered through the deployment’s update API |
| `both` | Both filenames for each native target, plus the Linux legacy feed when selected |

Both filenames must be attached even when their hashes match. Linux supports
only the legacy notification. See [Native updater CI](scripts/update_e2e/README.md)
for fixture coverage and rehearsal commands.

```sh
gh workflow run verify-published-desktop-update.yaml --repo AppFlowy-IO/AppFlowy-Builder \
  -f stagingRunId="$STAGING_RUN_ID"
```
