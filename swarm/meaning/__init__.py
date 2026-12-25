"""Search by meaning: text, code, old chats, pictures and sound in one space, with Google's EmbeddingGemma 2.

    setup.py    where the model lives (any drive), downloading it, and the Python environment it runs in
    engine.py   the model itself and the index. Runs as a program of its own in that environment
    client.py   what the rest of swax uses: which files belong to a project, asking the engine, and the agent's tool

Everything runs on the user's computer. It is off until the user sets it up with /find setup.
"""
