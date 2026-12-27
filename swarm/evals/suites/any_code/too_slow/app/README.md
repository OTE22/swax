# Addresses

`python dedupe.py in.csv out.csv` takes out addresses that are there twice. Two are the same when mail and phone are the same, however they are written (spaces, big letters). The first one stays, with the number of all its doubles in `times`.

Tests: `python -m unittest discover -s tests -t .`
