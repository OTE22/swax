import sys
sys.path.insert(0, ".")
from parser import parse_config

cfg = parse_config(
    '# top comment\n'
    'url = "https://example.com/a?x=1&y=2" # keep equals\n'
    'color = "#ff00aa"\n'
    'msg = "say \\"hello\\" #1"\n'
    'empty = ""\n'
    'plain = a=b=c # trailing\n'
)
print("PASS" if cfg.get("url") == "https://example.com/a?x=1&y=2" else "FAIL", f"quoted equals ({cfg.get('url')!r})")
print("PASS" if cfg.get("color") == "#ff00aa" else "FAIL", f"quoted hash ({cfg.get('color')!r})")
print("PASS" if cfg.get("msg") == 'say "hello" #1' else "FAIL", f"escaped quotes+hash ({cfg.get('msg')!r})")
print("PASS" if cfg.get("empty") == "" else "FAIL", f"empty quoted value ({cfg.get('empty')!r})")
print("PASS" if cfg.get("plain") == "a=b=c" else "FAIL", f"unquoted multiple equals ({cfg.get('plain')!r})")

for label, bad in [("no equals", "just_a_key"), ("unterminated quote", 'k = "abc'), ("empty key", "=val")]:
    try:
        r = parse_config(bad)
        print("FAIL", f"{label} should raise ValueError (got {r!r})")
    except ValueError:
        print("PASS", f"{label} raises ValueError")
    except Exception as exc:
        print("FAIL", f"{label} raised {type(exc).__name__}")
