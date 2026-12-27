"""`inbox_log`: a ReplyChannel that writes each message to a file.

Files rather than a table, for two reasons. The reply the customer gets is
the one artefact a person most wants to read with their own eyes, and
`cat var/inbox/*.json` needs no database client. And `smtp` will replace this
one day, at which point the messages leave our storage entirely -- so writing
them anywhere in our schema would build a habit the real adapter cannot keep.

De-duplication is this adapter's problem, not the worker's, because email has
none of its own: a crash after sending but before recording is the ordinary
case, and the blueprint names sending twice as what breaks when `smtp` lands.
Here the dedupe key *is* the filename, so a second send with the same key
finds the file already there. `os.open` with `O_EXCL` does that check and the
write in one step, so two workers racing cannot both think they are first.
"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

from nivaranam.ports.errors import ReplyUndeliverable
from nivaranam.ports.health import Health
from nivaranam.ports.reply import DeliveryResult, DeliveryStatus, OutboundReply

NAME = "inbox_log"

#: Keys arrive from our own code and are already constrained, but this is the
#: one adapter that turns a value into a filesystem path, so it checks rather
#: than trusts. A key containing `../` would otherwise choose where to write.
_SAFE = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")


class InboxLogChannel:
    """Satisfies `ReplyChannel`."""

    def __init__(self, directory: str | Path) -> None:
        self._dir = Path(directory)

    # --- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)

    def health(self) -> Health:
        if not self._dir.is_dir():
            return Health(name=NAME, ok=False, detail=f"{self._dir} is not a directory")
        if not os.access(self._dir, os.W_OK):
            return Health(name=NAME, ok=False, detail=f"{self._dir} is not writable")
        sent = sum(1 for _ in self._dir.glob("*.json"))
        return Health(name=NAME, ok=True, detail=f"{sent} message(s) in {self._dir}")

    def close(self) -> None:
        return None

    # --- the channel ---------------------------------------------------------

    def send(self, message: OutboundReply) -> DeliveryResult:
        path = self._dir / f"{self._filename(message.dedupe_key)}.json"
        payload = json.dumps(
            {
                "tenant_id": message.tenant_id,
                "customer_ref": message.customer_ref,
                "subject": message.subject,
                "body": message.body,
                "dedupe_key": message.dedupe_key,
                "written_at": datetime.now(tz=UTC).isoformat(),
            },
            indent=2,
            ensure_ascii=False,
        )

        try:
            # Exclusive create: the existence check and the write are one
            # operation, so two workers racing on the same key cannot both
            # believe they are the first.
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return DeliveryResult(
                status=DeliveryStatus.DUPLICATE,
                detail=f"already sent; {path.name} exists",
            )
        except OSError as exc:
            raise ReplyUndeliverable(f"{NAME}: {exc.__class__.__name__}") from exc

        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload + "\n")
        except OSError as exc:
            # A half-written message is worse than none: the next attempt
            # would see the file and call it a duplicate.
            path.unlink(missing_ok=True)
            raise ReplyUndeliverable(f"{NAME}: {exc.__class__.__name__}") from exc

        return DeliveryResult(status=DeliveryStatus.SENT, detail=str(path))

    def _filename(self, dedupe_key: str) -> str:
        if not dedupe_key or any(ch not in _SAFE for ch in dedupe_key):
            raise ReplyUndeliverable(
                f"{NAME}: a dedupe key becomes a filename here, so it may only hold "
                f"letters, digits, '-' and '_'; got {dedupe_key!r}"
            )
        return dedupe_key
