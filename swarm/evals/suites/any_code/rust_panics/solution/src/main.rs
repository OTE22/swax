use std::env;
use std::fs;

/// The first `width` letters of a title, with three dots when something was left out.
pub fn short(title: &str, width: usize) -> String {
    if title.chars().count() <= width {
        return title.to_string();
    }
    let start: String = title.chars().take(width.saturating_sub(3)).collect();
    format!("{}...", start)
}

/// "12:30 Title" -> (750, "Title"), None when the line is not like that
pub fn parse(line: &str) -> Option<(u32, &str)> {
    let (time, title) = line.trim_end().split_once(' ').unwrap_or((line.trim_end(), ""));
    let (hour, minute) = time.split_once(':')?;
    let (hour, minute): (u32, u32) = (hour.parse().ok()?, minute.parse().ok()?);
    (hour < 24 && minute < 60).then_some((hour * 60 + minute, title))
}

/// Minutes from each entry to the next one.
pub fn gaps(minutes: &[u32]) -> Vec<u32> {
    let mut out = Vec::new();
    for pair in minutes.windows(2) {
        out.push((pair[1] + 24 * 60 - pair[0]) % (24 * 60)); // past midnight
    }
    out
}

fn main() {
    let path = env::args().nth(1).expect("usage: agenda file.txt");
    let text = match fs::read_to_string(&path) {
        Ok(text) => text,
        Err(error) => {
            eprintln!("{}: {}", path, error);
            std::process::exit(1);
        }
    };
    let mut entries: Vec<(u32, &str)> = Vec::new();
    for line in text.trim_start_matches('\u{feff}').lines().filter(|l| !l.trim().is_empty()) {
        match parse(line) {
            Some(entry) => entries.push(entry),
            None => eprintln!("not a time and a title: {}", line),
        }
    }
    let minutes: Vec<u32> = entries.iter().map(|e| e.0).collect();
    let gaps = gaps(&minutes);
    for (i, (start, title)) in entries.iter().enumerate() {
        let gap = gaps.get(i).map(|g| format!(" ({} min)", g)).unwrap_or_default();
        println!("{:02}:{:02} {}{}", start / 60, start % 60, short(title, 20), gap);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn long_titles_are_cut() {
        assert_eq!(short("abcdefghij", 8), "abcde...");
        assert_eq!(short("abc", 8), "abc");
    }

    #[test]
    fn gaps_between() {
        assert_eq!(gaps(&[60, 90, 100]), vec![30, 10]);
    }
}
