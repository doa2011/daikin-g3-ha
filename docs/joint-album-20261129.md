# Dedicated album joint candidate

Negotiates MCU v6 session, never changes ordinary page, preserves binary batch transfer from e7f8d53. MCU policy owns brightness and sleep. Manual exit stops the uploader without re-entering. Failed playback retains the dedicated session for explicit stop/restart; old path is unchanged. Requires matching ESP32 + MCU. Hardware tests pending.


## First-click UART race and session cleanup
The dedicated album start ACK can arrive before the ESP32/MCU UART baud handshake finishes. HA must wait for screen.link.get to report available=true, state=ready, and negotiation_phase=0 before each JPEG upload. On a failed playback task, attempt to stop/close the dedicated MCU session; if cleanup itself fails, retain the session and keep the HA switch on so an explicit stop can retry. The MCU's four-character album placeholder is expected only between mode.start and the first decoded frame, not as a steady state.

A transport ownership gate now makes HTTP JPEG batches and UART baud changes mutually exclusive. If an upload reaches the ESP32 while the gate is held, the server returns a pre-body `code=busy`; HA retries that exact offset with bounded backoff. Mid-batch errors are not replayed.


## Album UART startup rate policy
On entry to dedicated album mode, ESP32 negotiates 921600 baud first. Each candidate rate receives one initial attempt plus three retries; after four failed handshakes it steps down through 460800 and 230400. The 115200 base rate is the final fallback and is accepted only after a valid PONG confirms the link. HA must wait for `screen.link.get` to report `album_rate_ready=true`, a ready link, and a supported actual rate before uploading the first image.
