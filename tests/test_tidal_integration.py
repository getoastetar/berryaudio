"""Unit tests for Berryaudio's native tidal-connect-ng integration."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import socket
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

BERRYAUDIO_ROOT = Path(__file__).resolve().parent.parent
if str(BERRYAUDIO_ROOT) not in sys.path:
    sys.path.insert(0, str(BERRYAUDIO_ROOT))

# Stub Linux/GStreamer-only modules when running tests on macOS/CI
if "gi" not in sys.modules:
    gi_mod = types.ModuleType("gi")
    gi_mod.require_version = lambda *a, **kw: None
    repo_mod = types.ModuleType("gi.repository")
    glib_mod = types.ModuleType("GLib")
    glib_mod.source_remove = lambda *a: True
    glib_mod.timeout_add = lambda *a: 1
    gst_mod = types.ModuleType("Gst")
    gst_mod.SECOND = 1_000_000_000
    gst_mod.State = types.SimpleNamespace(NULL=0, PAUSED=1, PLAYING=2)
    gst_mod.Format = types.SimpleNamespace(TIME=3)
    gst_mod.SeekFlags = types.SimpleNamespace(FLUSH=1, KEY_UNIT=2)
    gst_mod.SeekType = types.SimpleNamespace(SET=1, NONE=0)
    repo_mod.GLib = glib_mod
    repo_mod.Gst = gst_mod
    gi_mod.repository = repo_mod
    sys.modules["gi"] = gi_mod
    sys.modules["gi.repository"] = repo_mod

if "alsaaudio" not in sys.modules:
    alsa_mod = types.ModuleType("alsaaudio")
    alsa_mod.ALSAAudioError = type("ALSAAudioError", (Exception,), {})
    alsa_mod.Mixer = MagicMock()
    sys.modules["alsaaudio"] = alsa_mod

try:
    import camilladsp  # noqa: F401
except ModuleNotFoundError:
    cam_mod = types.ModuleType("camilladsp")
    cam_mod.CamillaClient = MagicMock()
    cam_mod.ProcessingState = types.SimpleNamespace(RUNNING="Running", PAUSED="Paused")
    sys.modules["camilladsp"] = cam_mod

try:
    import yaml  # noqa: F401
except ModuleNotFoundError:
    yaml_mod = types.ModuleType("yaml")
    yaml_mod.safe_load = lambda stream: json.loads(stream.read())
    yaml_mod.dump = lambda data, stream, **kw: stream.write(json.dumps(data))
    sys.modules["yaml"] = yaml_mod

try:
    import pydantic  # noqa: F401
except ModuleNotFoundError:
    pyd_mod = types.ModuleType("pydantic")
    pyd_cfg = types.ModuleType("pydantic.config")
    pyd_fields = types.ModuleType("pydantic.fields")
    pyd_types = types.ModuleType("pydantic.types")

    class _FieldInfo:
        def __init__(self, default=..., default_factory=None, **kwargs):
            self.default = default
            self.default_factory = default_factory

    def _field(default=..., *, default_factory=None, **kwargs):
        return _FieldInfo(default=default, default_factory=default_factory)

    class _BaseModel:
        def __init__(self, **kwargs):
            cls_ann = {}
            for base in reversed(self.__class__.__mro__):
                cls_ann.update(getattr(base, "__annotations__", {}))
            for attr, val in list(self.__class__.__dict__.items()):
                if attr.startswith("_") or attr == "model_config" or callable(val):
                    continue
                if isinstance(val, _FieldInfo):
                    if attr in kwargs:
                        v = kwargs[attr]
                        if isinstance(v, dict) and val.default_factory is not None:
                            v = val.default_factory(**v)
                        setattr(self, attr, v)
                    elif val.default_factory is not None:
                        setattr(self, attr, val.default_factory())
                    elif val.default is not ...:
                        setattr(self, attr, val.default)
                elif attr in kwargs:
                    setattr(self, attr, kwargs[attr])
                else:
                    setattr(self, attr, val)
            for k, v in kwargs.items():
                if not hasattr(self, k):
                    setattr(self, k, v)
            # Ensure nested State dict converts to State object like pydantic does
            if hasattr(self, "state") and isinstance(self.state, dict) and "State" in globals():
                pass

        @classmethod
        def model_rebuild(cls):
            return None

        def model_dump(self, **kwargs):
            return dict(self.__dict__)

    pyd_mod.BaseModel = _BaseModel
    pyd_mod.Field = _field
    pyd_mod.ConfigDict = lambda **kw: kw
    pyd_mod.TypeAdapter = MagicMock()
    pyd_cfg.ConfigDict = lambda **kw: kw
    pyd_fields.Field = _field
    pyd_types.UUID = str
    pyd_types.NonNegativeInt = int
    sys.modules["pydantic"] = pyd_mod
    sys.modules["pydantic.config"] = pyd_cfg
    sys.modules["pydantic.fields"] = pyd_fields
    sys.modules["pydantic.types"] = pyd_types

from core.models import Source  # noqa: E402
from core.types import PlaybackState  # noqa: E402
from dsp.dsp import DspExtension  # noqa: E402
from mixer.mixer import MixerExtension  # noqa: E402
from playback.playback import PlaybackExtension  # noqa: E402
from scripts.patch_web_tidal import MARKER, patch_bundle  # noqa: E402
from tidal.auth import validate_certificate_pem  # noqa: E402
from tidal.spkcon import FrameDecoder, SpkconClient, encode_frame  # noqa: E402
from tidal.tidal import TidalExtension  # noqa: E402


class FakeCore:
    def __init__(self):
        self.requests: list[tuple[str, dict]] = []
        self.events: list[dict] = []
        self.handlers: dict[str, object] = {}

    def is_callable(self, full_method: str) -> bool:
        return full_method in self.handlers

    async def request(self, full_method: str, **params):
        self.requests.append((full_method, params))
        handler = self.handlers.get(full_method)
        if handler is None:
            return None
        if inspect.iscoroutinefunction(handler):
            return await handler(**params)
        if callable(handler):
            return handler(**params)
        return handler

    def send(self, *, target=None, **kwargs):
        self.events.append({"target": target, **kwargs})


class FakeDB:
    def __init__(self):
        self.saved: list[dict] = []

    def set_config(self, cfg: dict):
        self.saved.append(cfg)


class TestSpkconFraming(unittest.TestCase):
    def test_encode_decode_roundtrip_and_chunking(self):
        received: list[str] = []
        decoder = FrameDecoder(received.append)

        p1 = {"command": "play", "requestId": 1}
        p2 = {"command": "seek", "requestId": 2, "position": 12345}
        wire = encode_frame(p1) + encode_frame(p2)

        # Feed 1 byte at a time to stress incremental decoding
        for i in range(len(wire)):
            decoder.feed(wire[i : i + 1])

        self.assertEqual(len(received), 2)
        self.assertEqual(json.loads(received[0]), p1)
        self.assertEqual(json.loads(received[1]), p2)

    def test_payload_limit_rejected(self):
        with self.assertRaises(ValueError):
            encode_frame("x" * 0x10000)


class TestSpkconClientUnixSocket(unittest.IsolatedAsyncioTestCase):
    async def test_request_response_correlation(self):
        client_sock, server_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        inbound_from_client: list[dict] = []
        server_got_request = asyncio.Event()

        srv_reader, srv_writer = await asyncio.open_connection(sock=server_sock)

        async def serve():
            frames: list[str] = []
            dec = FrameDecoder(frames.append)
            try:
                while True:
                    chunk = await srv_reader.read(1024)
                    if not chunk:
                        break
                    dec.feed(chunk)
                    for raw in frames:
                        pkt = json.loads(raw)
                        inbound_from_client.append(pkt)
                        server_got_request.set()
                        srv_writer.write(
                            encode_frame(
                                {
                                    "command": "notifyRequestResult",
                                    "requestId": pkt["requestId"],
                                    "resultCode": 0,
                                }
                            )
                        )
                        await srv_writer.drain()
                    frames.clear()
            finally:
                srv_writer.close()

        srv_task = asyncio.create_task(serve())
        got_packets: list[dict] = []
        connected_ev = asyncio.Event()

        async def on_pkt(pkt: dict):
            got_packets.append(pkt)

        async def on_conn(ok: bool):
            if ok:
                connected_ev.set()

        client = SpkconClient("/tmp/unused.sock", on_packet=on_pkt, on_connected=on_conn)
        try:
            with patch(
                "tidal.spkcon.asyncio.open_unix_connection",
                new=AsyncMock(return_value=await asyncio.open_connection(sock=client_sock)),
            ):
                client.start()
                await asyncio.wait_for(connected_ev.wait(), timeout=3.0)
                rc = await client.send_command("seek", wait_result=True, position=42000)
                self.assertEqual(rc, 0)
                await asyncio.wait_for(server_got_request.wait(), timeout=3.0)
                self.assertEqual(inbound_from_client[0]["command"], "seek")
                self.assertEqual(inbound_from_client[0]["position"], 42000)
                self.assertTrue(any(p.get("command") == "notifyRequestResult" for p in got_packets))
        finally:
            await client.stop()
            srv_task.cancel()
            try:
                await srv_task
            except asyncio.CancelledError:
                pass


class TestTidalExtensionLifecycle(unittest.IsolatedAsyncioTestCase):
    def _make_ext(self, tmpdir: Path, *, has_hw_mixer: bool = True, with_creds: bool = True):
        core = FakeCore()
        db = FakeDB()
        binary = tmpdir / "tidal-connect-ng"
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        cert = tmpdir / "device.pem"
        if with_creds:
            cert.write_text("dummy", encoding="utf-8")

        config = {
            "system": {"hostname": "HiFiBerry-Test"},
            "mixer": {"hw_device": "hw:CARD=sndrpihifiberry,DEV=0", "volume_device": "Digital"},
            "tidal": {
                "binary_path": str(binary),
                "certificate_path": str(cert),
                "client_id": "TESTCLIENT123456" if with_creds else "",
                "socket_path": str(tmpdir / "spkcon.sock"),
                "python_tidal_path": str(tmpdir / "no-python-tidal"),
                "python_tidal_session": str(tmpdir / "tidal-session.json"),
                "python_bin": sys.executable,
                "model_name": "Berryaudio",
            },
        }
        ext = TidalExtension("tidal", core, db, config)
        core.handlers["mixer.has_hardware_mixer"] = has_hw_mixer
        core.handlers["mixer.get_volume"] = 60
        core.handlers["mixer.get_mute"] = False
        core.handlers["source.get"] = lambda: ext._source
        return ext, core, db

    async def test_dac_handoff_and_metadata_and_volume(self):
        with tempfile.TemporaryDirectory() as td:
            ext, core, _ = self._make_ext(Path(td), has_hw_mixer=True, with_creds=True)
            ext._has_hw_mixer = True
            ext._spkcon = MagicMock()
            ext._spkcon.connected = True
            ext._spkcon.send_command = AsyncMock(return_value=0)

            async def fake_source_set(uri=None):
                if uri == "tidal":
                    await ext.on_start_service()
                return True

            core.handlers["source.set"] = fake_source_set
            core.handlers["dsp.service"] = AsyncMock(return_value=True)
            core.handlers["dsp.set_capture_device"] = AsyncMock(return_value=True)

            # 1. Phone requests resources -> stops DSP -> grants resources
            await ext._on_spkcon_packet({"command": "requestResources"})
            self.assertIn(("source.set", {"uri": "tidal"}), core.requests)
            self.assertIn(("dsp.service", {"state": "stop"}), core.requests)
            ext._spkcon.send_command.assert_any_call("grantResources")
            self.assertTrue(ext._dsp_stopped_by_tidal)

            # 2. Audio format + media changed (24-bit / 192 kHz FLAC)
            await ext._on_spkcon_packet(
                {
                    "command": "notifyAudioFormatUpdated",
                    "audioSamplingRate": 192000,
                    "audioBitPerSample": 24,
                    "audioChannels": 2,
                    "audioCodec": 4,
                    "audioBitrate": 9216000,
                }
            )
            await ext._on_spkcon_packet(
                {
                    "command": "notifyMediaChanged",
                    "mediaInfo": {
                        "mediaId": "998877",
                        "metadata": {
                            "title": "High-Res Track",
                            "artists": ["Artist One"],
                            "albumTitle": "Master Album",
                            "duration": 245000,
                            "images": {"high": {"url": "https://img.example/cover.jpg"}},
                        },
                    },
                }
            )
            self.assertEqual(ext._tl_track.track.name, "High-Res Track")
            self.assertEqual(ext._tl_track.track.sample_rate, 192000)
            self.assertEqual(ext._tl_track.track.bit_depth, "24bit")
            self.assertEqual(ext._tl_track.track.audio_codec, "FLAC")

            # 3. Playback state & seek
            await ext._on_spkcon_packet(
                {"command": "notifyPlayerStatusChanged", "playerState": "BUFFERING", "progress": 0}
            )
            self.assertIn(("playback.set_state", {"state": PlaybackState.BUFFERING}), core.requests)
            buf_events = [e for e in core.events if e.get("event") == "playback_buffering"]
            self.assertTrue(buf_events)
            self.assertEqual(buf_events[-1].get("percent"), 0)

            await ext._on_spkcon_packet(
                {"command": "notifyPlayerStatusChanged", "playerState": "PLAYING", "progress": 10000}
            )
            self.assertIn(("playback.set_state", {"state": PlaybackState.PLAYING}), core.requests)
            await ext.on_seek(55000)
            ext._spkcon.send_command.assert_any_call("seek", position=55000)

            # 4. Inbound volume from TIDAL app -> hardware mixer.py
            await ext._on_spkcon_packet(
                {"command": "setVolumeMute", "volume": {"level": 0.42, "mute": False}}
            )
            self.assertIn(("mixer.set_volume", {"volume": 42}), core.requests)
            self.assertNotIn(("mixer.set_mute", {"mute": False}), core.requests)

            # Actual mute state transition still propagates
            await ext._on_spkcon_packet(
                {"command": "setVolumeMute", "volume": {"level": 0.42, "mute": True}}
            )
            self.assertIn(("mixer.set_mute", {"mute": True}), core.requests)

            # 5. Switch away from TIDAL -> revokes resources & restarts CamillaDSP
            await ext.on_stop_service()
            ext._spkcon.send_command.assert_any_call(
                "revokeResources", wait_result=True, timeout=3.0
            )
            self.assertIn(("dsp.service", {"state": "start"}), core.requests)
            self.assertFalse(ext._dsp_stopped_by_tidal)

    async def test_daemon_command_selects_software_volume_without_hw_mixer(self):
        with tempfile.TemporaryDirectory() as td:
            ext, core, _ = self._make_ext(Path(td), has_hw_mixer=False, with_creds=True)
            with patch("tidal.tidal.subprocess.Popen") as popen_mock, patch(
                "tidal.tidal.SpkconClient"
            ) as spk_cls:
                popen_mock.return_value = MagicMock(stdout=None, stderr=None, poll=lambda: None)
                spk_cls.return_value = MagicMock(start=MagicMock(), stop=AsyncMock())
                await ext._start_daemon()
                args = popen_mock.call_args[0][0]
                self.assertIn("--audio-backend", args)
                self.assertEqual(args[args.index("--audio-backend") + 1], "alsa")
                self.assertEqual(args[args.index("--volume") + 1], "software")
                self.assertEqual(args[args.index("--playback-device") + 1], "hw:CARD=sndrpihifiberry,DEV=0")
                await ext._stop_daemon()

    async def test_credentials_and_pkce_status_transitions(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ext, _, db = self._make_ext(td_path, has_hw_mixer=True, with_creds=False)

            st0 = await ext.on_get_status()
            self.assertEqual(st0["mode"], "unconfigured")
            self.assertFalse(st0["enabled"])

            key = td_path / "k.pem"
            cert = td_path / "c.pem"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                    "-days",
                    "1",
                    "-subj",
                    "/CN=tcng-cred",
                ],
                check=True,
                capture_output=True,
            )
            pem = cert.read_text() + key.read_text()

            with patch.object(ext, "_start_daemon", new=AsyncMock()) as start_mock:
                st1 = await ext.on_save_credentials(client_id="ABC1234567890XYZ", certificate_pem=pem)
                start_mock.assert_awaited_once()

            self.assertEqual(st1["mode"], "standard")
            self.assertTrue(st1["enabled"])
            self.assertEqual(db.saved[-1], {"tidal": {"client_id": "ABC1234567890XYZ"}})
            self.assertEqual(os.stat(td_path / "device.pem").st_mode & 0o777, 0o600)

            # Simulate PKCE completion creating session + python-tidal dir
            (td_path / "no-python-tidal").mkdir()
            (td_path / "tidal-session.json").write_text('{"token":"ok"}', encoding="utf-8")
            with patch.object(ext._pkce, "complete", new=AsyncMock(return_value={"session_path": str(td_path / "tidal-session.json")})), \
                 patch.object(ext, "_start_daemon", new=AsyncMock()) as start_mock2:
                res = await ext.on_complete_pkce_login("https://tidal.com/android/login/auth?code=abc")
                start_mock2.assert_awaited_once()
            self.assertEqual(res["status"]["mode"], "hires")
            self.assertTrue(res["status"]["has_pkce_session"])


class TestPlaybackAndMixerDelegation(unittest.IsolatedAsyncioTestCase):
    async def test_playback_delegates_to_active_external_source(self):
        core = FakeCore()
        db = FakeDB()
        config = {"mixer": {"output_device": "hw:0,0"}}
        pb = PlaybackExtension("playback", core, db, config)

        tidal_src = Source(
            name="TIDAL Connect",
            uri="tidal",
            enabled=True,
            controls=["play", "pause", "stop", "next", "previous", "seek"],
        )
        core.handlers["source.get"] = tidal_src
        core.handlers["tidal.play"] = AsyncMock(return_value=True)
        core.handlers["tidal.pause"] = AsyncMock(return_value=True)
        core.handlers["tidal.next"] = AsyncMock(return_value=True)
        core.handlers["tidal.previous"] = AsyncMock(return_value=True)
        core.handlers["tidal.seek"] = AsyncMock(return_value=True)

        self.assertTrue(await pb.on_play())
        self.assertTrue(await pb.on_pause())
        self.assertTrue(await pb.on_next())
        self.assertTrue(await pb.on_previous())
        self.assertTrue(await pb.on_seek(12345))

        core.handlers["tidal.play"].assert_awaited_once()
        core.handlers["tidal.pause"].assert_awaited_once()
        core.handlers["tidal.next"].assert_awaited_once()
        core.handlers["tidal.previous"].assert_awaited_once()
        core.handlers["tidal.seek"].assert_awaited_once_with(time_position=12345)

    async def test_mixer_software_fallback_routes_to_tidal(self):
        core = FakeCore()
        db = MagicMock()
        config = {"mixer": {"hw_device": "hw:0,0", "volume_default": 50, "volume_device": "Software"}}
        mixer = MixerExtension("mixer", core, db, config)
        mixer._mixer = None

        core.handlers["source.get"] = Source(name="TIDAL Connect", uri="tidal", enabled=True)
        core.handlers["tidal.set_volume"] = AsyncMock(return_value=77)
        core.handlers["tidal.set_mute"] = AsyncMock(return_value=True)

        self.assertFalse(mixer.on_has_hardware_mixer())
        await mixer.on_set_volume(77)
        await asyncio.sleep(0.05)
        core.handlers["tidal.set_volume"].assert_awaited_once_with(volume=77)
        self.assertTrue(await mixer.on_set_mute(True))
        core.handlers["tidal.set_mute"].assert_awaited_once_with(mute=True)

    async def test_mixer_without_playback_switch_handles_mute_cleanly(self):
        import alsaaudio

        core = FakeCore()
        db = MagicMock()
        config = {"mixer": {"hw_device": "hw:3,0", "volume_default": 80, "volume_device": "DAC"}}
        mixer = MixerExtension("mixer", core, db, config)
        hw = MagicMock()
        hw.getmute.side_effect = alsaaudio.ALSAAudioError("Mixer DAC,0 has no playback switch capabilities (hw:3)")
        hw.setmute.side_effect = alsaaudio.ALSAAudioError("Mixer DAC,0 has no playback switch capabilities (hw:3)")
        hw.getvolume.return_value = [80, 80]
        mixer._mixer = hw

        self.assertFalse(await mixer.on_get_mute())
        # Calling unmute when already unmuted must not clobber hardware volume
        hw.setvolume.reset_mock()
        self.assertFalse(await mixer.on_set_mute(False))
        hw.setvolume.assert_not_called()

        self.assertTrue(await mixer.on_set_mute(True))
        hw.setvolume.assert_called_with(0)
        self.assertFalse(await mixer.on_set_mute(False))
        self.assertGreater(hw.setvolume.call_args[0][0], 0)

    async def test_dsp_offline_fallback_on_stopped_and_connection_refused(self):
        core = FakeCore()
        db = MagicMock()
        dsp = DspExtension("dsp", core, db, {"dsp": {}, "mixer": {}})
        expected_cfg = {"devices": {"samplerate": 44100}, "filters": {}}

        with patch.object(dsp, "_read_config", return_value=expected_cfg), \
             patch("dsp.dsp.subprocess.run") as subproc_run, \
             patch("dsp.dsp.CamillaClient") as cam_cls:
            await dsp.on_service("stop")
            subproc_run.assert_called_once()
            cam_cls.assert_not_called()

            # While stopped for bit-perfect bypass, read/poll calls return config/None without connecting
            self.assertEqual(dsp.on_get_config(), expected_cfg)
            self.assertIsNone(dsp.on_status())
            self.assertIsNone(dsp.on_signal_levels())
            self.assertEqual(dsp.on_get_volume(), 0.0)
            self.assertFalse(dsp.on_get_mute())
            cam_cls.assert_not_called()

            # Even if _service_stopped is False and socket refuses connection, get_config falls back
            dsp._service_stopped = False
            cam_instance = MagicMock()
            cam_instance.connect.side_effect = ConnectionRefusedError(111, "Connection refused")
            cam_cls.return_value = cam_instance
            subproc_run.return_value = types.SimpleNamespace(returncode=3)
            self.assertEqual(dsp.on_get_config(), expected_cfg)
            self.assertIsNone(dsp.on_status())

            # When active again, live CamillaClient config takes precedence
            live_cfg = {"devices": {"samplerate": 96000}}
            live_client = MagicMock()
            live_client.config.active.return_value = live_cfg
            cam_cls.return_value = live_client
            await dsp.on_service("start")
            self.assertEqual(dsp.on_get_config(), live_cfg)


class TestAuthAndBundlePatch(unittest.TestCase):
    def test_validate_pem_and_patch_idempotency(self):
        ok, err = validate_certificate_pem("not a pem")
        self.assertFalse(ok)
        self.assertIn("CERTIFICATE", err)

        # Generate a temporary self-signed PEM with openssl if available
        with tempfile.TemporaryDirectory() as td:
            key = Path(td) / "k.pem"
            cert = Path(td) / "c.pem"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                    "-days",
                    "1",
                    "-subj",
                    "/CN=tcng-test",
                ],
                check=True,
                capture_output=True,
            )
            combined = cert.read_text() + key.read_text()
            ok, err = validate_certificate_pem(combined)
            self.assertTrue(ok, err)

        bundle_path = BERRYAUDIO_ROOT / "web" / "www" / "assets" / "index.js"
        content = bundle_path.read_text(encoding="utf-8")
        self.assertIn(MARKER, content)
        self.assertEqual(patch_bundle(content), content)


if __name__ == "__main__":
    unittest.main()
