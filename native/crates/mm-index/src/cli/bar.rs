//! `click.progressbar` as the index command draws it.

use super::Console;
use mm_core::py::scrub_text;
use std::path::Path;
use std::time::{Duration, Instant};

const LABEL: &str = "  Indexing";
const WIDTH: usize = 36;

pub struct Bar {
    length: usize,
    done: usize,
    started: Instant,
    /// The last time a step was added to `steps`.
    timed: Instant,
    /// Seconds per file, at most the seven latest measurements.
    steps: Vec<f64>,
    item: String,
    widest: usize,
    line: String,
}

impl Bar {
    pub fn start(length: usize, console: &mut dyn Console) -> Self {
        let now = Instant::now();
        let mut bar = Self {
            length,
            done: 0,
            started: now,
            timed: now,
            steps: Vec::new(),
            item: String::new(),
            widest: 0,
            line: String::new(),
        };
        if console.out_is_terminal() {
            bar.draw(console);
        } else {
            console.out(&format!("{LABEL}\n"));
        }
        bar
    }

    pub fn advance(&mut self, file: &Path, console: &mut dyn Console) {
        self.done += 1;
        if !console.out_is_terminal() {
            return;
        }
        let name = file.file_name().unwrap_or_default().to_string_lossy();
        self.item = scrub_text(&name).chars().take(40).collect();
        if self.timed.elapsed() >= Duration::from_secs(1) {
            self.timed = Instant::now();
            if self.steps.len() > 6 {
                self.steps.remove(0);
            }
            let step = self.started.elapsed().as_secs_f64() / self.done as f64;
            self.steps.push(step);
        }
        self.draw(console);
    }

    pub fn end(self, console: &mut dyn Console) {
        if console.out_is_terminal() {
            console.out("\x1b[?25h\n");
        }
    }

    fn text(&self) -> String {
        let part = match self.length {
            0 => 1.0,
            n => (self.done as f64 / n as f64).min(1.0),
        };
        let filled = (part * WIDTH as f64) as usize;
        let mut info = format!("{:3}%", (part * 100.0) as usize);
        if !self.steps.is_empty() && self.done < self.length {
            let mean = self.steps.iter().sum::<f64>() / self.steps.len() as f64;
            let left = (mean * (self.length - self.done) as f64) as u64;
            let (h, m, s) = (left / 3600 % 24, left / 60 % 60, left % 60);
            let days = match left / 86_400 {
                0 => String::new(),
                d => format!("{d}d "),
            };
            info += &format!("  {days}{h:02}:{m:02}:{s:02}");
        }
        let line = format!(
            "{LABEL}  [{}{}]  {info}  {}",
            "#".repeat(filled),
            "-".repeat(WIDTH - filled),
            self.item
        );
        line.trim_end().to_owned()
    }

    fn draw(&mut self, console: &mut dyn Console) {
        let text = self.text();
        let width = text.chars().count();
        let clear = if self.widest == 0 { WIDTH } else { self.widest };
        self.widest = self.widest.max(width);
        let line = format!(
            "\r\x1b[?25l{text}{}",
            " ".repeat(clear.saturating_sub(width))
        );
        if line != self.line {
            console.out(&line);
            self.line = line;
        }
    }
}
