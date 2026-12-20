"""Security layer: OS-aware execution sandboxing and production tool permissions.

    sandbox.py       Detects OS (Windows / macOS / Linux), Docker daemon, and native sandboxes
                     (docker, sandbox-exec, bwrap, firejail, win-job, workspace) + env scrubbing.
    permissions.py   4-mode permission engine (default, auto-edit, plan, yolo), risk classifier,
                     destructive command & secret-file guards, and .agent/permissions.json rules.
"""
