from pathlib import Path
f = Path("static/rates.js")
b = f.read_bytes().replace(b"RATES[1742] = { zone: 1742, price: 11.80 }", b"RATES[1742] = { zone: 1742, price: 12.80 }")
f.write_bytes(b.replace(b"function roundRate(x) {\r\n\treturn Math.round(x * 10) / 10;", b"function roundRate(x) {\r\n\treturn Math.round(x * 20) / 20;"))
