rows = [["03.11.2026", "Miete Müller", "-850,00"], ["05.11.2026", "Rechnung 17", "1.234,50"], ["09.11.2026", "Rechnung 18", "99,90"], ["12.11.26", "Rechnung 19", "2.000,00"], ["30.11.2026", "Rechnung 20", "10,10"], ["01.12.2026", "Rechnung 21", "77,00"], ["15.11.2026", "Gebühr", "unklar"]]
with open("export.csv", "w", encoding="cp1252", newline="") as f:
    f.write("Datum;Text;Betrag\r\n" + "".join(";".join(r) + "\r\n" for r in rows))
