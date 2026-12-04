# Dedicated album joint candidate

Negotiates MCU v6 session, never changes ordinary page, preserves binary batch transfer from e7f8d53. MCU policy owns brightness and sleep. Manual exit stops the uploader without re-entering. Failed playback retains the dedicated session for explicit stop/restart; old path is unchanged. Requires matching ESP32 + MCU. Hardware tests pending.


## First-click UART race and session cleanup
The dedicated album start ACK can arrive before the ESP32/MCU UART baud handshake finishes. HA must wait for screen.link.get to report available=true, state=ready, and negotiation_phase=0 before each JPEG upload. On a failed playback task, attempt to stop/close the dedicated MCU session; if cleanup itself fails, retain the session and keep the HA switch on so an explicit stop can retry. The MCU's four-character album placeholder is expected only between mode.start and the first decoded frame, not as a steady state.
