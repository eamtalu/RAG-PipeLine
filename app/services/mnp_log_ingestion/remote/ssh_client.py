# ssh_client.py — open an asyncssh connection / SFTP client to a LogSshSource (Windows OpenSSH).
#
#   Auth is by private key (a key file on the backend host via private_key_path, or inline
#   Fernet-encrypted material). We disable asyncssh's own known_hosts check and PIN the server's
#   host-key fingerprint ourselves: the first successful connect returns the fingerprint for the
#   caller to persist; every later connect must match it (MITM guard).

import asyncio
import logging
from contextlib import asynccontextmanager
from fnmatch import fnmatch

import asyncssh

from app.settings import settings
from app.persistence.models.log_ssh_source import LogSshSource
from app.services.mnp_log_ingestion.remote.secrets import decrypt
from app.services.source_ingestion import log_formats

logger = logging.getLogger(__name__)


class SshConfigError(RuntimeError):
    """The source is missing/incoherent config (e.g. no private key)."""


class SshConnectionError(RuntimeError):
    """Connection / auth / SFTP failure against the remote host."""


class SshHostKeyMismatch(SshConnectionError):
    """The server presented a host key different from the pinned fingerprint."""


def _load_keys(source: LogSshSource) -> tuple[list, str | None]:
    """Return (client_keys, passphrase) for asyncssh.connect from the source's stored credentials."""
    passphrase = decrypt(source.key_passphrase_enc) if source.key_passphrase_enc else None
    if source.private_key_path:
        return [source.private_key_path], passphrase
    if source.private_key_enc:
        material = decrypt(source.private_key_enc)
        try:
            key = asyncssh.import_private_key(material, passphrase)
        except asyncssh.KeyImportError as exc:
            raise SshConfigError(f"Stored private key could not be parsed: {exc}") from exc
        return [key], None
    raise SshConfigError(
        f"Source {source.name!r} has no private key configured "
        "(set private_key_path or inline private_key)."
    )


def get_fingerprint(conn: asyncssh.SSHClientConnection) -> str:
    """The connected server's host-key fingerprint, e.g. 'SHA256:abc…'."""
    return conn.get_server_host_key().get_fingerprint()


async def op(coro, what: str):
    """Run one SFTP operation (glob/stat/open/read/close) with a hard per-op timeout.

    asyncssh only bounds the initial connect; an established-but-stalled operation would otherwise
    hang forever, wedging the poller and pinning resources. A timeout raises SshConnectionError so
    the caller abandons the whole connection (a wait_for-cancelled SFTP channel is not safely
    reusable) and per-source isolation takes over."""
    try:
        return await asyncio.wait_for(coro, timeout=settings.ssh_operation_timeout_seconds)
    except asyncio.TimeoutError as exc:
        raise SshConnectionError(
            f"SFTP {what} exceeded {settings.ssh_operation_timeout_seconds:.0f}s"
        ) from exc


@asynccontextmanager
async def connect(source: LogSshSource):
    """Async context manager yielding (connection, server_fingerprint).

    Verifies the fingerprint against source.host_key_fingerprint when one is pinned; otherwise the
    caller should persist the returned fingerprint to pin it for next time.
    """
    keys, passphrase = _load_keys(source)
    try:
        conn = await asyncio.wait_for(
            asyncssh.connect(
                host=source.host, port=source.port, username=source.username,
                client_keys=keys, passphrase=passphrase,
                known_hosts=None,  # we pin the fingerprint ourselves below
                # Keepalive so a silently-dead peer is dropped (a hung read then raises instead of
                # blocking forever); no agent/x11/port forwarding — one connection, one SFTP channel.
                keepalive_interval=settings.ssh_keepalive_interval_seconds,
                keepalive_count_max=settings.ssh_keepalive_count_max,
            ),
            timeout=settings.ssh_connect_timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        raise SshConnectionError(
            f"SSH connect to {source.host}:{source.port} timed out "
            f"after {settings.ssh_connect_timeout_seconds:.0f}s"
        ) from exc
    except (OSError, asyncssh.Error) as exc:
        raise SshConnectionError(f"SSH connect to {source.host}:{source.port} failed: {exc}") from exc

    try:
        fp = get_fingerprint(conn)
        if source.host_key_fingerprint and fp != source.host_key_fingerprint:
            raise SshHostKeyMismatch(
                f"Host key for {source.host}:{source.port} changed "
                f"(pinned {source.host_key_fingerprint}, got {fp}) — refusing to connect."
            )
        yield conn, fp
    finally:
        conn.close()
        try:
            await conn.wait_closed()
        except Exception:  # best-effort close; nothing actionable on teardown
            pass


@asynccontextmanager
async def sftp(source: LogSshSource):
    """Async context manager yielding (sftp_client, server_fingerprint)."""
    async with connect(source) as (conn, fp):
        try:
            client = await conn.start_sftp_client()
        except (OSError, asyncssh.Error) as exc:
            raise SshConnectionError(f"Could not open SFTP on {source.host}: {exc}") from exc
        try:
            yield client, fp
        finally:
            client.exit()


NOTHING_MATCHED = (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath)


async def reason_nothing_is_there_yet(client, source: LogSshSource) -> str:
    """Why a listing matched nothing, when that is plain absence; raises when it is a fault.

    (folder missing) -> "the folder ... does not exist yet" ; (folder readable, no matching
    file) -> "no file in ... matches ... yet" ; (folder not readable, or it lists a matching
    file that the listing could not reach) -> raises.

    The SSH library answers "No matches found" for all of these alike, so the server is asked
    again, with calls that keep a permission error apart from an absence.
    """
    folder = source.remote_log_dir.rstrip("/") or "/"
    # Step 1: Ask for the folder itself, because only "no such file" means it is absent; a
    # denied or broken path raises here and is reported as the fault it is.
    try:
        await op(client.stat(folder), "stat")
    except NOTHING_MATCHED:
        return f"the folder {folder!r} does not exist yet"

    # Step 2: List the folder, otherwise a folder the account may not read would pass for an
    # empty one and the source would wait for ever on a permission that nobody fixes.
    names = [str(entry.filename) for entry in await op(client.readdir(folder), "readdir")]

    # Step 3: A matching name the listing could not reach is not absence, so it must fail.
    if any(fnmatch(name, source.file_glob) for name in names):
        raise SshConnectionError(
            f"{folder!r} lists a file matching {source.file_glob!r}, but it could not be read")
    return f"no file in {folder!r} matches {source.file_glob!r} yet"


def as_a_fault(reason: str) -> str:
    """The same finding worded for a kind that does not wait: it is wrong now, not "not yet".

    >>> as_a_fault("the folder 'C:/logs' does not exist yet")
    "the folder 'C:/logs' does not exist"
    >>> as_a_fault("no file in 'C:/logs' matches '*.log' yet")
    "no file in 'C:/logs' matches '*.log'"
    """
    return reason.removesuffix(" yet")


async def test_connection(source: LogSshSource) -> dict:
    """Connect, open SFTP, and list the remote dir — used by POST /logs/ssh-source/test. Returns the
    server fingerprint (to pin) and a sample of the matched files; raises SshConnectionError on
    failure with a human-readable reason."""
    async with sftp(source) as (client, fp):
        try:
            pattern = f"{source.remote_log_dir.rstrip('/')}/{source.file_glob}"
            # Bounded like every other SFTP call: a listing that never answers must end the
            # test with a timeout, not hold the request (and the dialog's row) for ever.
            matches = await op(client.glob(pattern), "glob")
        except NOTHING_MATCHED:
            # The library's "No matches found" does not say what is missing, so ask.
            try:
                reason = await reason_nothing_is_there_yet(client, source)
            except (OSError, asyncssh.Error) as fault:
                raise SshConnectionError(
                    f"Connected, but listing {source.remote_log_dir!r} failed: {fault}"
                ) from fault
            # A kind that waits for its files: connected and nothing there yet is a good test.
            # Any other kind fails as it always did, now saying which of the two it is.
            if not log_formats.traits_of(source.log_format).waits_for_its_files:
                raise SshConnectionError(f"Connected, but {as_a_fault(reason)}")
            return {"fingerprint": fp, "matched_files": 0, "sample": [], "waiting": reason}
        except (OSError, asyncssh.Error) as exc:
            raise SshConnectionError(
                f"Connected, but listing {source.remote_log_dir!r} failed: {exc}"
            ) from exc
        sample = sorted(str(m) for m in matches)[:25]
        return {"fingerprint": fp, "matched_files": len(matches), "sample": sample}
