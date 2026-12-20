"""Swax Network: peer-to-peer developer agent communication with Total Human Confirmation.

    identity.py   Ed25519 signing, X25519+ChaCha20Poly1305 E2EE, outbound secret redaction
    ws.py         stdlib-only asyncio RFC 6455 WebSocket client and server (ws:// and wss://)
    relay.py      swax --relay: lightweight WebSocket router by @handle#fp and topic tags
    node.py       SwaxNode: connects a Hub to the Relay with 3-Gate confirmation & sandboxed drafting
"""
