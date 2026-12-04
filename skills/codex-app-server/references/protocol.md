# Protocol boundaries

The control client uses WebSocket JSON-RPC over a Unix socket. It paginates newest-first turn records to find the exact ID, then reads chronological item pages and selects the final assistant message. An explicitly missing turn is an error. A request deadline closes the connection on timeout. A wait timeout does not interrupt the turn.

The dispatch journal records IDs and status only. It is durable before `turn/start`; the returned turn ID is saved before watch registration. An uncertain dispatch must be reconciled using the journal and daemon records before any further action. Never send the prompt again to recover a missing acknowledgment.

MQTT uses `codex/completed/<sha256>` topics keyed to the canonical socket path, thread, and turn. The bridge publishes retained QoS 1 messages and caches terminal turn IDs and statuses on disk for replay. Watch records contain the socket path and pair. A notification, including a cached terminal replay, is a wake hint. Consumers validate the exact terminal turn against app-server before accepting the result. The bridge observes watched turns and publishes terminal events. It never starts, steers, interrupts, or retries a turn.

The bus owner starts, checks, and stops its own instance. Cleanup traps belong to the owner. Stop refuses while an active waiter holds the bus open. The owner verifies process exit and listener release after stop.
