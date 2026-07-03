"""
Minimal asyncio FTP server that accepts file uploads from DVR devices.

Commands supported (everything a typical MDVR client needs):
  USER, PASS, SYST, FEAT, TYPE, PWD, CWD, CDUP, MKD, PASV, STOR, QUIT, NOOP, LIST

CWD is fully tracked so that when the device does:
    CWD /01000000000001234567/
    STOR CH01_20260610_0900.mp4
the file lands at  recordings/01000000000001234567/CH01_20260610_0900.mp4
"""

import asyncio
import logging
import time
from pathlib import Path

log = logging.getLogger("ftp_srv")


class FTPSession:
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        root_dir: Path,
        server_ip: str,
        username: str,
        password: str,
        on_file_received,           # async callback(path, size, peer)
        pasv_min: int,
        pasv_max: int,
    ):
        self._reader  = reader
        self._writer  = writer
        self._root    = root_dir
        self._ip      = server_ip
        self._user    = username
        self._pass    = password
        self._on_file = on_file_received
        self._pmin    = pasv_min
        self._pmax    = pasv_max
        self._authed  = False
        self._login   = None
        self._cwd     = Path("/")   # current working directory (virtual, inside root)
        addr          = writer.get_extra_info("peername")
        self.peer     = f"{addr[0]}:{addr[1]}" if addr else "?"

    # ── path helpers ────────────────────────────────────────────────────────

    def _resolve(self, path: str) -> Path:
        """
        Resolve an FTP path to a safe relative Path inside root.
        Absolute FTP paths start from root; relative ones are relative to CWD.
        '..' cannot escape root.
        """
        raw = Path(path) if path.startswith("/") else self._cwd / path
        parts = []
        for part in raw.parts:
            if part in ("/", ""):
                continue
            elif part == "..":
                if parts:
                    parts.pop()
            elif part != ".":
                parts.append(part)
        return Path(*parts) if parts else Path(".")

    def _abs_cwd(self) -> str:
        """Return the virtual absolute path of CWD as a string, e.g. '/01234567'."""
        rel = str(self._cwd)
        return rel if rel.startswith("/") else "/" + rel

    # ── connection lifecycle ─────────────────────────────────────────────────

    async def run(self):
        log.info("FTP connect: %s", self.peer)
        # Match the GPSFTP Server (TTX) banner that ULV/KN DVR firmware expects
        banner = b"220-GPSFTP Server \r\n220-Welcome CMS\r\n220 Please visit CMS\r\n"
        log.debug("FTP> (banner)  [%s]", self.peer)
        self._writer.write(banner)
        try:
            await asyncio.wait_for(self._writer.drain(), timeout=10)
        except (asyncio.TimeoutError, OSError):
            pass
        try:
            while True:
                try:
                    line = await asyncio.wait_for(self._reader.readline(), timeout=300)
                except asyncio.TimeoutError:
                    break
                if not line:
                    break
                cmd_line = line.decode("latin-1", errors="replace").strip()
                if not cmd_line:
                    continue
                log.info("FTP< %s  [%s]", cmd_line, self.peer)
                parts = cmd_line.split(" ", 1)
                cmd = parts[0].upper()
                arg = parts[1] if len(parts) > 1 else ""
                await self._dispatch(cmd, arg)
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            log.info("FTP disconnect: %s", self.peer)
            try:
                self._writer.close()
            except Exception:
                pass

    async def _reply(self, code: int, text: str):
        line = f"{code} {text}\r\n"
        log.info("FTP> %s  [%s]", line.rstrip(), self.peer)
        self._writer.write(line.encode("latin-1"))
        try:
            await asyncio.wait_for(self._writer.drain(), timeout=10)
        except (asyncio.TimeoutError, OSError):
            pass

    # ── command dispatch ─────────────────────────────────────────────────────

    async def _dispatch(self, cmd: str, arg: str):
        if cmd == "USER":
            self._login = arg
            await self._reply(331, "Password required")

        elif cmd == "PASS":
            if self._login == self._user and arg == self._pass:
                self._authed = True
                await self._reply(230, "Login OK")
            else:
                log.warning("FTP auth failed  user=%r  from %s", self._login, self.peer)
                await self._reply(530, "Login incorrect")

        elif cmd == "SYST":
            await self._reply(215, "UNIX Type: L8")

        elif cmd == "FEAT":
            feat = (
                b"211-Features:\r\n"
                b" MDTM\r\n"
                b" REST STREAM\r\n"
                b" SIZE\r\n"
                b" MLST type*;size*;modify*;\r\n"
                b" MLSD\r\n"
                b" UTF8\r\n"
                b" CLNT\r\n"
                b" MFMT\r\n"
                b" PASV\r\n"
                b" EPSV\r\n"
                b"211 End\r\n"
            )
            self._writer.write(feat)
            try:
                await asyncio.wait_for(self._writer.drain(), timeout=10)
            except (asyncio.TimeoutError, OSError):
                pass

        elif cmd == "TYPE":
            await self._reply(200, "OK")

        elif cmd == "PWD":
            await self._reply(257, f'"{self._abs_cwd()}" is current directory')

        elif cmd == "CWD":
            new_rel = self._resolve(arg)
            new_abs = Path("/") / new_rel
            # Create the directory if it doesn't exist
            try:
                (self._root / new_rel).mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            self._cwd = new_abs
            log.debug("FTP CWD → %s  [%s]", self._cwd, self.peer)
            await self._reply(250, f'"{self._abs_cwd()}" is current directory')

        elif cmd == "CDUP":
            self._cwd = self._cwd.parent or Path("/")
            await self._reply(250, f'"{self._abs_cwd()}" is current directory')

        elif cmd == "MKD":
            rel = self._resolve(arg)
            try:
                (self._root / rel).mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            await self._reply(257, f'"/{rel}" created')

        elif cmd == "PASV":
            await self._handle_pasv()

        elif cmd == "STOR":
            if not self._authed:
                await self._reply(530, "Not logged in")
            else:
                await self._handle_stor(arg)

        elif cmd == "EPSV":
            # Extended passive — treat like PASV but return in EPSV format
            await self._handle_pasv(epsv=True)

        elif cmd == "REST":
            await self._reply(350, "Restarting at offset")

        elif cmd == "SIZE":
            await self._reply(213, "0")

        elif cmd == "MDTM":
            await self._reply(213, "19700101000000")

        elif cmd in ("CLNT", "MFMT", "OPTS"):
            await self._reply(200, "OK")

        elif cmd == "QUIT":
            await self._reply(221, "Goodbye")

        elif cmd in ("NOOP", "LIST", "NLST", "STAT", "ABOR"):
            await self._reply(200, "OK")

        else:
            log.warning("FTP unhandled: %s %r  [%s]", cmd, arg, self.peer)
            await self._reply(502, f"{cmd} not implemented")

    # ── PASV data listener ───────────────────────────────────────────────────

    async def _handle_pasv(self, epsv: bool = False):
        """Bind a data-listen port in the configured PASV range."""
        loop = asyncio.get_running_loop()
        conn_fut: asyncio.Future = loop.create_future()
        _pasv_open_ts = time.time()

        async def accept(r, w, _f=conn_fut):
            elapsed = time.time() - _pasv_open_ts
            peer = w.get_extra_info("peername")
            log.info("PASV data connected from %s  ctrl=%s  (%.3fs after PASV reply)",
                     peer, self.peer, elapsed)
            if not _f.done():
                _f.set_result((r, w))
            else:
                # Second connection on same PASV port — device retried; use newer conn
                try:
                    old_r, old_w = _f.result()
                    old_w.close()
                except Exception:
                    pass
                _f._result = (r, w)   # replace result in-place

        for port in range(self._pmin, self._pmax + 1):
            try:
                srv = await asyncio.start_server(
                    accept, host="0.0.0.0", port=port, reuse_address=True
                )
                self._pasv = (srv, conn_fut, port, _pasv_open_ts)
                log.info("PASV listening on port %d  [ctrl=%s]", port, self.peer)
                if epsv:
                    await self._reply(229, f"Entering Extended Passive Mode (|||{port}|)")
                else:
                    ip = self._ip.replace(".", ",")
                    p1, p2 = port >> 8, port & 0xFF
                    await self._reply(227, f"Entering Passive Mode ({ip},{p1},{p2})")
                return
            except OSError:
                continue

        await self._reply(425, "No PASV port available")

    # ── STOR file receiver ───────────────────────────────────────────────────

    async def _handle_stor(self, filename: str):
        """Receive a file and write it under the current working directory."""
        if not hasattr(self, "_pasv"):
            await self._reply(425, "Use PASV first")
            return

        srv, conn_fut, pasv_port, pasv_ts = self._pasv
        del self._pasv

        await self._reply(150, "Opening BINARY data connection")
        _stor_start = time.time()
        log.info("STOR waiting for data connection on port %d  filename=%s  [%s]",
                 pasv_port, filename, self.peer)

        try:
            r, w = await asyncio.wait_for(asyncio.shield(conn_fut), timeout=30)
        except asyncio.TimeoutError:
            srv.close()
            log.warning("STOR data connection TIMEOUT — device never connected to PASV port %d  [%s]",
                        pasv_port, self.peer)
            await self._reply(425, "Data connection timeout")
            return
        finally:
            srv.close()

        elapsed_to_connect = time.time() - _stor_start
        log.info("PASV data channel ready  port=%d  (%.3fs after 150 reply)  STOR=%s  [%s]",
                 pasv_port, elapsed_to_connect, filename, self.peer)

        # Resolve destination: CWD / bare filename (strip any path from filename)
        rel_dir = self._resolve(str(self._cwd))
        dest    = self._root / rel_dir / Path(filename).name
        dest.parent.mkdir(parents=True, exist_ok=True)

        log.info("STOR %s → %s  [%s]", filename, dest, self.peer)

        total = 0
        _first_chunk = True
        try:
            with open(dest, "wb") as fh:
                while True:
                    chunk = await asyncio.wait_for(r.read(65536), timeout=120)
                    if not chunk:
                        if _first_chunk:
                            log.warning("STOR data connection closed immediately with 0 bytes — "
                                        "device RST the data connection (file inaccessible on SD card?)  "
                                        "filename=%s  [%s]", filename, self.peer)
                        break
                    if _first_chunk:
                        _first_chunk = False
                        log.info("STOR first data chunk received (%d bytes)  filename=%s  [%s]",
                                 len(chunk), filename, self.peer)
                    fh.write(chunk)
                    total += len(chunk)
        except asyncio.TimeoutError:
            log.warning("STOR timeout during transfer after %d bytes: %s  [%s]", total, filename, self.peer)
            try:
                w.close()
            except Exception:
                pass
            await self._reply(426, "Timeout during transfer")
            return
        except (OSError, ConnectionResetError, BrokenPipeError) as e:
            log.error("STOR data connection error after %d bytes: %s  filename=%s  [%s]",
                      total, e, filename, self.peer)
            try:
                w.close()
            except Exception:
                pass
            # 426 = Connection closed / transfer aborted; device should retry
            await self._reply(426, f"Connection closed; transfer aborted ({e})")
            return
        finally:
            try:
                w.close()
            except Exception:
                pass

        duration = time.time() - _stor_start
        log.info("STOR done: %s  %d bytes  %.2fs  from %s", dest.name, total, duration, self.peer)
        await self._reply(226, f"Transfer complete ({total} bytes)")

        if self._on_file:
            try:
                await self._on_file(dest, total, self.peer)
            except Exception as e:
                log.error("on_file callback error: %s", e)


class FTPServer:
    """Listens for inbound FTP connections from DVR devices."""

    def __init__(
        self,
        host: str,
        port: int,
        root_dir,
        server_ip: str,
        username: str,
        password: str,
        on_file_received=None,
        pasv_min: int = 10004,
        pasv_max: int = 10010,
    ):
        self.host      = host
        self.port      = port
        self.root_dir  = Path(root_dir)
        self.server_ip = server_ip
        self.username  = username
        self.password  = password
        self._on_file  = on_file_received
        self._pmin     = pasv_min
        self._pmax     = pasv_max
        self._srv      = None
        self.root_dir.mkdir(parents=True, exist_ok=True)

    async def start(self):
        self._srv = await asyncio.start_server(
            self._handle, host=self.host, port=self.port, reuse_address=True
        )
        log.info("FTP server  %s:%d  root=%s  user=%s  PASV=%d-%d",
                 self.host, self.port, self.root_dir, self.username, self._pmin, self._pmax)

    async def serve_forever(self):
        async with self._srv:
            await self._srv.serve_forever()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        session = FTPSession(
            reader, writer,
            root_dir=self.root_dir,
            server_ip=self.server_ip,
            username=self.username,
            password=self.password,
            on_file_received=self._on_file,
            pasv_min=self._pmin,
            pasv_max=self._pmax,
        )
        await session.run()
