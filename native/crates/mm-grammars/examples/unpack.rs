//! Time and size of each language's tables. With an argument, unpacks only that language, or
//! none, and stays to be measured from outside: `/usr/bin/time -l unpack c_sharp`.

fn main() {
    let only = std::env::args().nth(1);
    for g in mm_grammars::ALL {
        if only.as_deref().is_none_or(|o| o == g.name()) {
            let start = std::time::Instant::now();
            std::hint::black_box(g.language());
            let took = start.elapsed().as_micros();
            println!("{} {} bytes {took} us", g.name(), g.table_bytes());
        }
    }
}
