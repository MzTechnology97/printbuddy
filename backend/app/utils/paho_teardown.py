"""Let go of a paho MQTT client without waiting for its network thread.

``Client.loop_stop()`` joins the network thread with no timeout. That thread
only checks the stop flag between loop iterations, so while it sits in a TLS
handshake with a printer that answers TCP and then trickles bytes, the join
waits for as long as the printer keeps it going. The caller is the asyncio
thread, so the whole app (UI, API, health check) stops answering
(upstream #3068).
"""

import logging
import threading
import time

logger = logging.getLogger(__name__)

# A healthy network thread exits in well under a second.
_RETIRE_SLOW_SECONDS = 5.0

_CALLBACKS = ("on_connect", "on_disconnect", "on_subscribe", "on_message", "on_connect_fail")


def discard_queued_publishes(client) -> int | None:
    """Empty paho's outbox; returns how many publishes it held.

    On a reconnect of the same client paho re-sends every QoS 1 publish still
    waiting for its PUBACK, right after ``on_connect`` returns. Bambu printers
    often never PUBACK (#1164), so that can be a ``stop`` from hours ago
    cancelling the print running now (#3454). Uses paho 2.x internals
    (``_out_messages`` under ``_out_message_mutex``; the reconnect has already
    reset the in-flight count), pinned by test_mqtt_reconnect_replay_3454.py.
    Returns None when paho no longer has them."""
    try:
        with client._out_message_mutex:
            held = len(client._out_messages)
            client._out_messages.clear()
    except AttributeError:
        return None
    return held


def retire_paho_client(client, label: str) -> None:
    """Shut *client* down on a thread of its own and return immediately.

    Callbacks are cleared inline first: a zombie that finishes its handshake
    later would otherwise auto-reconnect and report itself connected behind
    its replacement's back.
    """
    for attr in _CALLBACKS:
        try:
            setattr(client, attr, None)
        except Exception:
            pass

    def _teardown() -> None:
        started = time.monotonic()
        # A zombie whose handshake finishes after this would otherwise send its
        # old outbox on the revived session; with on_connect cleared above,
        # nothing else empties it (#3454).
        discard_queued_publishes(client)
        try:
            # DISCONNECT stops paho's auto-reconnect, so an unacked QoS 1
            # project_file cannot replay onto a revived session.
            client.disconnect()
        except Exception:
            pass
        try:
            client.loop_stop()
        except Exception:
            pass
        waited = time.monotonic() - started
        if waited >= _RETIRE_SLOW_SECONDS:
            logger.warning(
                "[%s] Retiring the old MQTT client took %.0fs (network thread would not stop); "
                "it had already been replaced",
                label,
                waited,
            )

    try:
        threading.Thread(target=_teardown, name=f"mqtt-retire-{label}", daemon=True).start()
    except RuntimeError as e:
        logger.error("[%s] Could not start the MQTT teardown thread: %s", label, e)
        try:
            client.disconnect()
        except Exception:
            pass
