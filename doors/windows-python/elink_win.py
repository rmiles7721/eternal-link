"""Eternal Link door - Windows / Mystic BBS (DS command) wrapper.

Shadowscope BBS port, 12-2026.  The upstream stdio door (doors/stdio/*.py from
Seaside-Cyber/eternal-link, tested with 0.9.4-preview.3) is POSIX only: it uses termios,
select() on stdin and a Unix file-owner check for the board key.  This wrapper
runs those files UNCHANGED (so /linkstatus still shows the upstream build ID)
and swaps in Windows versions of just those parts:

  * stdin is read by a thread; door.py's select()/os.read() see that queue
  * output goes to Mystic in 1 KB pieces with a short rest (Mystic's STDIO
    relay drops the caller on big floods - same fix as the other pydoors)
  * termios is not needed (Mystic gives us pipes, not a console)
  * board key setup: run from a local console on BBS-PC (hidden prompt);
    the file is locked to the current Windows account with icacls

Mystic menu command (caller):
    DS  python c:\\mystic\\doors\\eternallink\\elink_win.py %3 [--theme <name>] [--config <file>]
Sysop, once, on BBS-PC in a Command Prompt:
    python c:\\mystic\\doors\\eternallink\\elink_win.py --setup

12-2026 additions (still no change to the upstream door\\*.py files):
  --config <file>   use another board config, e.g. the native ELINKWIN.exe one
                    (C:\\EternalLinkPrivate\\shadowscope.json).  Its saved key
                    ("token_protected", Windows DPAPI, machine scope) is
                    decrypted in memory only - never written or logged.
  --theme <name>    recolour the door to match a BBS theme.  The colours are
                    in themes.ini next to this file (plain text - add or
                    change themes there, no code changes needed).  A name
                    that isn't in themes.ini keeps the door's own colours.
"""
import base64
import os
import re
import sys
import threading
import time
import types
from collections import deque
from pathlib import Path

HERE = Path(__file__).resolve().parent
# the upstream stdio door: door\\ next to this file (BBS install), or ..\\stdio (the repository)
DOOR_DIR = HERE / 'door' if (HERE / 'door' / 'door.py').is_file() else HERE.parent / 'stdio'
CONFIG = HERE / 'private' / 'board.json'
MYSTIC = Path(os.environ.get('MYSTIC_ROOT', r'c:\mystic'))
LOG = HERE / 'elink.log'
WIN = os.name == 'nt'


def log(text):
    # never log settings, tokens or drop-file contents
    try:
        with open(LOG, 'a', encoding='utf-8') as f:
            f.write(time.strftime('%Y-%m-%d %H:%M:%S ') + text + '\n')
    except OSError:
        pass


# ------------------------------------------------------------------ input --
class Input:
    """stdin bytes read by a thread, handed out the way door.py asks for them."""

    def __init__(self, fd=0):
        self.buf = deque()
        self.eof = False
        self.cv = threading.Condition()
        self.fd = fd
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        while True:
            try:
                data = os.read(self.fd, 1024)
            except OSError:
                data = b''
            with self.cv:
                if data:
                    self.buf.append(data)
                else:
                    self.eof = True
                self.cv.notify_all()
            if not data:
                return

    def ready(self, timeout):
        with self.cv:
            if not self.buf and not self.eof:
                self.cv.wait(timeout)
            return bool(self.buf) or self.eof

    def read(self, n):
        with self.cv:
            while not self.buf and not self.eof:
                self.cv.wait()
            if not self.buf:
                return b''
            data = self.buf.popleft()
            if len(data) > n:
                self.buf.appendleft(data[n:])
                data = data[:n]
            return data

    def drain(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            if self.ready(0.1):
                with self.cv:
                    self.buf.clear()
                    if self.eof:
                        return


# ---------------------------------------------------------------- colours --
# Theme colours come from themes.ini (see that file for the format).  A map is
# {'FG': {door colour: (theme colour, force bold)}, 'BG': {door colour: theme colour}}
# with ANSI colour numbers 0-7.
THEMES_INI = HERE / 'themes.ini'
COLOUR = {'black': 0, 'red': 1, 'green': 2, 'yellow': 3, 'brown': 3, 'blue': 4,
          'magenta': 5, 'cyan': 6, 'white': 7, 'grey': 7, 'gray': 7}
SGR = re.compile(rb'\x1b\[([0-9;]*)m')


def load_theme(name, path=THEMES_INI):
    """The colour map for a theme, or None (= the door's own colours)."""
    import configparser
    if not name:
        return None
    ini = configparser.ConfigParser(inline_comment_prefixes=(';', '#'))
    try:
        with open(path, encoding='utf-8') as f:
            ini.read_file(f)
    except (OSError, configparser.Error) as error:
        log('themes.ini not read (%s) - door colours used' % error.__class__.__name__)
        return None
    sections = {sec.lower(): sec for sec in ini.sections()}
    seen = set()
    key = name.lower()
    while key in sections and ini.get(sections[key], 'same_as', fallback=''):
        if key in seen:
            break
        seen.add(key)
        key = ini.get(sections[key], 'same_as').strip().lower()
    if key not in sections:
        log('theme %s is not in themes.ini - door colours used' % name)
        return None
    fg, bg = {}, {}
    for k, v in ini.items(sections[key]):
        k, v = k.strip().lower(), v.strip().lower()
        if k == 'same_as':
            continue
        back = k.startswith('bg_')
        src = COLOUR.get(k[3:] if back else k)
        bold = v in ('darkgrey', 'darkgray', 'dark grey', 'dark gray')
        dst = 0 if bold else COLOUR.get(v)
        if src is None or dst is None:
            log('themes.ini [%s]: "%s = %s" not understood - skipped' % (sections[key], k, v))
            continue
        if back:
            bg[src] = dst
        else:
            fg[src] = (dst, bold)
    return {'FG': fg, 'BG': bg}


class Recolour:
    """Rewrites colour codes in the door's output for a theme."""

    def __init__(self, theme):
        self.map = load_theme(theme)
        self.tail = b''

    def _sgr(self, m):
        params = m.group(1).split(b';') if m.group(1) else [b'0']
        out, bold, grey = [], False, False
        for p in params:
            n = int(p) if p.isdigit() else 0
            if n == 1:
                bold = True
            elif n == 0:
                bold = False
            if 30 <= n <= 37 or 90 <= n <= 97:
                base = 30 if n < 90 else 90
                c, force = self.map['FG'].get(n - base, (n - base, False))
                if force:
                    grey = True
                p = str(base + c).encode()
            elif 40 <= n <= 47:
                p = str(40 + self.map['BG'].get(n - 40, n - 40)).encode()
            out.append(p)
        if grey and not bold:
            out.append(b'1')
        return b'\x1b[' + b';'.join(out) + b'm'

    def __call__(self, data):
        if not self.map:
            return data
        data = self.tail + data
        self.tail = b''
        cut = data.rfind(b'\x1b')
        if cut >= 0 and not re.match(rb'\x1b(\[[0-9;]*[@-~]|[^\[])', data[cut:]):
            if len(data) - cut < 32:            # a code split between two writes
                data, self.tail = data[:cut], data[cut:]
        return SGR.sub(self._sgr, data)


class FrameDiff:
    """Sends only the screen rows that changed since the last full frame.

    The door repaints the whole 80x25 screen for every key typed: it clears
    each row, then draws.  Over telnet (1 KB at a time) the caller sees the
    screen blank and refill on every key.  A frame is a single write that
    starts with the door's frame header; it is split into rows by its
    absolute cursor moves, and a row is sent only if its drawing changed.
    Anything else (clear screen, plain text) is passed on unchanged and the
    next frame is sent whole.
    """

    HEAD = b'\x1b[0m\x1b[?7l'
    POS = re.compile(rb'\x1b\[(\d+);(\d+)H')

    def __init__(self):
        self.prev = None

    def __call__(self, data):
        if not data.startswith(self.HEAD + b'\x1b[1;1H\x1b[2K'):
            if data:
                self.prev = None
            return data
        body = data[len(self.HEAD):]
        marks = list(self.POS.finditer(body))
        if not marks or marks[0].start() != 0:
            self.prev = None
            return data
        rows, order, cursor = {}, [], b''
        for i, m in enumerate(marks):
            end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
            seg = body[m.start():end]
            if i == len(marks) - 1 and end == m.end():
                cursor = seg               # final cursor placement, no text
                continue
            y = int(m.group(1))
            if y not in rows:
                rows[y] = []
                order.append(y)
            rows[y].append(seg)
        frame = {y: b''.join(s) for y, s in rows.items()}
        prev, self.prev = self.prev, frame
        if prev is None or set(prev) != set(frame):
            return data
        out = [self.HEAD]
        for y in sorted(frame):
            if frame[y] != prev[y]:
                out.append(frame[y])
        out.append(cursor)
        return b''.join(out)


# ----------------------------------------------------------------- output --
class Output:
    """All writes go through one thread, in order, 1 KB at a time."""

    def __init__(self, fd=1, recolour=None):
        self.fd = fd
        self.recolour = recolour
        self.diff = FrameDiff()
        self.lock = threading.Lock()
        self.q = deque()
        self.cv = threading.Condition()
        self.closed = False
        self.busy = False
        threading.Thread(target=self._writer, daemon=True).start()

    def write(self, data):
        data = bytes(data)
        n = len(data)
        with self.lock:
            data = self.diff(data)
            if self.recolour:
                data = self.recolour(data)
        with self.cv:
            if self.closed:
                raise OSError('caller disconnected')
            self.q.append(data)
            self.cv.notify_all()
        return n

    def _writer(self):
        while True:
            with self.cv:
                while not self.q:
                    self.busy = False
                    self.cv.notify_all()
                    self.cv.wait()
                self.busy = True
                data = b''.join(self.q)
                self.q.clear()
            view = memoryview(data)
            while view:
                try:
                    n = os.write(self.fd, view[:1024])
                except OSError:
                    with self.cv:
                        self.closed = True
                        self.q.clear()
                    break
                view = view[n:]
                if view:
                    time.sleep(0.04)

    def flush(self, timeout=5):
        end = time.time() + timeout
        with self.cv:
            while (self.q or self.busy) and not self.closed and time.time() < end:
                self.cv.wait(0.1)


class OsProxy:
    """os for door.py: read/write/isatty go to the queues, the rest is real os."""

    def __init__(self, inp, out):
        self._inp, self._out = inp, out

    def __getattr__(self, name):
        return getattr(os, name)

    def read(self, fd, n):
        return self._inp.read(n) if fd == 0 else os.read(fd, n)

    def write(self, fd, data):
        return self._out.write(data) if fd == 1 else os.write(fd, data)

    def isatty(self, fd):
        return False if fd in (0, 1) else os.isatty(fd)


def select_proxy(inp):
    import select as real

    def select(r, w, x, timeout=None):
        if list(r) == [0]:
            return ([0] if inp.ready(timeout) else []), [], []
        return real.select(r, w, x, timeout)
    return types.SimpleNamespace(select=select)


# --------------------------------------------------------------- drop file --
def dropfile(node):
    """door.py reads DOOR.SYS lines 10 (name), 15 (level), 20 (GR) and 26 (user #).
    Use Mystic's DOOR.SYS for this node; if the DS command didn't write one,
    build the same lines from DOOR32.SYS."""
    temp = MYSTIC / ('temp%d' % node)
    for name in ('DOOR.SYS', 'door.sys'):
        p = temp / name
        if p.is_file():
            return p
    for name in ('DOOR32.SYS', 'door32.sys'):
        p = temp / name
        if p.is_file():
            d32 = p.read_bytes().decode('cp437').splitlines()
            # door32: 5 user record, 7 handle, 8 security level, 10 emulation (0 ascii)
            lines = [''] * 30
            lines[9] = d32[6].strip()
            lines[14] = d32[7].strip()
            lines[19] = 'NG' if d32[9].strip() == '0' else 'GR'
            lines[25] = d32[4].strip()
            out = temp / 'elink_door.sys'
            out.write_bytes(('\r\n'.join(lines) + '\r\n').encode('cp437'))
            return out
    raise ValueError('No DOOR.SYS or DOOR32.SYS in ' + str(temp))


# ------------------------------------------------------------- key setup --
def lock_down(path):
    """Windows: only the current account may read the board config."""
    if not WIN:
        os.chmod(path, 0o600)
        return
    import subprocess
    user = os.environ.get('USERNAME', '')
    if user:
        subprocess.run(['icacls', str(path), '/inheritance:r', '/grant:r', user + ':F'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def dpapi_key(blob64):
    """The native door's saved key: base64 DPAPI blob (machine scope, no
    extra entropy).  Decrypted in memory for this connection only."""
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]
    raw = base64.b64decode(blob64)
    buf = ctypes.create_string_buffer(raw, len(raw))
    src = BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    dst = BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(src), None, None, None, None,
                                                    0x1, ctypes.byref(dst)):
        raise ValueError('saved board key could not be opened on this PC')
    try:
        key = ctypes.string_at(dst.pbData, dst.cbData).decode('ascii')
    finally:
        ctypes.windll.kernel32.LocalFree(dst.pbData)
    if not 32 <= len(key) <= 256 or any(ord(c) < 33 or ord(c) > 126 for c in key):
        raise ValueError('saved board key is not valid')
    return key


def win_configure(path, settings, fields=None, console=False):
    """Replacement for board_setup.configure (which needs os.getuid / a tty)."""
    import getpass
    import json
    if settings.get('token') and not console:
        return settings
    if settings.get('token_protected') and WIN and not console:
        return dict(settings, token=dpapi_key(settings['token_protected']))
    if not console:
        raise ValueError('Board key missing. The sysop runs elink_win.py --setup on the BBS PC.')
    if not sys.stdin.isatty():
        raise ValueError('Run --setup from a local Command Prompt (hidden key entry).')
    print('ETERNAL LINK / BOARD SETUP\nBoard: ' + settings['board'] + ' | Hub: ' + settings['host'])
    print('Enter the board link key issued by the hub master. It stays hidden.')
    key = getpass.getpass('Board link key: ')
    if not 32 <= len(key) <= 256 or any(ord(c) < 33 or ord(c) > 126 for c in key):
        raise ValueError('Invalid key format. Request a hub-issued key.')
    settings = dict(settings, token=key)
    tmp = Path(str(path) + '.new')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(settings, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    lock_down(path)
    print('Key saved privately. The hub will validate it on connection.')
    return settings


# ------------------------------------------------------------------- main --
def main():
    args = sys.argv[1:]
    sys.path.insert(0, str(DOOR_DIR))
    sys.modules.setdefault('termios', types.ModuleType('termios'))   # unused: no tty
    import board_setup
    board_setup.configure = win_configure
    import door
    door.configure = win_configure

    if args[:1] == ['--setup']:
        log('setup started')
        sys.argv = ['door.py', '--config', str(CONFIG), '--user', 'setup', '--setup', '--scroll']
        door.main()
        return

    if not args or not args[0].isdigit():
        print('usage: elink_win.py <node> [--theme <name>] [--config <file>]   |   elink_win.py --setup')
        sys.exit(2)
    node = int(args[0])
    rest, theme, config = [], None, CONFIG
    i = 1
    while i < len(args):
        if args[i] in ('--theme', '--config') and i + 1 < len(args):
            if args[i] == '--theme':
                theme = args[i + 1]
            else:
                config = Path(args[i + 1])
            i += 2
            continue
        rest.append(args[i])
        i += 1
    if WIN:
        import msvcrt
        msvcrt.setmode(0, os.O_BINARY)
        msvcrt.setmode(1, os.O_BINARY)
    inp, out = Input(0), Output(1, Recolour(theme))
    door.os = OsProxy(inp, out)
    door.select = select_proxy(inp)
    log('node %d start (theme %s)' % (node, theme or 'default'))
    code = 0
    try:
        sys.argv = ['door.py', '--config', str(config), '--door-sys', str(dropfile(node))] + rest
        door.main()
    except (OSError, ValueError, KeyError, IndexError) as error:
        msg = str(error)
        if 'token' in msg.lower():
            msg = 'configuration error'
        log('node %d error: %s' % (node, msg))
        try:
            out.write(b'\x1b[0m\r\nEternal Link is not available right now.\r\n'
                      b'Press a key to go back.\r\n')
            out.flush()
            inp.ready(10)            # caller reads it; any key (or 10 s) goes back
        except OSError:
            pass
        code = 1
    finally:
        try:
            out.write(b'\x1b[0m\x1b[2J\x1b[H')
        except OSError:
            pass
        out.flush()
        inp.drain(1.0)       # let Mystic finish its side before we exit
        log('node %d end' % node)
    os._exit(code)


if __name__ == '__main__':
    main()
