# Eternal Link stdio door for Windows (Python)

A small wrapper that runs the stdio door in `doors/stdio` **unchanged** on Windows
under Mystic BBS (and other BBSes that run a stdio door with a DOOR.SYS).
Maintained for Shadowscope BBS (bbs.shadowscope.com).

The stdio door is POSIX only (termios, `select()` on stdin, a Unix file-owner check
for the board key). `elink_win.py` swaps in Windows versions of just those parts:

* stdin is read by a thread; output goes to the BBS in 1 KB pieces with a short rest
  (Mystic's stdio relay drops callers on big floods);
* the drop file is the node's `DOOR.SYS` (or one built from `DOOR32.SYS`);
* the board key can come from the native Windows door's private config
  (`token_protected`, Windows DPAPI, machine scope) and is only decrypted in memory;
* colours can be changed per BBS theme with `themes.ini` - no code changes.

## Install

Copy `elink_win.py` and `themes.ini` into a folder, with the files from
`doors/stdio` in a `door` subfolder:

```
c:\mystic\doors\eternallink\elink_win.py
c:\mystic\doors\eternallink\themes.ini
c:\mystic\doors\eternallink\door\door.py  (and the other doors/stdio/*.py)
```

Run from the repository itself it finds `../stdio` on its own.  Needs Python 3.8+.

## Mystic menu command

```
DS  python c:\mystic\doors\eternallink\elink_win.py %3 --theme oz --config C:\EternalLinkPrivate\board.json
```

* `%3` is the node number (the wrapper reads `c:\mystic\temp<node>\DOOR.SYS`;
  set `MYSTIC_ROOT` if Mystic is elsewhere).
* `--config` is the board config. It can be the native Windows door's config with
  the key it saved, or `private\board.json` set up with
  `python elink_win.py --setup` (hidden key entry at a local console).
* `--theme` picks a section of `themes.ini`. Leave it out, or name a theme that
  isn't there, and the door keeps its own colours.

## themes.ini

```ini
[oz]
cyan    = red        ; text the door draws in cyan is shown in red
blue    = darkgrey
bg_cyan = red        ; bars the door fills cyan are red

[spanish]
same_as = oz         ; reuse another theme
```

Colours: black red green yellow blue magenta cyan white, or darkgrey. Colours not
listed stay as they are. Mistakes are skipped and noted in `elink.log` next to the
wrapper (which never logs keys, settings or drop-file contents).
