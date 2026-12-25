"""Plays video from a pretend camera through the relay and ffmpeg. Run: python -m unittest discover tests"""
import hashlib
import os
import re
import secrets
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

# Keep away from the real settings and keychain of whoever runs this.
_home = tempfile.mkdtemp()
os.environ.update(HOME=_home, USERPROFILE=_home, PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tapo_camera_viewer as app  # noqa: E402

USER, PASSWORD = "camera", "test-password"
FPS = 10


def make_video():
    """Two seconds of H.264, as a list of NAL units."""
    raw = subprocess.run(
        [app.FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size=320x240:rate={FPS}",
         "-t", "2", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-profile:v", "baseline", "-g", str(FPS),
         "-x264-params", "slices=1", "-f", "h264", "-"], stdout=subprocess.PIPE, check=True).stdout
    return [n.rstrip(b"\0") for n in re.split(b"\0\0\1", raw)[1:]]


class PretendCamera(threading.Thread):
    """An RTSP server with digest login that plays H.264 over the RTSP connection, like a Tapo camera."""

    def __init__(self, nals):
        super().__init__(daemon=True)
        self.nals, self.refused = nals, 0
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.start()

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def logged_in(self, method, headers, nonce):
        f = dict(re.findall(r'(\w+)="([^"]*)"', headers.get("authorization", "")))
        md5 = lambda s: hashlib.md5(s.encode()).hexdigest()
        want = md5(f"{md5(f'{USER}:cam:{PASSWORD}')}:{nonce}:{md5(method + ':' + f.get('uri', ''))}")
        return f.get("username") == USER and f.get("response") == want

    def serve(self, conn):
        f, nonce = conn.makefile("rb"), secrets.token_hex(8)
        sdp = (b"v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=cam\r\nt=0 0\r\nm=video 0 RTP/AVP 96\r\n"
               b"a=rtpmap:96 H264/90000\r\na=fmtp:96 packetization-mode=1\r\na=control:track1\r\n")
        try:
            while line := f.readline():
                if not line.strip() or line[:1] == b"$":
                    continue
                method = line.split()[0].decode()
                headers = {}
                while (h := f.readline().decode().strip()):
                    k, _, v = h.partition(":")
                    headers[k.lower()] = v.strip()
                reply, body, status = [f"CSeq: {headers.get('cseq')}", "Session: 1"], b"", "200 OK"
                if method != "OPTIONS" and not self.logged_in(method, headers, nonce):
                    self.refused += "authorization" in headers
                    status = "401 Unauthorized"
                    reply.append(f'WWW-Authenticate: Digest realm="cam", nonce="{nonce}"')
                elif method == "OPTIONS":
                    reply.append("Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN")
                elif method == "DESCRIBE":
                    body = sdp
                    reply += ["Content-Type: application/sdp", f"Content-Length: {len(sdp)}"]
                elif method == "SETUP":
                    reply.append("Transport: RTP/AVP/TCP;unicast;interleaved=0-1")
                conn.sendall("\r\n".join([f"RTSP/1.0 {status}", *reply, "", ""]).encode() + body)
                if method == "PLAY" and status == "200 OK":
                    threading.Thread(target=self.play, args=(conn,), daemon=True).start()
        except OSError:
            pass

    def play(self, conn):
        seq, ts = 0, 0

        def rtp(payload, last):
            nonlocal seq
            seq += 1
            packet = struct.pack(">BBHII", 0x80, 96 | (last << 7), seq & 0xFFFF, ts, 1) + payload
            conn.sendall(b"$\0" + struct.pack(">H", len(packet)) + packet)
        try:
            while True:
                for nal in self.nals:
                    picture = nal[0] & 31 in (1, 5)
                    if len(nal) <= 1400:
                        rtp(nal, picture)
                    else:                                   # too big for one packet: FU-A fragments
                        parts = [nal[i:i + 1398] for i in range(1, len(nal), 1398)]
                        for i, part in enumerate(parts):
                            flags = (i == 0) << 7 | (i == len(parts) - 1) << 6
                            rtp(bytes([nal[0] & 0xE0 | 28, flags | nal[0] & 31]) + part, picture and i == len(parts) - 1)
                    if picture:
                        ts += 90000 // FPS
                        time.sleep(1 / FPS)
        except OSError:
            pass


class VideoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.camera = PretendCamera(make_video())
        app.RTSP_PORT = cls.camera.port

    def setUp(self):
        self.camera.refused = 0
        app.CONFIG.update(username=USER, password=PASSWORD)
        self.cam = app.Camera("127.0.0.1")

    def test_live_video(self):
        stream = app.Stream(self.cam, "sd")
        try:
            deadline = time.time() + 30
            while stream.seq < 5 and time.time() < deadline:
                time.sleep(0.1)
            self.assertGreaterEqual(stream.seq, 5, self.cam.error)
            self.assertEqual((stream.frame[:2], stream.frame[-2:]), (b"\xff\xd8", b"\xff\xd9"))
            self.assertEqual(self.cam.error, "")
        finally:
            stream.alive = False
            stream._kill()

    def test_wrong_password_is_tried_once(self):
        app.CONFIG["password"] = "wrong"
        p = app.spawn_ffmpeg(self.cam, "sd", ["-loglevel", "error"], ["-f", "null", "-"], stderr=subprocess.PIPE)
        self.assertIn(b"401", p.communicate(timeout=30)[1])
        self.assertEqual(self.camera.refused, 1)       # more would get the camera to lock the account

    def test_recording(self):
        out = os.path.join(_home, "rec.mkv")
        p = app.spawn_ffmpeg(self.cam, "hd", ["-loglevel", "error"], ["-t", "1", "-c", "copy", "-y", out],
                             stderr=subprocess.PIPE)
        self.assertEqual((p.communicate(timeout=30)[1], p.returncode), (b"", 0))
        self.assertGreater(os.path.getsize(out), 1000)


class LibraryTest(unittest.TestCase):
    @unittest.skipIf(sys.version_info < (3, 11), "pytapo's own libraries need Python 3.11")
    def test_pytapo_still_has_what_the_controls_use(self):
        with open(app.__file__, encoding="utf-8") as f:
            source = f.read()
        used = set(re.findall(r"\bt\.(\w+)\(", source)) | set(re.findall(r"\.tapo\(\)\.(\w+)\(", source))
        self.assertGreater(len(used), 20)
        self.assertEqual([m for m in sorted(used) if not callable(getattr(app.Tapo, m, None))], [])


if __name__ == "__main__":
    unittest.main()
