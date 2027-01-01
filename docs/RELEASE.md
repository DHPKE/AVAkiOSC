# Releasing AVAkiOSC

The source stays in the private repository `DHPKE/AvaScan` (folder `avakiosc`). The finished files go to the
public repository `DHPKE/AvaScanPorts`. Every device gets its updates from there, when somebody presses Update.

## The keys

- The private signing keys are in the folder `.avakiosc-signing` in the home folder of the release PC. The
  second one is a spare. Keep a copy of both offline.
- They never go into a repository, a package, a message or a chat.
- The public keys are written into the programs (`packaging/update/core.js` for the desktop app,
  `app/update-tool.py` for the kiosk). A program only installs what one of them has signed.
- If a key was seen by somebody else: release a version that no longer trusts it, signed with the other one.

## Steps

1. Set the new version in all of these; `release.js` refuses if they differ:
   - `package.json`, and `package-lock.json` (two places)
   - `app/nodeapps.py` (`VERSION`)
   - `electron/test-picture.html` and its copy in `app/avakiosc.py` (`<div class="version">`)

   It must be higher than every version that was published before.
2. Run the tests (`npm test` and the Python tests in `test/`).
3. Commit and push. The kiosk package is made from the last commit.
4. Build from exactly that commit and collect the packages in one folder, empty before you start
   (electron-builder writes into `dist`):
   - Windows: `npx electron-builder --win --publish never`
   - Linux: see below. **Never from a Windows drive** (`/mnt/c`): every file there counts as writable by
     everybody, and that would go into the packages that are installed as root
   - macOS on a Mac: `npx electron-builder --mac --publish never`
     Without a Mac, on Linux: `bash scripts/build-mac-on-linux.sh FOLDER` (zip only, see below)
5. Write a few lines about what is new into a text file, then:

       node scripts/release.js --dist FOLDER --key KEYFILE --notes NOTES.md

   It writes everything into `FOLDER/release` and prints the commands. It publishes nothing by itself.
   Read its warnings: a kind of device without a package is told that there is no package for it.
6. Run the printed commands in their order. `avakiosc.json` goes last: from then on the version is offered.
   If `gh release create avakiosc-v…` says that the release exists, stop and use a higher version. Never
   replace the packages of a published version.
7. Keep `FOLDER/release` of every version.

## The Linux packages

On Linux, from a fresh copy of the commit on the Linux disk (`REPO` is the clone of `DHPKE/AvaScan`):

    umask 022
    mkdir ~/avk-release
    git -C REPO archive HEAD:avakiosc | tar -x -C ~/avk-release
    cd ~/avk-release && npm ci && npx electron-builder --linux --publish never

Then, for both `.deb` files, this must print nothing (links always show all rights and are left out):

    dpkg-deb -c dist/FILE.deb | grep -v '^l' | grep -E '^.(....w|.......w)'

## macOS without a Mac

The script builds the zip for both kinds of Mac, signs it ad-hoc (no Apple certificate) and checks it: bundle,
version, links, rights, architectures and signatures. It keeps the included Node.js as the Node.js project signed
it. Only a Mac can show that the program starts, that macOS accepts the signatures
(`codesign --verify --deep --strict AVAkiOSC.app`) and that the Update button swaps the program and starts the
new one. Do that once before a zip made on Linux is published. There is no dmg this way, and a zip that somebody
downloads with a browser is held back by macOS (`xattr -cr /Applications/AVAkiOSC.app` releases it).

## What every later desktop version has to keep

The Update button of the version before restarts the new one and judges whether it started. Every version of the
desktop app has to write the file `update-started` into its user data folder within 3 minutes after its start (it
does so after 15 seconds, `confirm` in `electron/update.js`). Otherwise an AppImage or a Mac puts the former
version back. On Windows the helper expects `resources/update/version` with the new version and the uninstaller in
the program folder.

## After publishing

- `gh api repos/DHPKE/AvaScanPorts/releases/latest --jq .tag_name` must print `r` and a number. The web edition
  of AvaScan and the Enzo WebUI install from it. All releases of AVAkiOSC are prereleases and never "latest".
- https://github.com/DHPKE/AvaScanPorts/releases/tag/updates shows the new files, and the links work.
- This address gives the same file as `FOLDER/release/avakiosc.json`:
  https://github.com/DHPKE/AvaScanPorts/releases/download/updates/avakiosc.json
- On one test device of each kind you have: System page, "Check for updates", "Update". It must come back and
  say which version it was updated from.

## Taking a bad version back

Putting the former `avakiosc.json` back does **not** downgrade any device: a program only installs a higher
version. It only stops more devices from getting the bad one, so do it first:

    gh release upload updates --repo DHPKE/AvaScanPorts --clobber FORMER/get-avakiosc.sh
    gh release upload updates --repo DHPKE/AvaScanPorts --clobber FORMER/avakiosc.json
    gh release edit updates --repo DHPKE/AvaScanPorts --notes-file FORMER/notes-updates.md

Then publish a higher version with the fault repaired (or with the former program under a new number). That is
the only way for devices that already have the bad one.

A kiosk goes back by itself if the new version does not start, and so does an AppImage (on macOS this is not
tried yet). Windows goes back if the installation is cut off. Any other computer where the new version does not
start gets the former version by hand, with the installer from its release `avakiosc-v…`.
