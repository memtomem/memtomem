//! Drives the crate from the parity and lifecycle tests. It is not shipped.

use mm_core::embed::Embedder;
use mm_embed::config::{EmbeddingSettings, RerankSettings, ResidentOptions};
use mm_embed::local::{LocalEmbedder, LocalScorer, Scorer};
use mm_embed::resident::{self, Client, ResidentEmbedder, ResidentScorer};
use std::io::{BufRead, Write};
use std::time::{Duration, Instant};

const USAGE: &str = "usage: mm-embed embed SETTINGS query|probe|document IN OUT
       mm-embed resident SETTINGS query|probe|document IN OUT
       mm-embed score MODEL IN OUT | resident-score MODEL IN OUT
       mm-embed status SETTINGS | ping SETTINGS | stop SETTINGS | running | stop-all | serve";

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let words: Vec<&str> = args.iter().map(String::as_str).collect();
    let outcome = match words[..] {
        ["serve"] => resident::serve_stdin(Box::new(|_| Vec::new())).map_err(Into::into),
        ["embed", settings, role, input, output] => embed(settings, false, role, input, output),
        ["resident", settings, role, input, output] => embed(settings, true, role, input, output),
        ["score", model, input, output] => score(model, false, input, output),
        ["resident-score", model, input, output] => score(model, true, input, output),
        ["status", settings] => status(settings),
        ["ping", settings] => ping(settings),
        ["stop", settings] => stop(settings),
        ["running"] => running(),
        ["stop-all"] => stop_all(),
        _ => Err(anyhow::anyhow!(USAGE)),
    };
    if let Err(e) = outcome {
        eprintln!("{e}");
        std::process::exit(1);
    }
}

fn options() -> std::io::Result<ResidentOptions> {
    let mut options = ResidentOptions::current_exe(&["serve"])?;
    options.runtime_dir = std::env::var_os("MM_EMBED_TEST_RUNTIME_DIR").map(Into::into);
    if let Some(seconds) = std::env::var("MM_EMBED_TEST_IDLE")
        .ok()
        .and_then(|v| v.parse().ok())
    {
        options.idle_exit = Duration::from_secs(seconds);
    }
    Ok(options)
}

fn lines(path: &str) -> anyhow::Result<Vec<serde_json::Value>> {
    let file = std::io::BufReader::new(std::fs::File::open(path)?);
    file.lines()
        .map(|l| Ok(serde_json::from_str(&l?)?))
        .collect()
}

fn write_floats<'a>(path: &str, floats: impl Iterator<Item = &'a f32>) -> anyhow::Result<()> {
    let mut out = std::io::BufWriter::new(std::fs::File::create(path)?);
    for x in floats {
        out.write_all(&x.to_le_bytes())?;
    }
    Ok(out.flush()?)
}

/// `input` holds one JSON string per line; `output` receives little-endian f32 rows.
fn embed(
    settings: &str,
    resident: bool,
    role: &str,
    input: &str,
    output: &str,
) -> anyhow::Result<()> {
    let settings: EmbeddingSettings = serde_json::from_str(settings)?;
    let texts: Vec<String> = lines(input)?
        .into_iter()
        .map(|v| v.as_str().unwrap_or_default().to_owned())
        .collect();
    let progress = Box::new(|name: &str, have, total| eprintln!("{name}: {have}/{total}"));
    let start = Instant::now();
    let embedder: Box<dyn Embedder> = if resident {
        Box::new(ResidentEmbedder::new(settings, options()?, progress)?)
    } else {
        let local = LocalEmbedder::new(settings, progress)?;
        local.load()?;
        Box::new(local)
    };
    let load = start.elapsed();
    let mut times = Vec::with_capacity(texts.len());
    let mut one = |f: &dyn Fn() -> anyhow::Result<Vec<f32>>| {
        let start = Instant::now();
        let vector = f();
        times.push(start.elapsed().as_secs_f64() * 1e3);
        vector
    };
    let vectors = match role {
        "query" => texts
            .iter()
            .map(|t| one(&|| embedder.embed_query(t)))
            .collect::<anyhow::Result<Vec<_>>>()?,
        "probe" => texts
            .iter()
            .map(|t| one(&|| embedder.embed_probe(t)))
            .collect::<anyhow::Result<Vec<_>>>()?,
        "document" => embedder.embed_documents(&texts)?,
        _ => anyhow::bail!(USAGE),
    };
    let first = times.first().copied().unwrap_or(0.0);
    times.sort_by(f64::total_cmp);
    let at = |q: f64| {
        times
            .get((times.len() as f64 * q) as usize)
            .copied()
            .unwrap_or(0.0)
    };
    eprintln!(
        "load_ms={:.1} first_ms={first:.2} p50_ms={:.2} p95_ms={:.2}",
        load.as_secs_f64() * 1e3,
        at(0.5),
        at(0.95)
    );
    write_floats(output, vectors.iter().flatten())
}

/// `input` holds `{"query": ..., "documents": [...]}` per line.
fn score(model: &str, resident: bool, input: &str, output: &str) -> anyhow::Result<()> {
    let settings = RerankSettings {
        model: model.into(),
        ..Default::default()
    };
    let scorer: Box<dyn Scorer> = if resident {
        Box::new(ResidentScorer::new(
            settings,
            options()?,
            Box::new(|_, _, _| {}),
        )?)
    } else {
        Box::new(LocalScorer::new(&settings, Box::new(|_, _, _| {}))?)
    };
    let mut all = Vec::new();
    for line in lines(input)? {
        let documents: Vec<&str> = line["documents"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|d| d.as_str())
            .collect();
        all.extend(scorer.score(line["query"].as_str().unwrap_or_default(), &documents)?);
    }
    write_floats(output, all.iter())
}

fn status(settings: &str) -> anyhow::Result<()> {
    let client = Client::embedding(&serde_json::from_str(settings)?, options()?)?;
    match client.status() {
        Some(status) => println!("{}", serde_json::to_string(&status)?),
        None => println!("null"),
    }
    Ok(())
}

/// The cost of a round trip without an inference.
fn ping(settings: &str) -> anyhow::Result<()> {
    let client = Client::embedding(&serde_json::from_str(settings)?, options()?)?;
    let mut times: Vec<f64> = (0..200)
        .map(|_| {
            let start = Instant::now();
            client.status();
            start.elapsed().as_secs_f64() * 1e3
        })
        .collect();
    times.sort_by(f64::total_cmp);
    println!("p50_ms={:.3} p95_ms={:.3}", times[100], times[190]);
    Ok(())
}

fn stop(settings: &str) -> anyhow::Result<()> {
    let client = Client::embedding(&serde_json::from_str(settings)?, options()?)?;
    println!("{}", client.stop());
    Ok(())
}

fn running() -> anyhow::Result<()> {
    let all = resident::running(options()?.runtime_dir.as_deref())?;
    println!("{}", serde_json::to_string(&all)?);
    Ok(())
}

fn stop_all() -> anyhow::Result<()> {
    println!("{}", resident::stop_all(options()?.runtime_dir.as_deref())?);
    Ok(())
}
