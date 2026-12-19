# Yoruba Logic Keyboard — release and updater setup

## How the updater works

The application reads `version.json` from the existing raw GitHub URL:

`https://raw.githubusercontent.com/pfrosh/DP-key4GeniusTechNg/main/version.json`

The release workflow generates this file after building the binaries. It includes:
- the version number;
- the legacy `download_url` stem used by already-installed older versions;
- exact Windows, Linux and macOS asset URLs;
- SHA-256 checksums calculated from the actual published files.

The workflow publishes the manifest as a GitHub Release asset and then commits the same manifest to `main`, so both new and older installed applications can discover the release.

## Publish a release

1. Commit the updated `yorubaLogicKeyboard.py`, `word_frequency.json`, `requirements.txt`, and `.github/workflows/exebuild.yml` to `main`.
2. Keep the current live `version.json` in place. Do not replace it with `version.json.template`.
3. Create and push a new tag, for example:

   ```bash
   git tag v1.0.2
   git push origin v1.0.2
   ```

4. GitHub Actions builds `Keyboard.exe`, `Keyboard.deb`, and `Keyboard.dmg`.
5. The release job creates a GitHub Release, attaches all three files plus `version.json`, and updates `version.json` on `main`.
6. Check the Actions run and the Releases page. The release must contain all four assets.

The workflow computes SHA-256 checksums from the exact binaries being published. Do not manually enter checksums.

## GitHub settings

- The workflow must be saved at `.github/workflows/exebuild.yml`.
- Allow GitHub Actions to write repository contents/releases. The release job requests `contents: write`.
- Use a new tag for each release; do not move an existing tag to a different build.

## Updater behavior and limits

- Windows portable EXE: downloads the asset, verifies its SHA-256, then uses a detached PowerShell helper to replace the running EXE and restart it. The EXE must be in a folder writable by the current user.
- Linux DEB and macOS DMG: opens the correct release asset in a browser; package installation remains a manual OS-level step.
- The updater does not elevate privileges. An EXE under a protected folder such as `Program Files` will not self-update.
- Code signing and macOS notarization are not configured.
- The workflow has not yet been run on GitHub. Do not announce platform support until the resulting builds have been tested on their target operating systems.
