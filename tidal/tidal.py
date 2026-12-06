"""Native TIDAL Connect extension for Berryaudio powered by tidal-connect-ng."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from core.actor import SourceActor
from core.models import Album, Artist, Image, Source, TlTrack, Track
from core.types import PlaybackState

from .auth import PkceLoginManager, validate_certificate_pem, write_secret_file
from .spkcon import SpkconClient

logger = logging.getLogger(__name__)

_CODEC_NAMES = {
    3: "AAC-LC",
    4: "FLAC",
    5: "HE-AAC",
}

_CONTROLS = ["play", "pause", "stop", "next", "previous", "seek"]


def _format_bit_depth(bits: int) -> str:
    if bits == 24:
        return "24bit"
    if bits == 32:
        return "32bit"
    if bits == 16:
        return "16bit"
    return f"{bits}bit" if bits else "16bit"


class TidalExtension(SourceActor):
    """SourceActor managing the tidal-connect-ng daemon, DAC handoff, and spkcon IPC."""

    def __init__(self, name, core, db, config):
        super().__init__()
        self._name = name
        self._core = core
        self._db = db
        self._config = config

        tidal_cfg = self._config.get("tidal", {})
        self._binary_path = tidal_cfg.get("binary_path", "/usr/local/bin/tidal-connect-ng")
        self._certificate_path = tidal_cfg.get(
            "certificate_path", "/usr/local/etc/tidal-connect-ng/device.pem"
        )
        self._client_id = tidal_cfg.get("client_id", "")
        self._socket_path = tidal_cfg.get("socket_path", "/tmp/tcng-spkcon.sock")
        self._python_tidal_path = tidal_cfg.get("python_tidal_path", "/opt/python-tidal")
        self._python_tidal_session = tidal_cfg.get(
            "python_tidal_session", "/usr/local/etc/tidal-connect-ng/tidal-session.json"
        )
        self._python_bin = tidal_cfg.get("python_bin", "/opt/tidal-venv/bin/python")
        self._model_name = tidal_cfg.get("model_name", "Berryaudio")
        self._friendly_name = (
            tidal_cfg.get("friendly_name")
            or self._config.get("system", {}).get("hostname")
            or "Berryaudio"
        )

        self._hw_device = self._config.get("mixer", {}).get("hw_device") or "default"
        self._volume_device = self._config.get("mixer", {}).get("volume_device") or ""

        self._source = Source(
            name="TIDAL Connect",
            uri=self._name,
            index=8,
            enabled=False,
            controls=list(_CONTROLS),
            state={"connected": False},
        )

        self._proc: subprocess.Popen | None = None
        self._spkcon: SpkconClient | None = None
        self._pkce = PkceLoginManager(
            self._python_bin, self._python_tidal_path, self._python_tidal_session
        )

        self._source_active = False
        self._casting = False
        self._dsp_stopped_by_tidal = False
        self._handoff_lock = asyncio.Lock()
        self._has_hw_mixer = False

        self._tl_track: TlTrack | None = None
        self._last_media_info: dict[str, Any] | None = None
        self._sample_rate = 44100
        self._bit_depth = "16bit"
        self._channels = 2
        self._audio_codec = "FLAC"
        self._bitrate = 0
        self._duration_ms = 0
        self._position_ms = 0
        self._play_state = PlaybackState.STOPPED

        self._timer_task: asyncio.Task | None = None
        self._timer_paused = True

        # Guard against volume sync echo loops between mixer.py and spkcon
        self._suppress_outbound_vol_until = 0.0
        self._suppress_inbound_vol_until = 0.0
        self._software_volume = 100
        self._software_mute = False

    def _has_credentials(self) -> bool:
        return bool(
            self._binary_path
            and os.path.isfile(self._binary_path)
            and self._certificate_path
            and os.path.isfile(self._certificate_path)
            and (self._client_id or self._has_pkce_session())
        )

    def _has_pkce_session(self) -> bool:
        return bool(
            self._python_tidal_path
            and os.path.isdir(self._python_tidal_path)
            and self._python_tidal_session
            and os.path.isfile(self._python_tidal_session)
        )

    def _refresh_enabled(self) -> None:
        self._source.enabled = self._has_credentials()

    async def on_start(self) -> None:
        self._refresh_enabled()
        if not os.path.isfile(self._binary_path):
            logger.warning("tidal-connect-ng binary missing at %s", self._binary_path)
        elif not self._source.enabled:
            logger.warning(
                "TIDAL Connect awaiting device certificate (%s) or client_id",
                self._certificate_path,
            )
        else:
            await self._start_daemon()
        logger.info("Started (enabled=%s)", self._source.enabled)

    async def on_stop(self) -> None:
        await self._pkce.cancel()
        await self._stop_timer()
        if self._casting and self._spkcon:
            await self._spkcon.send_command("revokeResources")
        await self._stop_daemon()
        if self._dsp_stopped_by_tidal:
            await self._restore_dsp()
        logger.info("Stopped")

    async def on_event(self, message: dict[str, Any]) -> None:
        event = message.get("event")
        if not event:
            return

        if event in ("volume_changed", "mixer_mute") and self._spkcon and self._spkcon.connected:
            if time.monotonic() < self._suppress_outbound_vol_until:
                return
            await self._push_mixer_to_spkcon()

    async def _push_mixer_to_spkcon(self) -> None:
        if not self._spkcon or not self._spkcon.connected:
            return
        vol = await self._core.request("mixer.get_volume")
        mute = await self._core.request("mixer.get_mute")
        level = max(0.0, min(1.0, (int(vol) if vol is not None else 0) / 100.0))
        await self._spkcon.send_command(
            "setVolumeMute",
            volume={"level": level, "mute": bool(mute)},
        )

    async def on_start_service(self) -> Source:
        """Called by source.set('tidal'). Releases CamillaDSP when configured."""
        self._source_active = True
        if self._has_credentials():
            async with self._handoff_lock:
                await self._stop_dsp()
        await self._reset_meta()
        return self._source

    async def on_stop_service(self) -> bool:
        """Called by source.set(<other>). Revokes casting if active and restores CamillaDSP."""
        self._source_active = False
        await self._stop_timer()
        if self._casting and self._spkcon and self._spkcon.connected:
            await self._spkcon.send_command("revokeResources", wait_result=True, timeout=3.0)
            self._casting = False
        self._source.state.connected = False
        await self._core.request("playback.clear")
        async with self._handoff_lock:
            await self._restore_dsp()
        return True

    # --- Daemon lifecycle ---------------------------------------------------------------

    async def _start_daemon(self) -> None:
        await self._stop_daemon()
        self._refresh_enabled()
        if not self._source.enabled:
            return

        try:
            self._has_hw_mixer = bool(await self._core.request("mixer.has_hardware_mixer"))
        except Exception:
            self._has_hw_mixer = False

        volume_mode = "off" if self._has_hw_mixer else "software"

        cmd = [
            self._binary_path,
            "--tc-certificate-path",
            self._certificate_path,
            "--friendly-name",
            self._friendly_name,
            "--model-name",
            self._model_name,
            "--playback-device",
            self._hw_device,
            "--audio-backend",
            "alsa",
            "--controller-unix-socket-path",
            self._socket_path,
            "--volume",
            volume_mode,
        ]
        if self._client_id:
            cmd.extend(["--clientid", self._client_id])

        if self._has_pkce_session():
            cmd.extend(
                [
                    "--python-tidal-path",
                    self._python_tidal_path,
                    "--python-tidal-session",
                    self._python_tidal_session,
                ]
            )
            if self._python_bin:
                cmd.extend(["--python-bin", self._python_bin])

        if os.path.exists(self._socket_path):
            try:
                os.unlink(self._socket_path)
            except OSError:
                pass

        logger.info(
            "Launching tidal-connect-ng (device=%s, volume=%s, hires=%s)",
            self._hw_device,
            volume_mode,
            self._has_pkce_session(),
        )
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._start_log_readers(self._proc)

        self._spkcon = SpkconClient(
            self._socket_path,
            on_packet=self._on_spkcon_packet,
            on_connected=self._on_spkcon_connected,
        )
        self._spkcon.start()

    async def _stop_daemon(self) -> None:
        if self._spkcon:
            await self._spkcon.stop()
            self._spkcon = None
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            if proc.poll() is None:
                proc.terminate()
                try:
                    await asyncio.to_thread(proc.wait, 3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    await asyncio.to_thread(proc.wait, 2.0)

    def _start_log_readers(self, proc: subprocess.Popen) -> None:
        def _pump(stream, is_err: bool) -> None:
            try:
                for line in iter(stream.readline, ""):
                    msg = line.strip()
                    if not msg:
                        continue
                    if is_err or "error" in msg.lower():
                        logger.warning("[tcng] %s", msg)
                    else:
                        logger.debug("[tcng] %s", msg)
            finally:
                stream.close()

        if proc.stdout:
            threading.Thread(target=_pump, args=(proc.stdout, False), daemon=True).start()
        if proc.stderr:
            threading.Thread(target=_pump, args=(proc.stderr, True), daemon=True).start()

    # --- CamillaDSP exclusive DAC handoff -----------------------------------------------

    async def _stop_dsp(self) -> None:
        if self._dsp_stopped_by_tidal:
            return
        try:
            await self._core.request("multiroom.stop_snapserver")
        except Exception:
            pass
        try:
            await self._core.request("dsp.service", state="stop")
            self._dsp_stopped_by_tidal = True
            await asyncio.sleep(0.2)
            logger.info("CamillaDSP stopped for bit-perfect TIDAL Connect bypass")
        except Exception as exc:
            logger.error("Failed to stop CamillaDSP: %s", exc)

    async def _restore_dsp(self) -> None:
        if not self._dsp_stopped_by_tidal:
            return
        try:
            await self._core.request("dsp.service", state="start")
            self._dsp_stopped_by_tidal = False
            await asyncio.sleep(0.3)
            await self._core.request("dsp.set_capture_device")
            logger.info("CamillaDSP restored after TIDAL Connect")
        except Exception as exc:
            logger.error("Failed to restore CamillaDSP: %s", exc)

    # --- spkcon handlers ----------------------------------------------------------------

    async def _on_spkcon_connected(self, is_connected: bool) -> None:
        logger.info("spkcon connected=%s", is_connected)
        if is_connected:
            await self._push_mixer_to_spkcon()

    async def _on_spkcon_packet(self, pkt: dict[str, Any]) -> None:
        cmd = pkt.get("command")
        if not cmd:
            return

        if cmd == "requestResources":
            await self._handle_request_resources()
        elif cmd == "releaseResources":
            await self._handle_release_resources()
        elif cmd == "notifySessionState":
            await self._handle_session_state(pkt)
        elif cmd == "notifyMediaChanged":
            await self._handle_media_changed(pkt)
        elif cmd == "notifyAudioFormatUpdated":
            await self._handle_audio_format(pkt)
        elif cmd == "notifyPlayerStatusChanged":
            await self._handle_player_status(pkt)
        elif cmd == "setVolumeMute":
            await self._handle_inbound_volume(pkt)
        elif cmd == "notifyPlaybackError":
            details = pkt.get("details", {})
            msg = details.get("description") or f"TIDAL playback error ({pkt.get('errorCode')})"
            self._core.send(target=["web", "display"], event="error", message=msg)

    async def _handle_request_resources(self) -> None:
        if not self._source_active:
            await self._core.request("source.set", uri=self._name)
        async with self._handoff_lock:
            await self._stop_dsp()
            self._casting = True
            if self._spkcon:
                await self._spkcon.send_command("grantResources")
                await self._push_mixer_to_spkcon()

    async def _handle_release_resources(self) -> None:
        self._casting = False
        self._source.state.connected = False
        await self._stop_timer()
        await self._core.request("playback.set_state", state=PlaybackState.STOPPED)
        await self._core.request("source.update_source", source=self._source)
        await self._reset_meta()
        self._core.send(
            target=["web", "display"],
            event="tidal_disconnected",
            name=self._source.state.name or "TIDAL",
        )
        async with self._handoff_lock:
            await self._restore_dsp()

    async def _handle_session_state(self, pkt: dict[str, Any]) -> None:
        state = int(pkt.get("state", 0))
        app_info = pkt.get("appInfo") or {}
        app_name = app_info.get("appName") or "TIDAL"

        if state == 2:  # Casting
            self._source.state.connected = True
            self._source.state.name = app_name
            await self._core.request("source.update_source", source=self._source)
            self._core.send(
                target=["web", "display"],
                event="tidal_connected",
                name=app_name,
            )
        elif state == 0 and self._source.state.connected:
            self._source.state.connected = False
            await self._core.request("source.update_source", source=self._source)
            self._core.send(
                target=["web", "display"],
                event="tidal_disconnected",
                name=self._source.state.name or app_name,
            )

    async def _handle_media_changed(self, pkt: dict[str, Any]) -> None:
        media_info = pkt.get("mediaInfo") or {}
        self._last_media_info = media_info
        await self._publish_track_metadata(media_info, emit_started=True)

    async def _handle_audio_format(self, pkt: dict[str, Any]) -> None:
        self._sample_rate = int(pkt.get("audioSamplingRate") or self._sample_rate or 44100)
        bits = int(pkt.get("audioBitPerSample") or 16)
        self._bit_depth = _format_bit_depth(bits)
        self._channels = int(pkt.get("audioChannels") or 2)
        self._bitrate = int(pkt.get("audioBitrate") or 0)
        codec_id = int(pkt.get("audioCodec") or 0)
        self._audio_codec = _CODEC_NAMES.get(codec_id, self._audio_codec)
        if self._last_media_info:
            await self._publish_track_metadata(self._last_media_info, emit_started=False)

    async def _publish_track_metadata(
        self, media_info: dict[str, Any], *, emit_started: bool
    ) -> None:
        meta = media_info.get("metadata") or {}
        title = meta.get("title") or "TIDAL Connect"
        artists_raw = meta.get("artists") or []
        artists = frozenset(Artist(name=a) for a in artists_raw if a)
        album_title = meta.get("albumTitle") or ""
        albums = frozenset([Album(name=album_title)]) if album_title else frozenset()
        duration_ms = int(meta.get("duration") or self._duration_ms or 0)
        self._duration_ms = duration_ms

        images_map = meta.get("images") or {}
        image_url = "/images/no_cover.jpg"
        for size in ("high", "medium", "low"):
            url = (images_map.get(size) or {}).get("url")
            if url:
                image_url = url
                break

        media_id = media_info.get("mediaId") or ""
        track_uri = f"tidal:track:{media_id}" if media_id else self._name
        track = Track(
            uri=track_uri,
            name=title,
            artists=artists,
            albums=albums,
            length=duration_ms,
            bitrate=self._bitrate,
            sample_rate=self._sample_rate,
            bit_depth=self._bit_depth,
            channels=self._channels,
            audio_codec=self._audio_codec,
            images=(Image(uri=image_url),),
        )
        self._tl_track = TlTrack(tlid=0, track=track)
        await self._core.request("playback.set_metadata", tl_track=self._tl_track)
        if emit_started:
            self._position_ms = 0
            self._core.send(
                target=["web", "display"],
                event="track_playback_started",
                tl_track=self._tl_track,
            )

    async def _handle_player_status(self, pkt: dict[str, Any]) -> None:
        pstate = pkt.get("playerState", "IDLE")
        progress = int(pkt.get("progress") or 0)
        duration = int(pkt.get("duration") or 0)
        if duration > 0:
            self._duration_ms = duration
        self._position_ms = max(0, progress)

        await self._core.request("playback.set_time_position", position_ms=self._position_ms)

        if pstate == "PLAYING":
            self._play_state = PlaybackState.PLAYING
            self._timer_paused = False
            self._ensure_timer()
            await self._core.request("playback.set_state", state=PlaybackState.PLAYING)
            self._core.send(
                target=["web", "display"],
                event="track_playback_resumed",
                tl_track=self._tl_track,
                time_position=self._position_ms,
            )
        elif pstate == "PAUSED":
            self._play_state = PlaybackState.PAUSED
            self._timer_paused = True
            await self._core.request("playback.set_state", state=PlaybackState.PAUSED)
            self._core.send(
                target=["web", "display"],
                event="track_playback_paused",
                tl_track=self._tl_track,
                time_position=self._position_ms,
            )
        elif pstate == "BUFFERING":
            self._play_state = PlaybackState.BUFFERING
            self._timer_paused = True
            await self._core.request("playback.set_state", state=PlaybackState.BUFFERING)
            self._core.send(
                target=["web", "display"],
                event="playback_buffering",
                percent=int(pkt.get("percent") or 0),
                buffering=True,
            )
        elif pstate == "IDLE":
            self._play_state = PlaybackState.STOPPED
            self._timer_paused = True
            await self._core.request("playback.set_state", state=PlaybackState.STOPPED)
            self._core.send(
                target=["web", "display"],
                event="track_position_updated",
                time_position=0,
            )

    async def _handle_inbound_volume(self, pkt: dict[str, Any]) -> None:
        if time.monotonic() < self._suppress_inbound_vol_until:
            return
        vol = pkt.get("volume") or {}
        level = max(0.0, min(1.0, float(vol.get("level", 0.0))))
        mute = bool(vol.get("mute", False))
        vol_pct = max(0, min(100, round(level * 100)))

        prev_vol = self._software_volume
        prev_mute = self._software_mute
        self._software_volume = vol_pct
        self._software_mute = mute
        self._suppress_outbound_vol_until = time.monotonic() + 1.2

        if self._has_hw_mixer:
            current_mute = bool(await self._core.request("mixer.get_mute"))
            if not mute:
                current_vol = await self._core.request("mixer.get_volume")
                if current_vol != vol_pct:
                    await self._core.request("mixer.set_volume", volume=vol_pct)
            if current_mute != mute:
                await self._core.request("mixer.set_mute", mute=mute)
        else:
            if vol_pct != prev_vol:
                self._core.send(
                    target=["web", "display"],
                    event="volume_changed",
                    volume=vol_pct,
                )
            if mute != prev_mute:
                self._core.send(
                    target=["web", "display"],
                    event="mixer_mute",
                    mute=mute,
                )

    async def _reset_meta(self) -> None:
        self._last_media_info = None
        self._position_ms = 0
        self._duration_ms = 0
        track = Track(
            uri=self._name,
            name="TIDAL Connect",
            sample_rate=self._sample_rate,
            bit_depth=self._bit_depth,
            channels=self._channels,
            audio_codec=self._audio_codec,
        )
        self._tl_track = TlTrack(tlid=0, track=track)
        await self._core.request("playback.set_metadata", tl_track=self._tl_track)

    def _ensure_timer(self) -> None:
        if self._timer_task is None or self._timer_task.done():
            self._timer_task = asyncio.create_task(self._elapsed_timer())

    async def _stop_timer(self) -> None:
        self._timer_paused = True
        if self._timer_task:
            self._timer_task.cancel()
            try:
                await self._timer_task
            except asyncio.CancelledError:
                pass
            self._timer_task = None

    async def _elapsed_timer(self) -> None:
        try:
            while True:
                if not self._timer_paused and self._play_state == PlaybackState.PLAYING:
                    await asyncio.sleep(1.0)
                    if not self._timer_paused:
                        self._position_ms += 1000
                        await self._core.request(
                            "playback.set_time_position", position_ms=self._position_ms
                        )
                else:
                    await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            pass

    # --- Delegated transport & volume methods ------------------------------------------

    async def on_play(self) -> bool:
        if not self._spkcon:
            return False
        if self._play_state == PlaybackState.PLAYING:
            return await self.on_pause()
        await self._spkcon.send_command("play")
        return True

    async def on_pause(self) -> bool:
        if not self._spkcon:
            return False
        await self._spkcon.send_command("pause")
        return True

    async def on_stop(self) -> bool:
        if not self._spkcon:
            return False
        await self._spkcon.send_command("stop")
        return True

    async def on_next(self) -> bool:
        if not self._spkcon:
            return False
        await self._spkcon.send_command("next")
        return True

    async def on_previous(self) -> bool:
        if not self._spkcon:
            return False
        await self._spkcon.send_command("previous")
        return True

    async def on_seek(self, time_position: int) -> bool:
        if not self._spkcon:
            return False
        pos = max(0, int(time_position))
        await self._spkcon.send_command("seek", position=pos)
        self._position_ms = pos
        self._core.send(
            target=["web", "display"],
            event="track_position_updated",
            time_position=pos,
        )
        return True

    async def on_set_volume(self, volume: int = 0) -> int:
        vol_pct = max(0, min(100, int(volume)))
        self._software_volume = vol_pct
        if self._spkcon and self._spkcon.connected:
            self._suppress_inbound_vol_until = time.monotonic() + 0.6
            await self._spkcon.send_command(
                "setVolumeMute",
                volume={"level": vol_pct / 100.0, "mute": self._software_mute},
            )
        return vol_pct

    async def on_get_volume(self) -> int:
        return self._software_volume

    async def on_set_mute(self, mute: bool = False) -> bool:
        self._software_mute = bool(mute)
        if self._spkcon and self._spkcon.connected:
            self._suppress_inbound_vol_until = time.monotonic() + 0.6
            await self._spkcon.send_command(
                "setVolumeMute",
                volume={
                    "level": self._software_volume / 100.0,
                    "mute": self._software_mute,
                },
            )
        return self._software_mute

    # --- Onboarding & credential RPCs ---------------------------------------------------

    async def on_get_status(self) -> dict[str, Any]:
        has_cert = bool(self._certificate_path and os.path.isfile(self._certificate_path))
        has_client_id = bool(self._client_id)
        has_pkce = self._has_pkce_session()
        binary_ok = bool(self._binary_path and os.path.isfile(self._binary_path))
        if not (binary_ok and has_cert and (has_client_id or has_pkce)):
            mode = "unconfigured"
        elif has_pkce:
            mode = "hires"
        else:
            mode = "standard"

        return {
            "binary_installed": binary_ok,
            "has_certificate": has_cert,
            "has_client_id": has_client_id,
            "has_pkce_session": has_pkce,
            "mode": mode,
            "enabled": self._source.enabled,
            "running": self._proc is not None and self._proc.poll() is None,
            "connected": bool(self._source.state.connected),
            "app_name": self._source.state.name,
            "certificate_path": self._certificate_path,
            "session_path": self._python_tidal_session,
        }

    async def on_save_credentials(
        self, client_id: str = "", certificate_pem: str = ""
    ) -> dict[str, Any]:
        if certificate_pem.strip():
            ok, err = validate_certificate_pem(certificate_pem)
            if not ok:
                raise ValueError(err)
            write_secret_file(self._certificate_path, certificate_pem.strip() + "\n")

        if client_id.strip():
            self._client_id = client_id.strip()
            self._db.set_config({"tidal": {"client_id": self._client_id}})

        self._refresh_enabled()
        if self._source.enabled:
            await self._start_daemon()
            await self._core.request("source.update_source", source=self._source)

        return await self.on_get_status()

    async def on_start_pkce_login(self) -> dict[str, Any]:
        return await self._pkce.start()

    async def on_complete_pkce_login(self, redirect_url: str) -> dict[str, Any]:
        result = await self._pkce.complete(redirect_url)
        self._refresh_enabled()
        if self._source.enabled:
            await self._start_daemon()
            await self._core.request("source.update_source", source=self._source)
        return {**result, "status": await self.on_get_status()}
