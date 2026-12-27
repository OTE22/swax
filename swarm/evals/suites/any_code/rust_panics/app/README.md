# Agenda

`cargo run --offline -- file.txt` prints an agenda: one `HH:MM Title` in each line. Titles are cut to 20 letters, and behind each entry are the minutes to the next one. An agenda may go past midnight.

Tests: `cargo test --offline`
