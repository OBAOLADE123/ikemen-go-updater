# Ikemen GO Updater

A small Windows app that installs, updates or switches Ikemen GO versions straight from the official GitHub releases ([ikemen-engine/Ikemen-GO](https://github.com/ikemen-engine/Ikemen-GO)). It keeps your roster, stages, screenpack and settings safe while it does this.

![Main window](screenshots/main-window.png)

## Features

### Browse every release
- Lists stable versions, release candidates, nightly builds and branch builds.
- Shows which version you have installed and which is the latest stable.
- If the nightly you installed has been rebuilt since, it's marked **newer build!**.

### Changelog summaries
- Each release gets a quick count of its changes (e.g. "3 new features · 20 bug fixes"), followed by breaking changes, features and fixes. RC boilerplate and PR/author noise are stripped out.
- Changes that touch your files (select.def, system.def, fight.def, config, screenpack, lifebars) get their own **⚠ Worth checking before you update** list.
- Nightly and branch builds have almost no release notes, so for those the app lists the commits since the last stable release.
- The original notes are in the **Full changelog** tab, and the downloadable files are in the **Files** tab.

![Nightly summary](screenshots/nightly-summary.png)

### Safe installs
- **Default content:** it doesn't add the default Kung Fu Man characters or the default stages (both optional).
- **Never overwritten:** anything in `save/` (config.ini, stats, replays), and any character, stage or sound you already have.
- **select.def, system.def and fight.def:** you choose **Keep mine**, **Merge** or **Replace** for each one (see below).
- **Keep my screenpack / lifebar art:** keeps your existing system/fight graphics, sounds and fonts, and the files in your screenpack folder (the app reads the folder from `save/config.ini`).
- **Your own list:** you can add extra paths that are never overwritten, e.g. `data/common.const, external/mods/*`.
- **Nothing is ever deleted.** A review screen lists every file and what will happen to it before anything changes.
- The download is checked against the release's SHA256SUMS.txt. Downloads are cached, so switching back and forth between versions is quick.

![Review screen](screenshots/review-changes.png)

### select.def / system.def / fight.def modes

| Mode | What happens |
|---|---|
| **Keep mine** (default) | Your file stays exactly as it is. |
| **Merge** | Starts from the release's new file and puts yours back into it. For select.def, your `[Characters]`, `[ExtraStages]` and story sections are copied exactly, and your `[Options]` values are restored. For system.def and fight.def, every value you set is restored, settings and sections only you had are kept, and `[Begin Action]` animations come from your file. New menu items come in **commented out**, so menu entries you removed stay removed. The release's original file is saved in the backup folder. |
| **Replace** | Uses the release's file as-is. Yours is backed up first. |

If a file doesn't exist in your folder yet, the release's copy is simply added.

![File modes](screenshots/def-file-modes.png)

### Backups and undo
Every file that gets replaced is backed up first, to `updater_backups/` inside your Ikemen GO folder. **Restore a backup…** puts the old files back and removes the files the update added, so you're back on the version you had before.

![Restore a backup](screenshots/restore-backup.png)

### Links
The app has buttons for the [Ikemen GO website](https://ikemen-engine.github.io/), the docs wiki, the GitHub repo and the Discord.

## How to use

1. Download `IkemenGOUpdater.exe` and run it. Windows SmartScreen may warn you because the exe isn't code-signed; choose **More info → Run anyway**.
2. Click **Browse…** and select your Ikemen GO folder (the one containing `Ikemen_GO.exe`).
3. Pick a release in the list and read its summary.
4. Set the update options, then click **Install / switch to selected release…**.
5. Check the review screen and click **Install**.

Close Ikemen GO before you update. The app will tell you if it's still running.

**GitHub limit:** GitHub allows 60 anonymous API requests an hour. The release list is cached, so normal use stays well under that. If you ever hit the limit, add a free token under **Tools → GitHub token**.

## Building from source

The app is one Python file that only uses the standard library (tkinter, urllib, zipfile).

- **Run it directly:** `python ikemen_updater.py`. This works on Windows, Linux and macOS, and on Linux/macOS it picks the matching release zip.
- **Build the exe:** install Python 3.10+ from python.org, then double-click `build_exe.bat`. The exe is created in `dist/`.
- **Automatic builds:** `.github/workflows/build.yml` builds the exe on GitHub on every push to `main`. When you push a tag such as `v1.0.0`, it also attaches the exe to a GitHub release.

## Files

| File | What it is |
|---|---|
| `IkemenGOUpdater.exe` | The ready-to-run app |
| `ikemen_updater.py` | Source code |
| `ikemen_updater.ico` | App icon |
| `version_info.txt` | Version details embedded in the exe |
| `build_exe.bat` | Builds the exe with PyInstaller |
| `.github/workflows/build.yml` | Automatic build on GitHub |
| `screenshots/` | Images used in this README |

## Credits

Ikemen GO is made by the [ikemen-engine](https://github.com/ikemen-engine) team. This updater is an unofficial tool that downloads their official releases.
