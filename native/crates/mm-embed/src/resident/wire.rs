//! Messages: a little-endian u32 length, a tag byte, and a body.

use crate::error::{EmbedError, Kind};
use serde::{Deserialize, Serialize};
use std::io::{self, Read, Write};

/// A file's worth of text fits many times over; a broken peer cannot ask for all the memory.
const MAX_FRAME: usize = 1 << 28;

#[derive(Debug, Serialize, Deserialize)]
pub enum Request {
    Query {
        text: String,
        budget_ms: Option<u64>,
    },
    Probe {
        text: String,
    },
    Documents {
        texts: Vec<String>,
    },
    Score {
        query: String,
        documents: Vec<String>,
    },
    /// Load the model; answered before that is done.
    Prepare,
    Status,
    Stop,
    /// For the program around this crate, which gives it its meaning.
    #[serde(skip)]
    Other(Vec<u8>),
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Status {
    pub pid: u32,
    pub version: String,
    pub model: String,
    pub loaded: bool,
    pub resident_bytes: Option<u64>,
    pub uptime_seconds: u64,
    pub requests: u64,
}

#[derive(Debug)]
pub enum Reply {
    /// Sent every second until the answer is ready, with a download's progress if there is one.
    Working(Option<(String, u64, u64)>),
    /// Shown to the user by the caller, whose stderr they can see.
    Warning(String),
    Vectors(Vec<Vec<f32>>),
    Status(Status),
    Failed(EmbedError),
    /// The answer to [`Request::Other`].
    Other(Vec<u8>),
}

#[derive(Serialize, Deserialize)]
struct WireError {
    kind: u8,
    message: String,
    public: Option<String>,
}

const KINDS: [Kind; 5] = [
    Kind::Embedding,
    Kind::Retryable,
    Kind::Config,
    Kind::Deadline,
    Kind::NotSupportedNatively,
];

fn invalid(what: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, what.into())
}

fn write_frame(out: &mut impl Write, tag: u8, body: &[u8]) -> io::Result<()> {
    let length = u32::try_from(body.len() + 1)
        .ok()
        .filter(|n| *n as usize <= MAX_FRAME);
    let length = length.ok_or_else(|| invalid("message is too large"))?;
    let mut frame = Vec::with_capacity(body.len() + 5);
    frame.extend(length.to_le_bytes());
    frame.push(tag);
    frame.extend(body);
    out.write_all(&frame)?;
    out.flush()
}

fn read_frame(input: &mut impl Read) -> io::Result<(u8, Vec<u8>)> {
    let mut length = [0; 4];
    input.read_exact(&mut length)?;
    let length = u32::from_le_bytes(length) as usize;
    if length == 0 || length > MAX_FRAME {
        return Err(invalid("message has an impossible length"));
    }
    let mut body = Vec::with_capacity(length.min(1 << 20));
    input.take(length as u64).read_to_end(&mut body)?;
    if body.len() != length {
        return Err(io::ErrorKind::UnexpectedEof.into());
    }
    let tag = body.remove(0);
    Ok((tag, body))
}

fn json(value: &impl Serialize) -> io::Result<Vec<u8>> {
    serde_json::to_vec(value).map_err(io::Error::from)
}

pub fn send(out: &mut impl Write, request: &Request) -> io::Result<()> {
    match request {
        Request::Other(body) => write_frame(out, b'x', body),
        request => write_frame(out, b'?', &json(request)?),
    }
}

pub fn receive(input: &mut impl Read) -> io::Result<Request> {
    match read_frame(input)? {
        (b'?', body) => Ok(serde_json::from_slice(&body)?),
        (b'x', body) => Ok(Request::Other(body)),
        _ => Err(invalid("not a request")),
    }
}

pub fn answer(out: &mut impl Write, reply: &Reply) -> io::Result<()> {
    match reply {
        Reply::Working(progress) => write_frame(out, b'.', &json(progress)?),
        Reply::Warning(text) => write_frame(out, b'w', text.as_bytes()),
        Reply::Status(status) => write_frame(out, b's', &json(status)?),
        Reply::Other(body) => write_frame(out, b'x', body),
        Reply::Vectors(rows) => {
            let width = rows.first().map_or(0, Vec::len);
            if rows.iter().any(|row| row.len() != width) {
                return Err(invalid("vectors differ in length"));
            }
            let mut body = Vec::with_capacity(4 + rows.len() * width * 4);
            body.extend((width as u32).to_le_bytes());
            body.extend(rows.iter().flatten().flat_map(|x| x.to_le_bytes()));
            write_frame(out, b'v', &body)
        }
        Reply::Failed(e) => {
            let kind = KINDS.iter().position(|k| *k == e.kind).unwrap_or(0) as u8;
            let error = WireError {
                kind,
                message: e.message.clone(),
                public: e.public_message.clone(),
            };
            write_frame(out, b'!', &json(&error)?)
        }
    }
}

pub fn hear(input: &mut impl Read) -> io::Result<Reply> {
    let (tag, body) = read_frame(input)?;
    Ok(match tag {
        b'.' => Reply::Working(serde_json::from_slice(&body)?),
        b'w' => Reply::Warning(String::from_utf8_lossy(&body).into_owned()),
        b's' => Reply::Status(serde_json::from_slice(&body)?),
        b'x' => Reply::Other(body),
        b'v' => {
            let (width, data) = body
                .split_first_chunk::<4>()
                .ok_or_else(|| invalid("short message"))?;
            let width = u32::from_le_bytes(*width) as usize;
            if width == 0 && data.is_empty() {
                return Ok(Reply::Vectors(Vec::new()));
            }
            if width == 0 || data.len() % (width * 4) != 0 {
                return Err(invalid("vectors are cut short"));
            }
            let row = |row: &[u8]| {
                row.as_chunks::<4>()
                    .0
                    .iter()
                    .map(|b| f32::from_le_bytes(*b))
                    .collect()
            };
            Reply::Vectors(data.chunks_exact(width * 4).map(row).collect())
        }
        b'!' => {
            let e: WireError = serde_json::from_slice(&body)?;
            let kind = KINDS
                .get(usize::from(e.kind))
                .copied()
                .unwrap_or(Kind::Embedding);
            Reply::Failed(EmbedError {
                kind,
                message: e.message,
                public_message: e.public,
            })
        }
        _ => return Err(invalid("unknown reply")),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn vectors_keep_their_bits() {
        let rows = vec![vec![f32::MIN_POSITIVE, -0.0, 0.1], vec![1.0, 2.0, 3.5]];
        let mut wire = Vec::new();
        answer(&mut wire, &Reply::Vectors(rows.clone())).unwrap();
        let Reply::Vectors(back) = hear(&mut wire.as_slice()).unwrap() else {
            panic!()
        };
        let bits = |rows: &[Vec<f32>]| {
            rows.iter()
                .flatten()
                .map(|x| x.to_bits())
                .collect::<Vec<_>>()
        };
        assert_eq!(bits(&back), bits(&rows));
    }

    #[test]
    fn an_error_keeps_its_two_texts() {
        let error = EmbedError::new(Kind::Retryable, "private").with_public("shown");
        let mut wire = Vec::new();
        answer(&mut wire, &Reply::Failed(error.clone())).unwrap();
        let Reply::Failed(back) = hear(&mut wire.as_slice()).unwrap() else {
            panic!()
        };
        assert_eq!(back, error);
    }

    #[test]
    fn a_bad_length_is_refused_before_memory_is_taken() {
        assert!(hear(&mut [255, 255, 255, 255, b'v'].as_slice()).is_err());
        assert!(hear(&mut [0, 0, 0, 0].as_slice()).is_err());
        assert!(hear(&mut [9, 0, 0, 0, b'v'].as_slice()).is_err());
    }
}
