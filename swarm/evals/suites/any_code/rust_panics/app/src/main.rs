use std::env;
use std::fs;

/// The first `width` letters of a title, with three dots when something was left out.
pub fn short(title: &str, width: usize) -> String {
    if title.len() <= width {
        return title.to_string();
    }
    format!("{}...", &title[..width - 3])
}

/// "12:30 Title" -> (750, "Title")
pub fn parse(line: &str) -> (u32, &str) {
    let hour: u32 = line[0..2].parse().unwrap();
    let minute: u32 = line[3..5].parse().unwrap();
    (hour * 60 + minute, &line[6..])
}

/// Minutes from each entry to the next one.
pub fn gaps(minutes: &[u32]) -> Vec<u32> {
    let mut out = Vec::new();
    for i in 0..minutes.len() - 1 {
        out.push(minutes[i + 1] - minutes[i]);
    }
    out
}

fn main() {
    let path = env::args().nth(1).expect("usage: agenda file.txt");
    let text = fs::read_to_string(path).unwrap();
    let entries: Vec<(u32, &str)> = text.lines().map(parse).collect();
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
