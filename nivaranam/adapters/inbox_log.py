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
finds the file already there.

**The message is written whole and then linked into place.** The first
version created the file with `O_EXCL` and wrote into it afterwards, which
reads as one step and is two: a worker killed in between left a **zero-byte
file under the dedupe key**, and the next attempt found that file, called the
message a duplicate, and recorded the reply as delivered. The customer was
never written to and nothing said so. M2 found it at the one point that could
see it (ADR-029). `os.link` keeps the property the `O_EXCL` was there for --
it fails if the name is taken, so two workers racing cannot both think they
are first -- and adds the one it never had: the name appears only once the
content behind it is complete.
"""

import json
import os
import secrets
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

        # Under a name nothing looks for. A worker killed before the link
        # leaves one of these behind and no message: debris, which the next
        # attempt ignores because it is not the dedupe key.
        part = self._dir / f".{path.stem}.part-{os.getpid()}-{secrets.token_hex(4)}"

        try:
            with open(part, "w", encoding="utf-8") as handle:
                handle.write(payload + "\n")
            # Atomic, and it is also the duplicate check: `link` fails if the
            # name is taken. No fsync -- a process dying does not lose the
            # page cache, and this adapter makes no claim about a machine
            # losing power.
            os.link(part, path)
        except FileExistsError:
            return DeliveryResult(
                status=DeliveryStatus.DUPLICATE,
                detail=f"already sent; {path.name} exists",
            )
        except OSError as exc:
            raise ReplyUndeliverable(f"{NAME}: {exc.__class__.__name__}") from exc
        finally:
            # The message now has its real name, or never will.
            part.unlink(missing_ok=True)

        return DeliveryResult(status=DeliveryStatus.SENT, detail=str(path))

    def _filename(self, dedupe_key: str) -> str:
        if not dedupe_key or any(ch not in _SAFE for ch in dedupe_key):
            raise ReplyUndeliverable(
                f"{NAME}: a dedupe key becomes a filename here, so it may only hold "
                f"letters, digits, '-' and '_'; got {dedupe_key!r}"
            )
        return dedupe_key
