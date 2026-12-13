# ISO Builder

Build unattended Linux installer ISOs from your terminal.

`iso_builder.py` takes an official installer ISO, embeds an answer file (a Debian
*preseed*, a Red Hat style *kickstart* or an Ubuntu *autoinstall*) and an optional
first-boot script, and writes a
new bootable ISO. Boot a machine from it and the system installs itself — no questions
asked. The tool can also download and verify the
source ISO and write the result to a USB stick or a CD/DVD.

It has a keyboard-driven terminal interface, and everything it does is also available
from a plain command line for scripts.

![ISO Builder: choosing ISO and profile, then a build from the command line](demo.gif)

## What it is for

- **Kiosk machines** – the included profile installs Debian 13 on arm64 and boots
  straight into Chromium in kiosk mode showing a dashboard (built for a Zabbix screen).
- **Repeatable server installs** – the second profile installs a minimal Debian with
  SSH and sudo on amd64.
- **Rocky Linux, AlmaLinux, Fedora** – the third profile does the same with a kickstart.
- **Ubuntu Server and Devuan** – a profile each, with autoinstall and preseed.
- **Your own setups** – a profile is just an answer file plus an optional shell script
  that runs once on first boot.

## Features

- Downloads source ISOs and checks their SHA256 against the vendor's checksum list
- Notices when a release was replaced by a newer point release and follows it
- Debian, Devuan, Kali: embeds the preseed in the installer initrd (default), or as a file on the ISO
- Rocky, AlmaLinux, Fedora: adds the kickstart and points every boot entry at it
- Ubuntu Server: adds the autoinstall data and switches the boot entries to it
- Builds BIOS + UEFI hybrid images for x86 and UEFI images for arm64 and others
- Writes the ISO to a USB stick, with several guards against picking a system disk,
  or burns it to CD/DVD (drive and inserted medium are detected; not tested on real hardware yet)
- Interface in German, Swiss German, English, Spanish, French, Russian and Japanese
- Every error is reported as a readable message, not a traceback

## Requirements

- Linux (developed on Debian 13)
- Python 3 (tested with 3.13)
- `xorriso` and `cpio`
- Root privileges only for writing to a USB stick (a CD/DVD burner needs write access
  to the drive, usually membership in the group `cdrom`)

## Installation

```bash
git clone https://github.com/rtulke/isobuilder.git
cd isobuilder

sudo apt install xorriso cpio

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## First start

```bash
./iso_builder.py
```

The program finds the `.venv` folder next to it and uses it by itself, so there is nothing
to activate. It needs Textual 8 or newer; the `python3-textual` package of Debian 13 is too
old, which is why the packages are installed into `.venv`.

The very first start asks for the interface language. After that the program opens on
the first step that still needs an answer – on a fresh installation that is the ISO list:
choose an ISO and it is downloaded and verified right away.

## Using the interface

```
╭─ Steps ────────────────╮╭─ Build ISO ───────────────────────────────────╮
│                        ││                                               │
│  1  ISO             ✓  ││  ISO      Debian 13 Trixie amd64 NETINST      │
│  2  Profile         ✓  ││  Profile  Debian NetInstall — minimal, amd64  │
│  3  Build ISO          ││                                               │
│  4  Write              ││  Build method:                                │
│  ────────────────────  ││  Default — embed the preseed in the initrd    │
│  5  Templates          ││                                               │
│  6  Settings           ││  Output ISO (path):                           │
│                        ││  output/debian_netinstall-amd64.iso           │
╰────────────────────────╯╰───────────────────────────────────────────────╯
 b Start build   esc Steps   q Quit
```

The steps are on the left, the chosen step on the right. A check mark shows what is
done. There are no buttons: the bar at the bottom always lists the keys that work in the
current view.

| Key | What it does |
|---|---|
| `1` … `6` | jump to a step, the templates or the settings |
| `↑` `↓` `Enter` | move and choose |
| `Tab` / `Esc` | switch between the two columns / back to the steps |
| `q` | quit |

- **1 ISO** lists the ISOs that are already downloaded. If exactly one is there it is
  selected automatically. More sources are under *Settings → ISO sources*.
- **2 Profile** – `n`, `e`, `Del` manage profiles. Below the profiles are the files of
  the marked profile: `Tab` moves there, `e` opens the answer file or the first-boot
  script in a built-in editor (`Ctrl+S` saves). In the profile form both files are picked
  from the list of files in `templates/`; *other path …* takes any other file.
- **3 Build ISO** – `b` starts the build. An existing file is only replaced after you
  confirm. The build method applies to preseed profiles; kickstart and autoinstall have
  only one.
- **4 Write** – lists USB sticks and CD/DVD burners with the inserted medium. The list
  follows devices that are plugged in or removed by itself (`r` re-reads it on demand);
  `w` writes or burns.
- **5 Templates** – all answer files and first-boot scripts in `templates/`; for the
  marked file the profiles that use it are listed with ID and name: `e` edits, `n` creates, `d` duplicates, `r` renames (the
  profiles that use the file follow), `Del` deletes (refused while a profile uses it).
- **6 Settings** – language, colour theme, build defaults, ISO sources.

Sub-views such as the editor or the source list open over the right-hand column; `Esc`
goes back.

### The editor

The built-in editor works like a small vi. It starts in normal mode; the line at the
bottom shows the mode, the position and the most important keys.

| Keys | What they do |
|---|---|
| `i` `a` `I` `A` `o` `O` | insert: before / after the cursor, at the start / end of the line, on a new line below / above |
| `Esc` | back to normal mode; in normal mode it closes the editor |
| `h` `j` `k` `l`, arrows | move |
| `0` `$` | start / end of the line |
| `w` `b` `e` | next word / previous word / end of the word |
| `gg` `G` `:12` `12G` | first line / last line / line 12 |
| `/text` `?text` | search forwards / backwards (a regular expression) |
| `n` `N` | next / previous match |
| `dd` `yy` `cc` | delete / copy / replace the line |
| `dw` `cw` `yw` | delete / replace / copy a word (also `d$`, `c$`, `y$`, …) |
| `x` `r` | delete / replace the character |
| `D` `C` | delete / replace the rest of the line |
| `p` `P` | paste after / before |
| `J` | join the line with the next one |
| `>>` `<<` | indent / unindent the line |
| `v` `V` | select text / whole lines; then `y` copies, `d` deletes, `>` `<` indent |
| `u` `Ctrl+R` | undo / redo |
| `:s/old/new/` `:s/old/new/g` | replace in the line: the first / every match |
| `:%s/old/new/g` | replace in the whole file; `:1,20s/…` in lines 1 to 20; after `V` in the selected lines |
| `:w` `:q` `:wq` `:x` `:q!` | save / close / save and close / close without saving |
| `Ctrl+S` | save, in every mode |
| `F1` `:help` | show all keys |

A number in front repeats a command: `3dd` deletes three lines, `5j` moves five lines
down, `2yy` copies two lines.

Search and replace take regular expressions (`^#`, `foo|bar`, `\d+`); a text that is not
a valid expression is taken literally. In the replacement `&` is the whole match and
`\1` the first group. The flag `i` ignores case. Any character can separate the parts,
which helps with paths: `:%s#/dev/sda#/dev/vda#g`.

Copied text also goes to the clipboard of the terminal, if the terminal supports that.

Writing to USB needs root, so start the program with `sudo` for that step:

```bash
sudo ./iso_builder.py
```

## Command line

Everything works without the interface. Each option has a short and a long form:

| Short | Long | What it does |
|---|---|---|
| `-l` | `--list` | show ISO and profile IDs |
| `-i ID` | `--iso ID` | source ISO from `iso.yaml` |
| `-p ID` | `--profile ID` | profile from `profiles/` |
| `-o PATH` | `--output PATH` | where the new ISO goes (default `output/<profile>-<arch>.iso`) |
| `-m METHOD` | `--method METHOD` | `initrd` or `file`, for preseed profiles |
| `-f` | `--force` | do not ask before replacing an ISO or overwriting a device |
| `-d` | `--devices` | show USB sticks and CD/DVD burners |
| `-w DEVICE` | `--write DEVICE` | write the ISO to a stick or burn it |
| `-L CODE` | `--lang CODE` | language for this call only |
| `-h` | `--help` | show the help |
| `-V` | `--version` | show the version |

```bash
./iso_builder.py -l                          # show ISO and profile IDs
./iso_builder.py -i 1006 -p 1001             # kiosk image for arm64
./iso_builder.py -i 1005 -p 1002 -o /path/server.iso
./iso_builder.py -i 1005 -p 1002 -m file
./iso_builder.py -i 7005 -p 1003             # Rocky Linux with a kickstart
./iso_builder.py -i 2004 -p 1004             # Ubuntu Server with autoinstall
./iso_builder.py -i 1005 -p 1002 -f          # replace an existing ISO
./iso_builder.py -d                          # which sticks and burners are there?
sudo ./iso_builder.py -i 1005 -p 1002 -w /dev/sdX    # build, then write to the stick
sudo ./iso_builder.py -o output/server.iso -w /dev/sdX   # write an existing ISO
./iso_builder.py -L en -l                    # language for this call only
```

A build needs `--iso` and `--profile`. Without `--output` the image is written to
`output/<profile>-<arch>.iso`, with a `.sha256` file next to it. The exit code is `0` on
success and `1` on any error. If the output file already exists you are asked before it is
replaced; without a terminal (scripts) the build stops unless you pass `--force`.

`--write` runs the same checks as the interface (only removable or USB devices, never a
disk with system mount points, enough space, a blank or rewritable disc) and asks before
it overwrites the device; in a script pass `--force`.

| Method | What it does |
|---|---|
| `initrd` (default) | appends `preseed.cfg` and `postinstall.sh` to every installer initrd |
| `file` | copies both files to the ISO root and adds `preseed/file=/cdrom/preseed.cfg` to the boot entries |

## ISO sources

Sources are listed in `iso.yaml`. Add your own there, or in the interface under
*Settings → ISO sources* with `n`.

```yaml
- id: 1005
  name: "Debian 13 Trixie amd64 NETINST (stable)"
  url: "https://cdimage.debian.org/debian-cd/current/amd64/iso-cd/debian-13.8.0-amd64-netinst.iso"
  arch: amd64
  # sha256: optional – pins the expected checksum
```

A local file works too: `url: "path://iso/my.iso"` (relative to the project folder) or
`file:///absolute/path/my.iso`.

Which ISOs can be rebuilt:

| Installer | Distributions | Profile needs | Status |
|---|---|---|---|
| Debian installer | Debian, Devuan, Kali | `preseed:` | Debian 13 and Devuan 6 tested in a VM (BIOS and UEFI); Kali not tested yet |
| Anaconda | Rocky Linux, AlmaLinux, Fedora | `kickstart:` | Rocky 10.3, AlmaLinux 10.3 and Fedora Server 45 tested in a VM (UEFI; Rocky also BIOS) |
| Subiquity | Ubuntu Server | `autoinstall:` | Ubuntu Server 26.04 tested in a VM (BIOS and UEFI) |

"Tested" means: unattended installation and first boot with the first-boot script. A
profile of the wrong kind for the chosen ISO is rejected before anything is built.

Devuan: the preseed always goes into the initrd, and `boot_params` / `boot_timeout` only
reach the BIOS boot menu (the UEFI menu sits inside a FAT image).

## Profiles

A profile is a small YAML file in `profiles/`:

```yaml
id: 1002
description: "Debian NetInstall — minimal, amd64, en_US, SSH + sudo"
preseed: templates/debian_netinstall_preseed.cfg
postinstall: templates/postinstall_minimal.sh   # optional
boot_params: "console=ttyS0"                            # optional: extra kernel parameters
boot_timeout: 5                                         # optional: seconds until the boot menu starts by itself
```

`boot_params` and `boot_timeout` change the boot menu of the ISO. Without `boot_timeout`
the menu stays as the distribution made it (Debian waits for a key, Rocky/AlmaLinux/Fedora
start after 60 seconds).

| ID | Profile | Result |
|---|---|---|
| 1001 | Kiosk (arm64) | LXDE, autologin, Chromium in kiosk mode, restarted automatically if it exits |
| 1002 | NetInstall (amd64) | minimal system, SSH, user `debian` with sudo |
| 1003 | Rocky / AlmaLinux / Fedora | minimal system, SSH, user `sysadmin` with sudo (kickstart) |
| 1004 | Ubuntu Server | minimal system, SSH, user `sysadmin` with sudo (autoinstall) |
| 1005 | Devuan NetInstall (amd64) | minimal system with sysvinit, SSH, user `devuan` with sudo |

The key that names the answer file also names the installer: `preseed:`, `kickstart:` or
`autoinstall:`. A kickstart profile:

```yaml
id: 1003
description: "Rocky / AlmaLinux / Fedora — minimal, SSH + sudo"
kickstart: templates/rhel_minimal.ks
postinstall: templates/postinstall_minimal.sh   # optional
```

The templates in `templates/` are examples. **Before you use them for real, change the
passwords in the answer files (`changeme`; the kiosk user has `system`) and the site-specific values
at the top of `templates/debian_kiosk_postinstall.sh`** (kiosk URL and dashboard login).
**Every template erases a disk without asking**: the preseeds take the first disk that is
not the installation medium, the kickstart every disk the installer finds, the autoinstall
the disk Subiquity picks (the largest).

`templates/ansible_pull.sh` is a ready-made first-boot script for configuration management:
it installs git and Ansible and runs `ansible-pull` against your git repository, on
Debian, Ubuntu, Devuan (apt) and Rocky Linux, AlmaLinux, Fedora (dnf). Set `REPO_URL`,
`REPO_BRANCH` and `PLAYBOOK` at the top of the file and choose it as the script of a
profile; `PULL_INTERVAL` repeats the run through cron. If the first run fails (no
network, repository not reachable) it is tried again on the next boot.

Things worth knowing when you write your own preseed:

- The installer rejects some user names (`admin`, `staff`, `operator`, …) and then stops
  with a question.
- With the `initrd` method the boot entries are unchanged, so set
  `d-i debconf/priority select critical` in the preseed, as the templates do.
- The boot menu of the ISO has no timeout: the installation starts after you press
  `Enter` once. Set `boot_timeout` in the profile to start it automatically.

Things worth knowing when you write your own autoinstall file:

- It is the usual cloud-config file with an `autoinstall:` section. It ends up as
  `/nocloud/user-data` on the ISO.
- With a first-boot script the file is rewritten (comments are lost): `late-commands`
  that install the script as `/usr/local/sbin/postinstall.sh` and enable
  `postinstall.service` are appended.

Things worth knowing when you write your own kickstart:

- Leave out the installation source (`cdrom`, `url`): the installer then uses the packages
  on the medium, or the distribution's mirrors with a *boot*/*netinst* image.
- The first-boot script is added to the kickstart as a `%post` section. It ends up as
  `/usr/local/sbin/postinstall.sh` and runs once through `postinstall.service`.
- The boot menu starts the installation by itself after its countdown.

## Languages

Texts live in `lang/<code>.json`, one file per language. A new file appears in the
language list without any code change.

```json
{
  "meta": { "name": "Deutsch (Schweiz)", "inherits": "de" },
  "usb": { "col_size": "Grösse" }
}
```

A dialect names its base language in `inherits` and contains only the texts that differ.
Missing texts fall back to the base language, then to English. The language is taken
from `--lang`, then from the settings, then from the system locale.

## Settings

Settings are stored in `~/.config/iso-builder/settings.json` (or under
`$XDG_CONFIG_HOME`). The file is created on the first start and holds the language, the
colour theme, the default build method, the output and download folders and the last
selection.

## How a build works

1. Check everything that can fail early: profile files, tools, output path
2. Download the source ISO, or take it from `downloads/`, and verify its SHA256
3. Extract it with `xorriso` (this keeps symlinks)
4. Embed the preseed and the first-boot script
5. Recalculate `md5sum.txt`
6. Write the new ISO with the volume label and boot layout of the original
7. Write a SHA256 file next to it

A build of a netinst image takes about a minute and needs roughly twice the ISO size in
free space.

Kickstart, autoinstall and Devuan builds skip step 3: the image is copied as it is and
only the changed files are replaced (answer file, boot configuration, for Devuan the
initrd), which takes seconds instead of a minute.

## License

MIT – see [LICENSE](LICENSE).
