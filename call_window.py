#!/usr/bin/env python3
"""Backend of the call page: webcam and microphone of this PC to a board, its sound and
video back.

The interface is call_window.html, opened in Chrome. This program only moves the bytes.

The board is the TCP server on every link and the PC connects:

- sound to the board: Ogg Opus, 48 kHz stereo, one 10 ms packet per page
- video to the board: baseline JPEG frames one after the other
- sound from the board: raw PCM, 16 or 32 bits little endian, without any header
- video from the board: JPEG frames, or raw RGB565 / YUYV frames without any header

Each link can be switched off and on during the call: that closes and reopens its connection.

The values of the form are kept in call_window.json, which can also be edited by hand.

Needs call_window.html next to it, and ffmpeg with libopus.

    ./call_window.py              start the backend and open the page
    ./call_window.py --selftest   run a call against the echo on this PC, without a browser
"""

import argparse
import collections
import json
import queue
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE = Path(__file__).with_name("call_window.html")
CONFIG = Path(__file__).with_name("call_window.json")
SCHEMATIC = Path(__file__).with_name("call-window.drawio")
FORMATS = {"jpeg": None, "rgb565": "rgb565le", "yuyv": "yuyv422"}
MAX_JPEG = 4 << 20
STALE = 10  # seconds without news from the page: its tab is gone
MAX_QUEUE = 30  # pages, 300 ms: beyond that, late sound is dropped
FFMPEG = ["ffmpeg", "-hide_banner", "-loglevel", "error",
          "-probesize", "32", "-analyzeduration", "0"]
LINKS = {"audio": "Sound to the board", "video": "Video to the board",
         "speaker": "Sound from the board", "remote": "Video from the board"}


Page = collections.namedtuple("Page", "data header packets ms")


def packet_ms(packet):
    """Duration of one Opus packet, from its TOC byte (RFC 6716, 3.1)."""
    config = packet[0] >> 3
    if config < 12:
        frame = (10, 20, 40, 60)[config & 3]
    elif config < 16:
        frame = (10, 20)[config & 1]
    else:
        frame = (2.5, 5, 10, 20)[config & 3]
    code = packet[0] & 3
    count = 1 if code == 0 else 2 if code < 3 else (packet[1] & 63 if len(packet) > 1 else 0)
    return frame * count


def cut_pages(buf):
    """Take every whole Ogg page out of the bytearray `buf` (RFC 3533)."""
    pages = []
    while True:
        start = buf.find(b"OggS\0")
        if start < 0:
            del buf[:-4]  # a capture pattern may be cut between two reads
            return pages
        del buf[:start]
        if len(buf) < 27 or len(buf) < 27 + buf[26]:
            return pages
        lacing = buf[27:27 + buf[26]]
        body = 27 + len(lacing)
        size = body + sum(lacing)
        if len(buf) < size:
            return pages
        data = bytes(buf[:size])
        del buf[:size]
        packets, length = [], 0
        for value in lacing:
            length += value
            if value < 255:
                packets.append(data[body:body + length])
                body += length
                length = 0
        header = bool(packets) and packets[0][:8] in (b"OpusHead", b"OpusTags")
        ms = 0 if header else sum(packet_ms(p) for p in packets if p)
        pages.append(Page(data, header, len(packets), ms))


def cut_jpegs(buf):
    """Take every whole JPEG out of the bytearray `buf`.

    shortcut: stops at the first end marker, handle segments if a sender embeds thumbnails.
    """
    frames = []
    while True:
        start = buf.find(b"\xff\xd8")
        if start < 0:
            del buf[:-1]
            return frames
        end = buf.find(b"\xff\xd9", start + 2)
        if end < 0:
            del buf[:start if len(buf) - start < MAX_JPEG else len(buf)]
            return frames
        frames.append(bytes(buf[start:end + 2]))
        del buf[:end + 2]


def shut(sock):
    """Close a socket and wake the thread that waits on it."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


def write_all(pipe, data):
    view = memoryview(data)
    while view:
        view = view[pipe.write(view):]


class Echo:
    """Stands in for the board: decodes the sound and sends it back, sends the video back."""

    SOUND = {"rate": 48000, "channels": 1, "bits": 16}

    def __init__(self):
        self.blocks = 0  # 10 ms blocks of sound received
        self.back = {}
        self.listeners = {name: socket.create_server(("127.0.0.1", 0)) for name in LINKS}
        self.ports = {name: s.getsockname()[1] for name, s in self.listeners.items()}
        for name in LINKS:
            threading.Thread(target=self.serve, args=(name,), daemon=True).start()

    def serve(self, name):
        """One connection after the other, as each link can be switched off and on."""
        while True:
            try:
                conn, _ = self.listeners[name].accept()
            except OSError:
                return
            if name in ("speaker", "remote"):
                self.back[name] = conn
                continue
            with conn:
                try:
                    self.sound(conn) if name == "audio" else self.video(conn)
                except OSError:
                    pass

    def send_back(self, name, data):
        conn = self.back.get(name)
        if conn:
            try:
                conn.sendall(data)
            except OSError:
                self.back.pop(name, None)
                conn.close()

    def video(self, conn):
        while data := conn.recv(65536):
            self.send_back("remote", data)

    def sound(self, conn):
        buf = bytearray()
        with subprocess.Popen([*FFMPEG, "-f", "ogg", "-i", "pipe:0", "-ar", "48000", "-ac", "1",
                               "-flush_packets", "1", "-f", "s16le", "pipe:1"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as decoder:
            def back():
                while data := decoder.stdout.read(4096):
                    self.send_back("speaker", data)
            reader = threading.Thread(target=back, daemon=True)
            reader.start()
            try:
                while data := conn.recv(65536):
                    buf += data
                    self.blocks += sum(p.ms == 10 and p.packets == 1 for p in cut_pages(buf))
                    write_all(decoder.stdin, data)
            finally:
                decoder.kill()
                reader.join()

    def close(self):
        for sock in [*self.listeners.values(), *self.back.values()]:
            shut(sock)


class Link:
    """One connection to the board, with the programs that serve it."""

    def __init__(self, name, sock):
        self.name, self.sock = name, sock
        self.stop = threading.Event()
        self.procs = []
        self.error = ""

    def ffmpeg(self, *args):
        try:
            proc = subprocess.Popen([*FFMPEG, *args], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, bufsize=0)
        except FileNotFoundError:
            raise ValueError("ffmpeg is not installed on this PC") from None
        self.procs.append(proc)
        return proc

    def spawn(self, work):
        """Run `work` in a thread; what ends it is shown as the state of the link."""
        def body():
            try:
                work(self)
                self.fail("the board closed the connection")
            except (OSError, ValueError) as exc:
                self.fail(exc)
        threading.Thread(target=body, daemon=True).start()

    def fail(self, why):
        if not self.stop.is_set():
            why = "nothing accepted for 5 s" if isinstance(why, socket.timeout) else why
            self.error = self.error or str(getattr(why, "strerror", None) or why)
            self.close()

    def close(self):
        self.stop.set()
        shut(self.sock)
        for proc in self.procs:
            proc.kill()
            proc.wait()


class Call:
    def __init__(self, cfg):
        self.cfg = cfg
        self.closed = threading.Event()
        self.seen = time.monotonic()
        self.links = {}
        self.count = dict.fromkeys(LINKS, 0)
        self.dropped = 0
        self.frame = b""
        self.new_frame = threading.Condition()
        self.heard = queue.Queue(maxsize=50)
        self.echo = Echo() if cfg["target"] == "echo" else None
        self.ports = self.echo.ports if self.echo else cfg["ports"]
        try:
            for name in cfg["on"]:
                self.switch(name, True)
        except ValueError:
            self.close()
            raise

    def switch(self, name, on):
        """Open or close one link; the others keep running."""
        if name in self.links:
            self.links.pop(name).close()
        if not on:
            return
        if name not in self.ports:
            raise ValueError(f"{LINKS[name]}: no port was given before the call")
        try:
            sock = socket.create_connection((self.cfg["host"], self.ports[name]), timeout=5)
        except OSError as exc:
            raise ValueError(
                f"{LINKS[name]}, port {self.ports[name]}: {exc.strerror or exc}") from None
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        link = Link(name, sock)
        try:
            if name == "audio":
                link.pages = queue.Queue()
                link.encoder = link.ffmpeg(
                    "-f", "s16le", "-ar", "48000", "-ac", "1", "-i", "pipe:0", "-c:a", "libopus",
                    "-ac", "2", "-frame_duration", "10", "-page_duration", "10000",
                    "-flush_packets", "1", "-f", "ogg", "pipe:1")
                link.spawn(self.read_pages)
                link.spawn(self.send_pages)
            elif name == "video":
                # A small buffer: frames the board cannot take are skipped, not queued
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
            else:
                sock.settimeout(None)
                link.spawn(self.receive_sound if name == "speaker" else self.receive_video)
        except ValueError:
            link.close()
            raise
        self.links[name] = link

    def read_pages(self, link):
        buf = bytearray()
        while data := link.encoder.stdout.read(65536):
            buf += data
            for page in cut_pages(buf):
                if page.header or link.pages.qsize() < MAX_QUEUE:
                    link.pages.put(page)
                else:
                    self.dropped += 1

    def send_pages(self, link):
        """One page per send, spaced: a board that decodes one page per read lags when pages merge."""
        due = 0
        while not link.stop.is_set():
            try:
                page = link.pages.get(timeout=0.5)
            except queue.Empty:
                continue
            time.sleep(max(0, due - time.monotonic()))
            link.sock.sendall(page.data)
            self.count["audio"] += 1
            # A busy PC wakes this thread late: catch up when more waits than the 9 pages ffmpeg gives at once
            due = time.monotonic() + (0.005 if link.pages.qsize() > MAX_QUEUE // 3 else 0.009)

    def send_sound(self, pcm):
        link = self.links.get("audio")
        if link and not link.stop.is_set():
            try:
                write_all(link.encoder.stdin, pcm)
            except (OSError, ValueError) as exc:
                link.fail(exc)

    def send_frame(self, jpeg):
        link = self.links.get("video")
        if link and not link.stop.is_set():
            try:
                link.sock.sendall(jpeg)
                self.count["video"] += 1
            except OSError as exc:
                link.fail(exc)

    def sound_format(self):
        return Echo.SOUND if self.echo else self.cfg["sound"]

    def receive_sound(self, link):
        """Hand over whole samples only, so that dropping late ones never shifts the rest."""
        fmt = self.sound_format()
        size = fmt["channels"] * fmt["bits"] // 8
        buf, samples = bytearray(), 0
        while data := link.sock.recv(4096):
            buf += data
            whole = len(buf) // size * size
            if not whole:
                continue
            if self.heard.full():
                try:
                    self.heard.get_nowait()
                except queue.Empty:
                    pass
            self.heard.put(bytes(buf[:whole]))
            del buf[:whole]
            samples += whole // size
            block = fmt["rate"] // 100
            self.count["speaker"] += samples // block
            samples %= block

    def receive_video(self, link):
        sock = link.sock
        read = lambda: sock.recv(65536)
        if not self.echo and self.cfg["format"] != "jpeg":
            conv = link.ffmpeg("-f", "rawvideo", "-pixel_format", FORMATS[self.cfg["format"]],
                               "-video_size", f"{self.cfg['width']}x{self.cfg['height']}",
                               "-i", "pipe:0", "-fps_mode", "passthrough", "-c:v", "mjpeg",
                               "-threads", "1", "-q:v", "4", "-pix_fmt", "yuvj420p",
                               "-flush_packets", "1", "-f", "mjpeg", "pipe:1")

            def pump():
                try:
                    while data := sock.recv(65536):
                        write_all(conv.stdin, data)
                except (OSError, ValueError):
                    pass
                finally:
                    conv.stdin.close()
            threading.Thread(target=pump, daemon=True).start()
            read = lambda: conv.stdout.read(65536)
        buf = bytearray()
        while data := read():
            buf += data
            for frame in cut_jpegs(buf):
                with self.new_frame:
                    self.frame = frame
                    self.count["remote"] += 1
                    self.new_frame.notify_all()

    def close(self):
        self.closed.set()
        for link in self.links.values():
            link.close()
        if self.echo:
            self.echo.close()
        with self.new_frame:
            self.new_frame.notify_all()

    def state(self):
        links = {}
        for name in LINKS:
            link = self.links.get(name)
            links[name] = {"on": bool(link and not link.stop.is_set()),
                           "error": f"{LINKS[name]}: {link.error}" if link and link.error else ""}
        return {"active": not self.closed.is_set(), "links": links, "count": self.count,
                "dropped": self.dropped, "sound": self.sound_format()}


def render(source):
    """The schematic as SVG, exported again by draw.io when the .drawio file is newer.

    Without draw.io on this PC, the last export is used.
    """
    svg = source.with_suffix(".svg")
    drawio = shutil.which("drawio")
    fresh = svg.exists() and (
        not source.exists() or svg.stat().st_mtime >= source.stat().st_mtime)
    if not fresh and drawio and source.exists():
        part = source.with_suffix(".part.svg")
        try:
            subprocess.run([drawio, "-x", "-f", "svg", "--theme", "dark", "-b", "10",
                            "-o", str(part), str(source)], capture_output=True, timeout=60, check=True)
            part.replace(svg)
        except (OSError, subprocess.SubprocessError):
            part.unlink(missing_ok=True)
            raise ValueError(f"draw.io could not export {source.name}, "
                             "check that the file opens in draw.io") from None
    if not svg.exists():
        raise ValueError(f"No {svg.name}: install draw.io, or copy that file here")
    return svg.read_bytes()


def load_settings(path):
    """Read the saved form; a file that cannot be read is reported, never replaced."""
    try:
        settings = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path.name} cannot be read, correct it and reload: {exc}") from None
    if not isinstance(settings, dict):
        raise ValueError(f"{path.name} must hold one JSON object")
    return settings


def save_settings(path, settings):
    if not isinstance(settings, dict):
        raise ValueError("Bad settings")
    load_settings(path)
    part = path.with_suffix(".part")
    try:
        part.write_text(json.dumps(settings, indent=2) + "\n")
        part.replace(path)
    except OSError as exc:
        raise ValueError(f"{path.name} was not saved: {exc.strerror}") from None


def read_config(raw):
    def number(key, label, high):
        try:
            value = int(raw.get(key))
        except (TypeError, ValueError):
            value = 0
        if not 0 < value <= high:
            raise ValueError(f"{label} must be a number from 1 to {high}")
        return value

    on = [name for name in LINKS if raw.get(name + "_on")]
    if not on:
        raise ValueError("Switch on at least one pipeline")
    if raw.get("target") == "echo":
        return {"target": "echo", "host": "127.0.0.1", "on": on}
    cfg = {"target": "board", "host": str(raw.get("host") or "").strip(),
           "format": raw.get("format"), "ports": {}, "on": on}
    if not cfg["host"]:
        raise ValueError("Enter the board's IP address")
    if cfg["format"] not in FORMATS:
        raise ValueError("Unknown video format")
    for name, label in LINKS.items():
        if name in on or str(raw.get(name) or "").strip():
            cfg["ports"][name] = number(name, f"{label}: port", 65535)
    cfg["sound"] = {"rate": number("rate", "Sample rate", 192000),
                    "channels": number("channels", "Channels", 2),
                    "bits": number("bits", "Sample size", 32)}
    if cfg["sound"]["bits"] not in (16, 32):
        raise ValueError("Sample size must be 16 or 32 bits")
    if cfg["format"] != "jpeg" and "remote" in cfg["ports"]:
        cfg["width"] = number("width", "Width", 4096)
        cfg["height"] = number("height", "Height", 4096)
    return cfg


class Handler(BaseHTTPRequestHandler):
    call = None
    lock = threading.Lock()
    drawing = threading.Lock()

    def reply(self, body, kind="application/json", status=200):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def allowed(self):
        """Refuse other web sites: this server opens sockets and gives the camera of the board."""
        port = self.server.server_port
        hosts = (f"127.0.0.1:{port}", f"localhost:{port}")
        origin = self.headers.get("Origin")
        ok = self.headers.get("Host") in hosts and (
            origin is None or origin in [f"http://{h}" for h in hosts])
        if not ok:
            self.reply({"error": "Open this page from 127.0.0.1"}, status=403)
        return ok

    def log_message(self, *_):
        pass

    def do_GET(self):
        call = Handler.call
        if not self.allowed():
            return
        if self.path == "/":
            self.reply(PAGE.read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/config":
            try:
                self.reply(load_settings(CONFIG))
            except ValueError as exc:
                self.reply({"error": str(exc)}, status=400)
        elif self.path == "/schematic":
            try:
                with Handler.drawing:
                    svg = render(SCHEMATIC)
                self.reply(svg, "image/svg+xml")
            except ValueError as exc:
                self.reply({"error": str(exc)}, status=400)
        elif self.path == "/state":
            if call:
                call.seen = time.monotonic()
            self.reply(call.state() if call else {"active": False})
        elif self.path.startswith("/remote") and call:
            self.stream(call)
        elif self.path == "/listen" and call:
            self.listen(call)
        else:
            self.reply({"error": "not found"}, status=404)

    def stream(self, call):
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.end_headers()
        seen = 0
        try:
            self.wfile.write(b"--frame\r\n")
            while not call.closed.is_set():
                with call.new_frame:
                    if not call.new_frame.wait_for(
                            lambda: call.count["remote"] != seen or call.closed.is_set(), 5):
                        continue
                    seen, frame = call.count["remote"], call.frame
                # The boundary goes right after the frame, the browser shows it only then
                self.wfile.write(b"Content-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n%s\r\n--frame\r\n"
                                 % (len(frame), frame))
        except OSError:
            pass  # the window was closed

    def listen(self, call):
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        try:
            while not call.closed.is_set():
                try:
                    self.wfile.write(call.heard.get(timeout=0.5))
                except queue.Empty:
                    pass
        except OSError:
            pass  # the page was closed

    def do_POST(self):
        if not self.allowed():
            return
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        call = Handler.call
        try:
            if self.path == "/sound" and call:
                call.send_sound(body)
            elif self.path == "/frame" and call:
                call.send_frame(body)
            elif self.path == "/config":
                with Handler.lock:
                    save_settings(CONFIG, json.loads(body))
            elif self.path == "/switch" and call:
                raw = json.loads(body)
                if raw.get("link") not in LINKS:
                    raise ValueError("Unknown pipeline")
                with Handler.lock:
                    call.switch(raw["link"], bool(raw.get("on")))
            elif self.path in ("/call", "/hangup"):
                with Handler.lock:
                    if (self.path == "/call" and Handler.call
                            and time.monotonic() - Handler.call.seen < STALE):
                        raise ValueError("A call is already running in another tab")
                    if Handler.call:
                        Handler.call.close()
                        Handler.call = None
                    if self.path == "/call":
                        Handler.call = Call(read_config(json.loads(body)))
            else:
                raise ValueError("No call is running")
            self.reply({})
        except ValueError as exc:
            self.reply({"error": str(exc)}, status=400)


def selftest():
    def make(*args):
        return subprocess.run([*FFMPEG, "-f", "lavfi", *args, "pipe:1"],
                              capture_output=True, check=True).stdout

    def until(test, what):
        end = time.monotonic() + 5
        while not test():
            assert time.monotonic() < end, what
            time.sleep(0.02)

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder, "settings.json")
        assert load_settings(path) == {}
        save_settings(path, {"host": "192.168.1.50"})
        assert load_settings(path) == {"host": "192.168.1.50"}
        path.write_text('{"host": ')  # a slip in a hand edit is reported and kept
        for work in (lambda: load_settings(path), lambda: save_settings(path, {})):
            try:
                work()
            except ValueError:
                continue
            raise AssertionError("broken settings accepted")
        assert path.read_text() == '{"host": '

    buf = bytearray(make("-i", "testsrc=s=640x480:r=15:d=2", "-c:v", "mjpeg", "-f", "mjpeg"))
    jpegs = cut_jpegs(buf)
    assert len(jpegs) == 30 and not buf
    pcm = make("-i", "sine=r=48000:d=2", "-f", "s16le")

    every = {name + "_on": "on" for name in LINKS}
    call = Call(read_config({"target": "echo", **every}))
    start = time.monotonic()
    for i in range(100):  # 20 ms of sound at a time, as the page does
        call.send_sound(pcm[i * 1920:(i + 1) * 1920])
        if i % 7 == 0:
            call.send_frame(jpegs[i // 7])
        time.sleep(max(0, start + (i + 1) * 0.02 - time.monotonic()))
    until(lambda: call.count["remote"] == 15, "echoed video")
    assert call.frame == jpegs[14]
    until(lambda: call.echo.blocks > 180, "sound")
    until(lambda: call.count["speaker"] > 180, "sound back")
    heard = b"".join(call.heard.queue)
    values = struct.unpack(f"<{len(heard) // 2}h", heard)
    ups = sum(a < 0 <= b for a, b in zip(values, values[1:]))
    assert abs(ups / (len(values) / 48000) - 440) < 15, ups  # the 440 Hz tone came back
    assert not call.dropped, call.state()
    assert all(x["on"] and not x["error"] for x in call.state()["links"].values()), call.state()
    print(f"echo: {call.echo.blocks} sound blocks, 15 frames, "
          f"{call.count['speaker']} sound blocks back")

    # Switch each pipeline off, then on again: only that one changes, and it carries data again
    for name in LINKS:
        call.switch(name, False)
        assert [k for k, x in call.state()["links"].items() if not x["on"]] == [name]
        before = dict(call.count)
        call.send_sound(pcm[:1920])
        call.send_frame(jpegs[0])
        time.sleep(0.1)
        assert call.count[name] == before[name], name
        call.switch(name, True)
        for i in range(50):
            call.send_sound(pcm[i * 1920:(i + 1) * 1920])
            call.send_frame(jpegs[i % 30])
            time.sleep(0.02)
        until(lambda: call.count[name] > before[name] + 10, f"{name} after switching on")
        assert all(x["on"] for x in call.state()["links"].values()), call.state()
    call.close()

    # 32-bit stereo sound cut anywhere by the network keeps every sample
    raw = bytes(i * 7 % 256 for i in range(16000))
    listener = socket.create_server(("127.0.0.1", 0))
    board = {"host": "127.0.0.1", "format": "jpeg", "rate": 16000, "channels": 2, "bits": 32}
    call = Call(read_config({**board, "speaker_on": "on", "speaker": listener.getsockname()[1]}))
    with listener, listener.accept()[0] as conn:
        for i in range(0, len(raw), 1001):
            conn.sendall(raw[i:i + 1001])
            time.sleep(0.002)
    until(lambda: not call.state()["links"]["speaker"]["on"], "sound hang up seen")
    parts = list(call.heard.queue)
    assert b"".join(parts) == raw and all(len(p) % 8 == 0 for p in parts)
    assert call.count["speaker"] == 12  # 2000 samples at 16 kHz, in whole 10 ms blocks
    call.close()

    # Raw frames, as a board without a JPEG encoder sends them, then the board hangs up
    for name in ("rgb565", "yuyv"):
        raw = make("-i", "testsrc=s=320x240:r=5:d=1", "-pix_fmt", FORMATS[name], "-f", "rawvideo")
        listener = socket.create_server(("127.0.0.1", 0))
        call = Call(read_config({**board, "remote_on": "on", "remote": listener.getsockname()[1],
                                 "format": name, "width": 320, "height": 240}))
        with listener, listener.accept()[0] as conn:
            conn.sendall(raw)
        until(lambda: call.state()["links"]["remote"]["error"], "hang up seen")
        assert call.count["remote"] == 5 and call.frame[:2] == b"\xff\xd8", call.state()
        call.close()
    for wrong in ({"target": "echo"}, board, {**board, "audio_on": "on"}, {**board, "host": "", **every},
                  {**board, "audio_on": "on", "audio": 1, "bits": 24}):
        try:
            read_config(wrong)
        except ValueError:
            continue
        raise AssertionError(wrong)
    print("selftest passed")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8766, help="local port of the page (default 8766)")
    ap.add_argument("--no-browser", action="store_true", help="only print the address")
    ap.add_argument("--selftest", action="store_true", help="run the built-in checks and exit")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError as exc:
        sys.exit(f"Port {args.port}: {exc.strerror}. Try --port {args.port + 1}")
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Two-way communication: {url}  (Ctrl+C to quit)", flush=True)
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not args.no_browser:
        if chrome:
            subprocess.Popen([chrome, url], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        else:
            webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if Handler.call:
            Handler.call.close()


if __name__ == "__main__":
    main()
