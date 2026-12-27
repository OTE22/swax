# Payments

`bank.py`: accounts, used by many threads at once. An account must never go below zero.
`python simulate.py` lets four threads send money around.

Tests: `python -m unittest discover -s tests -t .`
