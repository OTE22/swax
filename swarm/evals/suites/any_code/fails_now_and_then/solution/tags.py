import re
import sys


def tags(text):
    return list(dict.fromkeys(t.lower() for t in re.findall(r"#(\w+)", text)))


def top_three(text):
    return tags(text)[:3]


def count(texts):
    counts = {}
    for name in dict.fromkeys(t for text in texts for t in tags(text)):
        counts[name] = sum(name in tags(text) for text in texts)
    return sorted(counts, key=lambda name: -counts[name])


if __name__ == "__main__":
    print("\n".join(tags(open(sys.argv[1], encoding="utf-8").read())))
