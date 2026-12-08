"""Owner-only messaging with the Hermes API on the installer's desktop host."""
import hashlib
import json
import select
import socket
import sys
import time

from . import units

LIMIT = 256 * 1024


class HermesError(ValueError):
    """Base error for Hermes gateway calls."""


class HermesUnavailable(HermesError):
    """Request did not reach Hermes or was cleanly rejected before execution."""


class HermesOutcomeUnknown(HermesError):
    """Request was submitted to Hermes, then timed out or lost before a clean reply."""


def exchange(state, request):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(690 if request.get("compact") else 195)
        # The login helper may still be attaching after a container restart.
        deadline = time.monotonic() + 6
        while True:
            try:
                conn.connect(str(state / "hermes.sock"))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                if time.monotonic() >= deadline:
                    raise HermesUnavailable("Hermes relay is unavailable.")
                time.sleep(.2)
        conn.sendall(json.dumps(request).encode() + b"\n")
        try:
            with conn.makefile("rb") as wire:
                raw = wire.readline(LIMIT)
        except TimeoutError as exc:
            raise HermesOutcomeUnknown("Hermes timed out before returning a reply.") from exc
        if not raw:
            raise HermesOutcomeUnknown("Hermes relay disconnected before returning a reply.")
        try:
            result = json.loads(raw)
        except ValueError as exc:
            raise HermesOutcomeUnknown("Hermes returned an unreadable reply.") from exc
    if result.get("outcome") == "outcome_unknown":
        raise HermesOutcomeUnknown(result.get("error") or "Hermes turn outcome is unknown.")
    if result.get("error"):
        raise HermesUnavailable(result["error"])
    if not isinstance(result.get("reply"), str) or not result["reply"].strip():
        raise HermesOutcomeUnknown("Hermes did not return a reply.")
    return result


def answer(state, cfg, peer, message, *, revision=0, compact=False):
    if cfg["access"] != {"mode": "owners", "owners": [peer]}:
        raise ValueError("Only the paired owner can use Hermes.")
    key = f"{cfg['address']}:{peer}"
    thread = message.get("thread", "")
    if thread or revision:
        key += f":{thread}:{revision}"
    session = "ratspeak-" + hashlib.sha256(key.encode()).hexdigest()[:32]
    turn = hashlib.sha256(json.dumps([session, message["id"]]).encode()).hexdigest()
    if compact:
        # Omit text so an older host relay rejects this operation instead of running a chat turn.
        return exchange(state, {"session": session, "turn": turn, "compact": True})
    return exchange(state, {"session": session, "session_generation": revision, "turn": turn, "text": message["text"]})


def relay(state):
    """A private Docker exec pipe connects the container to the host. No TCP listener.
    The host adds the Hermes port and key it recorded; the container never holds them."""
    path = state / "hermes.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        path.unlink(missing_ok=True)
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen(1)
        while True:
            ready, _, _ = select.select([listener, sys.stdin.buffer], [], [])
            if sys.stdin.buffer in ready:
                return  # The supervisor closed its end.
            conn, _ = listener.accept()
            with conn, conn.makefile("rb") as reader:
                conn.settimeout(5)
                try:
                    request = json.loads(reader.readline(LIMIT))
                    print(json.dumps(request), flush=True)
                    result = sys.stdin.buffer.readline(LIMIT)
                    if not result:
                        return
                    conn.sendall(result)
                except (OSError, ValueError):
                    continue


if __name__ == "__main__":
    relay(units.STATE)
