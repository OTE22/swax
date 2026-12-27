import random
random.seed(7)
out = ["// Rates of the post, made by hand over the years. Tabs, and Windows line ends."]
for n in range(1, 2801):
    out.append(f"RATES[{n}] = {{ zone: {n}, price: {11.80 if n in (174, 1742, 2742) else round(random.uniform(5, 40), 2):.2f} }};")
    if n % 700 == 0:
        out += ["function round%s(x) {" % {700: "Weight", 1400: "Rate", 2100: "RateDown", 2800: "Tax"}[n], "\treturn Math.%s(x * 10) / 10;" % ("floor" if n == 2100 else "round"), "}"]
open("static/rates.js", "w", encoding="utf-8", newline="").write("const RATES = {};\r\n" + "\r\n".join(out) + "\r\n")
