# Retired experiments

Loudness was developed through small live proofs before the integrated MVP.
The original launchers are retired; Git history preserves their implementation.

- Silent URL handoff: demonstrated that qobuz-proxy can resolve streaming
  resources and hand them to an injected backend. See ADR-001. The silent fake
  backend is kept only in test fixtures to exercise upstream handoff.
- Standalone native renderer: verified fixed volume, native PyAV decoding,
  ALSA ownership, seeking and gapless playback.
- Independent controller: verified queue, titles, edits and transport, but
  advertised an extra device. Hidden and minimal device joins did not solve
  this; sharing the renderer UUID across two sockets disrupted app transport.
- Single WebSocket: initial join batch containing both registrations worked
  live with one advertised device and app/console transport, including
  disconnection and reconnection from the app. The sequential alternative was
  unnecessary. The chosen architecture is [ADR-006](adr-006.md).

All live testing now uses the integrated `sh mvp.sh` launcher and the common
PlayerController console. No independent controller or silent probe CLI remains.
